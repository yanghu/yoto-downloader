"""Pure Python standard-library client for the official Yoto Developer API (yoto.dev).

Refactored from the verified `yoto-api` CLI so it can be imported cleanly by the
FastAPI service with zero third-party dependencies, and also invoked as a CLI
(`python3 yoto_api.py login|status|list-cards`).

Key safety guarantees:
- Thread-safe OAuth 2.0 access-token refresh with atomic 0600 file persistence.
- Per-playlist concurrency locks (`get_playlist_lock`) so concurrent uploads to
  the same MYO card serialize their read-modify-write (`GET /content/{id}` ->
  append -> `POST /content`) without losing tracks.
- Full-replacement update hygiene: always preserves existing `chapters`,
  `metadata`, `config`, `title`, `slug`, and `playbackType`, recomputes
  `metadata.media.{duration,fileSize}`, enforces the 100-track MYO hard limit,
  and strips read-only server fields (`createdAt`, `updatedAt`, `userId`).
- Graceful degradation when no auth file is configured yet.
"""

from __future__ import annotations

import argparse
import base64
import copy
import difflib
import hashlib
import html
import http.server
import json
import logging
import mimetypes
import os
import secrets
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

AUTH_URL = "https://login.yotoplay.com/authorize"
TOKEN_URL = "https://login.yotoplay.com/oauth/token"
API_BASE = "https://api.yotoplay.com"
AUDIENCE = "https://api.yotoplay.com"

DEFAULT_CLIENT_ID = "tpc_avYTx5pazj4zZFFZiziikJ"
DEFAULT_AUTH_PATH = Path(
    os.environ.get("YOTO_AUTH_FILE", "~/.config/yoto-uploader/auth.json")
).expanduser()
DEFAULT_SCOPES = (
    "user:content:view user:content:manage user:icons:manage "
    "offline_access family:library:view family:devices:view"
)
DEFAULT_PORT = 8787
DEFAULT_CALLBACK_PATH = "/callback"
TOKEN_EXPIRY_BUFFER_SEC = 120
YOTO_MAX_TRACKS = 100

AUDIO_CTYPE_MAP = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
}

# Per-playlist locks to serialize read-modify-write updates on POST /content.
_playlist_locks_guard = threading.Lock()
_playlist_locks: dict[str, threading.Lock] = {}


def get_playlist_lock(card_id: str) -> threading.Lock:
    """Return a process-wide Lock dedicated to *card_id*."""
    with _playlist_locks_guard:
        lock = _playlist_locks.get(card_id)
        if lock is None:
            lock = threading.Lock()
            _playlist_locks[card_id] = lock
        return lock


class YotoAPIError(RuntimeError):
    """Raised when an HTTP call to Yoto OAuth or API fails."""

    def __init__(self, status: int, message: str, body: str = ""):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.body = body


class YotoNotConfiguredError(RuntimeError):
    """Raised when Yoto OAuth credentials are not configured or unreadable."""


class YotoPlaylistNotFoundError(LookupError):
    """Raised when a target Yoto playlist cannot be uniquely matched."""


class YotoTrackLimitError(ValueError):
    """Raised when appending tracks would exceed Yoto's 100-track MYO limit."""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _random_key(length: int = 10) -> str:
    """Generate a URL-safe alphanumeric/dash/underscore key like Yoto's native keys."""
    return _b64url(secrets.token_bytes(length))[:length]


def generate_pkce_pair() -> tuple[str, str]:
    """Return ``(code_verifier, code_challenge)`` using S256."""
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _is_exact_16x16_png_or_gif(content: bytes) -> bool:
    """Return True if raw bytes are a 16x16 PNG or 16x16 GIF."""
    if len(content) >= 24 and content[:8] == b"\x89PNG\r\n\x1a\n" and content[12:16] == b"IHDR":
        w, h = struct.unpack(">II", content[16:24])
        return w == 16 and h == 16
    if len(content) >= 10 and content[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", content[6:10])
        return w == 16 and h == 16
    return False


def _normalize_channels(raw: Any) -> str:
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("mono", "1"):
            return "mono"
        if low in ("stereo", "2"):
            return "stereo"
        return low or "stereo"
    if isinstance(raw, (int, float)):
        return "mono" if int(raw) == 1 else "stereo"
    return "stereo"


def _save_json_private(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON with 0700 parent dir and 0600 file permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_auth(auth_path: Path | str = DEFAULT_AUTH_PATH) -> dict[str, Any]:
    """Load saved OAuth auth JSON, raising YotoNotConfiguredError if missing/invalid."""
    path = Path(auth_path).expanduser()
    if not path.is_file():
        raise YotoNotConfiguredError(
            f"Yoto auth file not found: {path}"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise YotoNotConfiguredError(f"Failed to read Yoto auth file {path}: {exc}") from exc
    if not isinstance(data, dict) or not (data.get("access_token") or data.get("refresh_token")):
        raise YotoNotConfiguredError(
            f"Yoto auth file {path} is missing access_token/refresh_token"
        )
    return data


def is_auth_configured(auth_path: Path | str = DEFAULT_AUTH_PATH) -> bool:
    """Return True if a readable Yoto auth file with tokens exists."""
    try:
        load_auth(auth_path)
        return True
    except YotoNotConfiguredError:
        return False


def get_auth_status(auth_path: Path | str = DEFAULT_AUTH_PATH) -> dict[str, Any]:
    """Return redacted auth metadata suitable for API/UI status responses."""
    path = Path(auth_path).expanduser()
    try:
        data = load_auth(path)
    except YotoNotConfiguredError as exc:
        return {
            "configured": False,
            "auth_file": str(path),
            "error": str(exc),
            "client_id": None,
            "scope": None,
            "has_access_token": False,
            "has_refresh_token": False,
            "expires_at": None,
            "expires_in_sec": None,
            "is_expired": None,
        }

    now = int(time.time())
    expires_at = int(data.get("expires_at", 0) or 0)
    expires_in_sec = expires_at - now if expires_at else None
    return {
        "configured": True,
        "auth_file": str(path),
        "client_id": data.get("client_id"),
        "scope": data.get("scope"),
        "has_access_token": bool(data.get("access_token")),
        "has_refresh_token": bool(data.get("refresh_token")),
        "expires_at": expires_at or None,
        "expires_in_sec": expires_in_sec,
        "is_expired": (expires_in_sec is not None and expires_in_sec <= 0),
    }


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 60.0,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise YotoAPIError(exc.code, f"{exc.reason} ({url}) -> {body}", body=body) from exc
    except urllib.error.URLError as exc:
        raise YotoAPIError(0, f"Network error ({url}): {exc.reason}") from exc


def _token_exchange(form_fields: dict[str, str]) -> dict[str, Any]:
    encoded = urllib.parse.urlencode(form_fields).encode("utf-8")
    _, _, raw = _http_request(
        "POST",
        TOKEN_URL,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        data=encoded,
        timeout=30.0,
    )
    return json.loads(raw.decode("utf-8"))


def _encode_multipart(
    field_name: str, filename: str, content: bytes, content_type: str
) -> tuple[bytes, str]:
    boundary = f"----YotoApiBoundary{secrets.token_hex(12)}"
    safe_name = filename.replace('"', "_")
    parts = [
        f"--{boundary}\r\n".encode("ascii"),
        f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'.encode("utf-8"),
        f"Content-Type: {content_type}\r\n\r\n".encode("ascii"),
        content,
        f"\r\n--{boundary}--\r\n".encode("ascii"),
    ]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def pkce_login(
    client_id: str = DEFAULT_CLIENT_ID,
    *,
    auth_path: Path | str = DEFAULT_AUTH_PATH,
    scopes: str = DEFAULT_SCOPES,
    port: int = DEFAULT_PORT,
    open_browser: bool = True,
    timeout: float = 300.0,
) -> dict[str, Any]:
    """Run OAuth 2.0 Authorization Code + PKCE flow via http://127.0.0.1:<port>/callback."""
    target_path = Path(auth_path).expanduser()
    redirect_uri = f"http://127.0.0.1:{port}{DEFAULT_CALLBACK_PATH}"
    code_verifier, code_challenge = generate_pkce_pair()
    expected_state = _b64url(secrets.token_bytes(24))

    params = {
        "audience": AUDIENCE,
        "scope": scopes,
        "response_type": "code",
        "client_id": client_id,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "redirect_uri": redirect_uri,
        "state": expected_state,
    }
    authorize_url = f"{AUTH_URL}?{urllib.parse.urlencode(params)}"

    result: dict[str, Any] = {}
    done_event = threading.Event()

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path != DEFAULT_CALLBACK_PATH:
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"Not found")
                return

            qs = urllib.parse.parse_qs(parsed.query)
            error = qs.get("error", [None])[0]
            error_desc = qs.get("error_description", [""])[0]
            code = qs.get("code", [None])[0]
            state = qs.get("state", [None])[0]

            if error:
                result["error"] = error
                result["error_description"] = error_desc
                body = (
                    "<html><body style='font-family:sans-serif;padding:24px'>"
                    f"<h2>Yoto Authorization Failed</h2><p>{html.escape(error)}: {html.escape(error_desc)}</p>"
                    "</body></html>"
                )
                self.send_response(400)
            elif state != expected_state:
                result["error"] = "state_mismatch"
                result["error_description"] = "OAuth state parameter mismatch."
                body = (
                    "<html><body style='font-family:sans-serif;padding:24px'>"
                    "<h2>State Mismatch</h2><p>Please retry login.</p></body></html>"
                )
                self.send_response(400)
            elif not code:
                result["error"] = "missing_code"
                result["error_description"] = "No authorization code in callback."
                body = (
                    "<html><body style='font-family:sans-serif;padding:24px'>"
                    "<h2>Missing Authorization Code</h2></body></html>"
                )
                self.send_response(400)
            else:
                result["code"] = code
                body = (
                    "<html><body style='font-family:sans-serif;padding:24px'>"
                    "<h2>Yoto Authorization Successful</h2>"
                    "<p>Tokens received. You can close this browser tab now.</p>"
                    "</body></html>"
                )
                self.send_response(200)

            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))
            done_event.set()

    server = http.server.HTTPServer(("127.0.0.1", port), CallbackHandler)
    server.timeout = 1.0

    def _serve() -> None:
        deadline = time.time() + timeout
        while not done_event.is_set() and time.time() < deadline:
            server.handle_request()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()

    print(f"LISTENING_ON={redirect_uri}", flush=True)
    print(f"AUTH_URL={authorize_url}", flush=True)
    if open_browser:
        try:
            webbrowser.open(authorize_url)
        except Exception:
            pass

    got_callback = done_event.wait(timeout=timeout)
    server.server_close()

    if not got_callback:
        raise TimeoutError(f"Timed out after {timeout:.0f}s waiting for OAuth callback on {redirect_uri}")

    if "error" in result:
        raise RuntimeError(
            f"OAuth authorization error: {result['error']} ({result.get('error_description', '')})"
        )

    token_resp = _token_exchange(
        {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code_verifier": code_verifier,
            "code": result["code"],
            "redirect_uri": redirect_uri,
        }
    )

    now = int(time.time())
    expires_in = int(token_resp.get("expires_in", 3600))
    auth_data = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": token_resp.get("scope", scopes),
        "token_type": token_resp.get("token_type", "Bearer"),
        "access_token": token_resp["access_token"],
        "refresh_token": token_resp.get("refresh_token"),
        "expires_at": now + expires_in,
        "updated_at": now,
    }
    _save_json_private(target_path, auth_data)
    return auth_data


class YotoClient:
    """Thread-safe authenticated client for https://api.yotoplay.com."""

    def __init__(self, auth_path: Path | str = DEFAULT_AUTH_PATH):
        self.auth_path = Path(auth_path).expanduser()
        self.auth = load_auth(self.auth_path)
        self._lock = threading.Lock()

    def _reload_if_newer_locked(self) -> None:
        """If another process updated auth.json on disk, pick up the newer tokens."""
        try:
            disk_auth = load_auth(self.auth_path)
        except YotoNotConfiguredError:
            return
        if int(disk_auth.get("updated_at", 0) or 0) > int(self.auth.get("updated_at", 0) or 0):
            self.auth = disk_auth

    def _refresh_access_token_locked(self) -> str:
        self._reload_if_newer_locked()
        refresh_token = self.auth.get("refresh_token")
        client_id = self.auth.get("client_id")
        if not refresh_token or not client_id:
            raise YotoNotConfiguredError(
                "No refresh_token saved. Re-run OAuth login with offline_access scope."
            )
        token_resp = _token_exchange(
            {
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh_token,
            }
        )
        now = int(time.time())
        expires_in = int(token_resp.get("expires_in", 3600))
        self.auth["access_token"] = token_resp["access_token"]
        if token_resp.get("refresh_token"):
            self.auth["refresh_token"] = token_resp["refresh_token"]
        if token_resp.get("scope"):
            self.auth["scope"] = token_resp["scope"]
        self.auth["expires_at"] = now + expires_in
        self.auth["updated_at"] = now
        try:
            _save_json_private(self.auth_path, self.auth)
        except OSError as exc:
            logger.warning("Could not persist refreshed Yoto token to %s: %s", self.auth_path, exc)
        return self.auth["access_token"]

    def get_access_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            self._reload_if_newer_locked()
            now = int(time.time())
            expires_at = int(self.auth.get("expires_at", 0) or 0)
            if (
                force_refresh
                or not self.auth.get("access_token")
                or now >= (expires_at - TOKEN_EXPIRY_BUFFER_SEC)
            ):
                return self._refresh_access_token_locked()
            return self.auth["access_token"]

    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 60.0,
    ) -> Any:
        url = path if path.startswith("http") else f"{API_BASE}{path}"
        if params:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{urllib.parse.urlencode(params)}"

        body = raw_body
        headers: dict[str, str] = {"Accept": "application/json"}
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)

        for attempt in range(2):
            token = self.get_access_token(force_refresh=(attempt == 1))
            req_headers = dict(headers)
            req_headers["Authorization"] = f"Bearer {token}"
            try:
                _, _, resp_bytes = _http_request(method, url, headers=req_headers, data=body, timeout=timeout)
                if not resp_bytes:
                    return None
                return json.loads(resp_bytes.decode("utf-8"))
            except YotoAPIError as exc:
                if exc.status == 401 and attempt == 0 and self.auth.get("refresh_token"):
                    continue
                raise

    # --- Read APIs ---

    def list_my_cards(self, *, show_deleted: bool = False) -> list[dict[str, Any]]:
        params = {"showdeleted": "true"} if show_deleted else None
        resp = self.request_json("GET", "/content/mine", params=params)
        return resp.get("cards", []) if isinstance(resp, dict) else resp

    def get_card(self, card_id: str) -> dict[str, Any]:
        resp = self.request_json("GET", f"/content/{urllib.parse.quote(card_id, safe='')}")
        return resp.get("card", resp) if isinstance(resp, dict) else resp

    def list_devices(self) -> list[dict[str, Any]]:
        resp = self.request_json("GET", "/device-v2/devices/mine")
        return resp.get("devices", []) if isinstance(resp, dict) else resp

    # --- Media & Write APIs ---

    def upload_icon(
        self,
        icon_path: Path | str,
        *,
        auto_convert: str | bool = "auto",
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Upload a 16x16 display icon.

        When ``auto_convert == "auto"``:
          - Exact 16x16 PNG/GIF -> ``autoConvert=false`` (preserves crisp pixel art)
          - Anything else (e.g. square JPG cover) -> ``autoConvert=true`` with binary/multipart fallback
        """
        path = Path(icon_path)
        content = path.read_bytes()
        ctype = mimetypes.guess_type(path.name)[0] or "image/png"
        if auto_convert == "auto":
            use_auto = not _is_exact_16x16_png_or_gif(content)
        elif isinstance(auto_convert, str):
            use_auto = auto_convert.lower() in ("true", "1", "yes")
        else:
            use_auto = bool(auto_convert)

        params: dict[str, str] = {
            "autoConvert": "true" if use_auto else "false",
            "filename": filename or path.stem,
        }

        if not use_auto:
            resp = self.request_json(
                "POST",
                "/media/displayIcons/user/me/upload",
                params=params,
                raw_body=content,
                extra_headers={"Content-Type": ctype},
                timeout=60.0,
            )
            return resp.get("displayIcon", resp)

        try:
            resp = self.request_json(
                "POST",
                "/media/displayIcons/user/me/upload",
                params=params,
                raw_body=content,
                extra_headers={"Content-Type": ctype},
                timeout=60.0,
            )
            return resp.get("displayIcon", resp)
        except YotoAPIError as exc:
            if exc.status not in (400, 415, 422):
                raise
            body, mp_ctype = _encode_multipart("file", path.name, content, ctype)
            resp = self.request_json(
                "POST",
                "/media/displayIcons/user/me/upload",
                params=params,
                raw_body=body,
                extra_headers={"Content-Type": mp_ctype},
                timeout=60.0,
            )
            return resp.get("displayIcon", resp)

    def upload_cover(
        self,
        cover_path: Path | str,
        *,
        auto_convert: bool = True,
        cover_type: str = "default",
    ) -> dict[str, Any]:
        path = Path(cover_path)
        content = path.read_bytes()
        ctype = mimetypes.guess_type(path.name)[0] or "image/jpeg"
        resp = self.request_json(
            "POST",
            "/media/coverImage/user/me/upload",
            params={
                "autoconvert": "true" if auto_convert else "false",
                "coverType": cover_type,
            },
            raw_body=content,
            extra_headers={"Content-Type": ctype},
            timeout=60.0,
        )
        return resp.get("coverImage", resp)

    def upload_audio(
        self,
        audio_path: Path | str,
        *,
        loudnorm: bool = False,
        poll_interval: float = 1.5,
        timeout: float = 300.0,
    ) -> dict[str, Any]:
        """Upload one audio file via signed uploadUrl and poll until transcoding finishes."""
        path = Path(audio_path)
        upload_resp = self.request_json("GET", "/media/transcode/audio/uploadUrl")
        upload_info = upload_resp.get("upload", upload_resp)
        upload_url = upload_info["uploadUrl"]
        upload_id = upload_info["uploadId"]

        content = path.read_bytes()
        ext = path.suffix.lower()
        ctype = AUDIO_CTYPE_MAP.get(ext) or mimetypes.guess_type(path.name)[0] or "application/octet-stream"

        _http_request(
            "PUT",
            upload_url,
            headers={"Content-Type": ctype},
            data=content,
            timeout=max(120.0, timeout),
        )

        deadline = time.time() + timeout
        while time.time() < deadline:
            res = self.request_json(
                "GET",
                f"/media/upload/{urllib.parse.quote(upload_id, safe='')}/transcoded",
                params={"loudnorm": "true" if loudnorm else "false"},
                timeout=30.0,
            )
            transcode = res.get("transcode", res) if isinstance(res, dict) else {}
            sha = transcode.get("transcodedSha256")
            if sha:
                info = transcode.get("transcodedInfo") or {}
                duration = info.get("duration") if info.get("duration") is not None else transcode.get("duration", 0)
                file_size = (
                    info.get("fileSize")
                    if info.get("fileSize") is not None
                    else transcode.get("fileSize", len(content))
                )
                fmt = info.get("format") or transcode.get("format") or "opus"
                channels = _normalize_channels(
                    info.get("channels") if info.get("channels") is not None else transcode.get("channels", "stereo")
                )
                return {
                    "transcodedSha256": sha,
                    "duration": int(round(float(duration or 0))),
                    "fileSize": int(file_size or len(content)),
                    "format": str(fmt),
                    "channels": channels,
                    "raw": transcode,
                }
            time.sleep(poll_interval)

        raise TimeoutError(f"Timed out waiting for transcoding of {path.name} (uploadId={upload_id})")

    def save_card(self, card_payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/content", json_body=card_payload, timeout=60.0)


# --- Card / Chapter Builders & Safe Append Helpers ---


def build_chapter(
    *,
    title: str,
    track_title: str,
    overlay_label: str,
    transcode: dict[str, Any],
    icon_ref: str | None,
) -> dict[str, Any]:
    """Build a single-track MYO chapter dict matching Yoto's schema."""
    display = {"icon16x16": icon_ref} if icon_ref else {}
    duration = int(transcode["duration"])
    file_size = int(transcode["fileSize"])
    track: dict[str, Any] = {
        "key": _random_key(10),
        "title": track_title,
        "trackUrl": f"yoto:#{transcode['transcodedSha256']}",
        "overlayLabel": overlay_label,
        "duration": duration,
        "fileSize": file_size,
        "channels": transcode["channels"],
        "format": transcode["format"],
        "type": "audio",
        "ambient": None,
    }
    if display:
        track["display"] = dict(display)

    chapter: dict[str, Any] = {
        "key": _random_key(10),
        "title": title,
        "overlayLabel": overlay_label,
        "tracks": [track],
        "availableFrom": None,
        "ambient": None,
        "duration": duration,
        "fileSize": file_size,
    }
    if display:
        chapter["display"] = dict(display)
    return chapter


def recompute_card_media_totals(card: dict[str, Any]) -> tuple[int, int]:
    """Recompute and update ``card['metadata']['media']`` from all chapters."""
    chapters = card.get("content", {}).get("chapters", [])
    total_dur = 0
    total_size = 0
    for ch in chapters:
        ch_dur = ch.get("duration")
        ch_size = ch.get("fileSize")
        if ch_dur is None:
            ch_dur = sum(int(t.get("duration") or 0) for t in ch.get("tracks", []))
        if ch_size is None:
            ch_size = sum(int(t.get("fileSize") or 0) for t in ch.get("tracks", []))
        total_dur += int(ch_dur or 0)
        total_size += int(ch_size or 0)
    card.setdefault("metadata", {})["media"] = {
        "duration": total_dur,
        "fileSize": total_size,
    }
    return total_dur, total_size


def match_card_in_list(
    query: str,
    cards: list[dict[str, Any]],
) -> tuple[str, str] | None:
    """Match *query* against a list of card/shortlist dicts by cardId, exact title/label, substring, or fuzzy ratio.

    Returns ``(cardId, title)`` if uniquely matched, otherwise ``None``.
    """
    raw = query.strip()
    if not raw or not cards:
        return None

    # 1. Exact cardId match (case-sensitive first, then case-insensitive)
    for c in cards:
        cid = str(c.get("cardId") or "").strip()
        if cid and cid == raw:
            return cid, str(c.get("title") or c.get("label") or cid)

    target = raw.lower()

    # 2. Exact title/label match (case-insensitive)
    exact = []
    for c in cards:
        names = {
            str(c.get("title") or "").strip().lower(),
            str(c.get("label") or "").strip().lower(),
        }
        names.discard("")
        if target in names:
            exact.append(c)
    if len(exact) == 1:
        c = exact[0]
        return str(c["cardId"]), str(c.get("title") or c.get("label") or c["cardId"])

    # 3. Unique substring match
    substr = []
    for c in cards:
        names = [
            str(c.get("title") or "").strip().lower(),
            str(c.get("label") or "").strip().lower(),
        ]
        if any(n and target in n for n in names):
            substr.append(c)
    if len(substr) == 1:
        c = substr[0]
        return str(c["cardId"]), str(c.get("title") or c.get("label") or c["cardId"])

    # 4. Fuzzy match
    scored: list[tuple[float, dict[str, Any]]] = []
    for c in cards:
        candidates = [
            str(c.get("title") or "").strip().lower(),
            str(c.get("label") or "").strip().lower(),
        ]
        best_ratio = max(
            (difflib.SequenceMatcher(None, target, name).ratio() for name in candidates if name),
            default=0.0,
        )
        scored.append((best_ratio, c))
    scored.sort(key=lambda x: x[0], reverse=True)
    if scored and scored[0][0] >= 0.72 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.1):
        best = scored[0][1]
        return str(best["cardId"]), str(best.get("title") or best.get("label") or best["cardId"])

    return None


def resolve_card_id(
    client: YotoClient,
    *,
    card_id: str | None = None,
    playlist_name: str | None = None,
    cards: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """Resolve ``card_id`` or ``playlist_name`` to ``(cardId, title)``."""
    if card_id and card_id.strip():
        cid = card_id.strip()
        if cards:
            for c in cards:
                if c.get("cardId") == cid:
                    return cid, str(c.get("title") or c.get("label") or cid)
        return cid, cid

    if not playlist_name or not playlist_name.strip():
        raise YotoPlaylistNotFoundError("No playlist_id or playlist name provided.")

    all_cards = cards if cards is not None else client.list_my_cards()
    matched = match_card_in_list(playlist_name, all_cards)
    if matched:
        return matched

    scored = sorted(
        (
            difflib.SequenceMatcher(
                None,
                playlist_name.strip().lower(),
                str(c.get("title") or c.get("label") or "").strip().lower(),
            ).ratio(),
            c,
        )
        for c in all_cards
    )
    scored.reverse()
    candidates = ", ".join(
        f"{c.get('cardId')}:{c.get('title') or c.get('label')!r}" for _, c in scored[:5]
    )
    raise YotoPlaylistNotFoundError(
        f"Could not uniquely match playlist {playlist_name!r}. Closest: {candidates or '(none)'}"
    )


def upload_media_for_tracks(
    client: YotoClient,
    specs: list[dict[str, Any]],
    *,
    icon_auto_convert: str = "auto",
    loudnorm: bool = False,
    workers: int = 4,
) -> list[dict[str, Any]]:
    """Upload audio and deduplicated icons concurrently without holding any card lock.

    Each spec in *specs* must have:
      - ``audio``: Path | str
      - ``icon``: Path | str | None (optional)
      - ``title``: str (optional, defaults to audio stem)
      - ``track_title``: str (optional, defaults to audio filename)

    Returns a list of prepared track dicts in the original order, each containing
    ``title``, ``track_title``, ``transcode``, and ``icon_ref``.
    """
    normalized: list[dict[str, Any]] = []
    for s in specs:
        audio = Path(s["audio"])
        icon = Path(s["icon"]) if s.get("icon") else None
        normalized.append(
            {
                "audio": audio,
                "icon": icon if (icon and icon.is_file()) else None,
                "title": (s.get("title") or audio.stem).strip(),
                "track_title": (s.get("track_title") or audio.name).strip(),
            }
        )

    unique_icons: dict[Path, str] = {}
    icon_paths = sorted({s["icon"] for s in normalized if s["icon"] is not None})
    max_workers = max(1, min(workers, max(len(normalized), len(icon_paths), 1)))

    def _do_icon(ip: Path) -> tuple[Path, str]:
        res = client.upload_icon(ip, auto_convert=icon_auto_convert, filename=ip.stem)
        media_id = res.get("mediaId") or res.get("displayIconId")
        if not media_id:
            raise RuntimeError(f"Icon upload returned no mediaId for {ip}: {res}")
        return ip, f"yoto:#{media_id}"

    def _do_audio(idx: int, spec: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        tc = client.upload_audio(spec["audio"], loudnorm=loudnorm)
        return idx, tc

    if icon_paths:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(_do_icon, ip) for ip in icon_paths]
            for fut in as_completed(futs):
                ip, icon_ref = fut.result()
                unique_icons[ip] = icon_ref

    transcoded_by_idx: dict[int, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_do_audio, i, s) for i, s in enumerate(normalized)]
        for fut in as_completed(futs):
            idx, tc = fut.result()
            transcoded_by_idx[idx] = tc

    prepared: list[dict[str, Any]] = []
    for idx, spec in enumerate(normalized):
        prepared.append(
            {
                "title": spec["title"],
                "track_title": spec["track_title"],
                "transcode": transcoded_by_idx[idx],
                "icon_ref": unique_icons.get(spec["icon"]) if spec["icon"] else None,
            }
        )
    return prepared


def append_tracks_to_card(
    client: YotoClient,
    card_id: str,
    specs: list[dict[str, Any]],
    *,
    icon_auto_convert: str = "auto",
    loudnorm: bool = False,
    workers: int = 4,
) -> dict[str, Any]:
    """Upload audio/icons and safely append them to *card_id* under a per-playlist lock.

    Media upload runs outside the lock so concurrent tasks don't block each other
    during slow transcoding; the read-modify-write (`GET /content/{cardId}` ->
    append -> `POST /content`) is strictly serialized per `card_id`.
    """
    if not specs:
        raise ValueError("No tracks provided to append.")

    prepared = upload_media_for_tracks(
        client,
        specs,
        icon_auto_convert=icon_auto_convert,
        loudnorm=loudnorm,
        workers=workers,
    )

    lock = get_playlist_lock(card_id)
    with lock:
        existing = client.get_card(card_id)
        updated_card = copy.deepcopy(existing)
        content = updated_card.setdefault("content", {})
        chapters = list(content.get("chapters", []))
        existing_count = len(chapters)

        if existing_count + len(prepared) > YOTO_MAX_TRACKS:
            raise YotoTrackLimitError(
                f"Appending {len(prepared)} track(s) to {existing_count} existing tracks "
                f"would exceed Yoto's {YOTO_MAX_TRACKS}-track limit."
            )

        new_chapters = [
            build_chapter(
                title=item["title"],
                track_title=item["track_title"],
                overlay_label=str(existing_count + 1 + idx),
                transcode=item["transcode"],
                icon_ref=item["icon_ref"],
            )
            for idx, item in enumerate(prepared)
        ]

        updated_card["cardId"] = card_id
        content["chapters"] = chapters + new_chapters
        content.setdefault("playbackType", "linear")
        content.setdefault("config", {"resumeTimeout": 2592000})
        total_dur, total_size = recompute_card_media_totals(updated_card)

        # Strip read-only server fields before POST /content (full-replacement write)
        for ro_field in ("createdAt", "updatedAt", "userId"):
            updated_card.pop(ro_field, None)

        saved = client.save_card(updated_card)
        card = saved.get("card", saved) if isinstance(saved, dict) else saved

    return {
        "status": "appended",
        "cardId": card.get("cardId", card_id) if isinstance(card, dict) else card_id,
        "title": (
            card.get("title", updated_card.get("title", ""))
            if isinstance(card, dict)
            else updated_card.get("title", "")
        ),
        "previous_tracks": existing_count,
        "added_tracks": len(new_chapters),
        "total_tracks": existing_count + len(new_chapters),
        "total_duration_sec": total_dur,
        "total_size_mb": round(total_size / (1024 * 1024), 2),
    }


def _cli_main() -> None:
    parser = argparse.ArgumentParser(description="Yoto Developer API helper CLI")
    parser.add_argument(
        "--auth-file",
        default=str(DEFAULT_AUTH_PATH),
        help=f"Path to token JSON file (default: {DEFAULT_AUTH_PATH})",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_login = sub.add_parser("login", help="Authorize via browser using OAuth 2.0 PKCE")
    p_login.add_argument("--client-id", default=DEFAULT_CLIENT_ID)
    p_login.add_argument("--scopes", default=DEFAULT_SCOPES)
    p_login.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_login.add_argument("--no-open", action="store_true")
    p_login.add_argument("--timeout", type=float, default=300.0)

    sub.add_parser("status", help="Inspect saved auth metadata (redacts tokens)")
    sub.add_parser("list-cards", help="List MYO playlists in your Yoto account")

    args = parser.parse_args()
    auth_path = Path(args.auth_file).expanduser()

    if args.cmd == "login":
        data = pkce_login(
            args.client_id,
            auth_path=auth_path,
            scopes=args.scopes,
            port=args.port,
            open_browser=not args.no_open,
            timeout=args.timeout,
        )
        print(
            json.dumps(
                {
                    "status": "ok",
                    "auth_file": str(auth_path),
                    "client_id": data["client_id"],
                    "has_refresh_token": bool(data.get("refresh_token")),
                    "expires_at": data.get("expires_at"),
                },
                indent=2,
            )
        )
        return

    if args.cmd == "status":
        print(json.dumps(get_auth_status(auth_path), indent=2, ensure_ascii=False))
        return

    client = YotoClient(auth_path)
    if args.cmd == "list-cards":
        cards = client.list_my_cards()
        print(json.dumps(cards, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    try:
        _cli_main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
