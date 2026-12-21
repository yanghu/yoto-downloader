"""Application-level Yoto service: shortlist persistence, playlist caching, and uploads.

Bridges `yoto_api.py` (pure stdlib Yoto Developer API client) with the FastAPI
service, downloader background tasks, and Song Manager Web UI.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import config
from file_manager import archive_selected, resolve_song_files
from yoto_api import (
    YotoAPIError,
    YotoClient,
    YotoNotConfiguredError,
    YotoPlaylistNotFoundError,
    YotoTrackLimitError,
    append_tracks_to_card,
    get_auth_status,
    is_auth_configured,
    match_card_in_list,
    resolve_card_id,
)

logger = logging.getLogger(__name__)

# Sentinel label placed at the top of iOS Shortcut choice lists so users can
# pick "download only" without needing an extra If-branch in Shortcuts.
DOWNLOAD_ONLY_CHOICE = "仅下载到 NAS"

_DOWNLOAD_ONLY_SENTINELS = {
    "",
    "none",
    "null",
    "download_only",
    "download-only",
    "仅下载",
    "仅下载到 nas",
    "仅下载到nas",
    "仅下载（不传 yoto）",
    "仅下载(不传yoto)",
}

# Thread-safe client singleton and playlist metadata cache
_service_lock = threading.Lock()
_client_instance: YotoClient | None = None
_client_auth_path: str | None = None

_cards_cache: list[dict[str, Any]] | None = None
_cards_cache_at: float = 0.0
_cards_cache_auth_path: str | None = None


def reset_service_state() -> None:
    """Reset cached client and playlist metadata (primarily for unit tests)."""
    global _client_instance, _client_auth_path, _cards_cache, _cards_cache_at, _cards_cache_auth_path
    with _service_lock:
        _client_instance = None
        _client_auth_path = None
        _cards_cache = None
        _cards_cache_at = 0.0
        _cards_cache_auth_path = None


def invalidate_playlist_cache() -> None:
    """Clear the in-memory `/content/mine` playlist cache."""
    global _cards_cache, _cards_cache_at
    with _service_lock:
        _cards_cache = None
        _cards_cache_at = 0.0


def normalize_playlist_request(
    playlist_id: str | None = None,
    playlist: str | None = None,
) -> tuple[str | None, str | None]:
    """Normalize optional playlist inputs, treating download-only sentinels as None."""
    clean_id = (playlist_id or "").strip()
    clean_name = (playlist or "").strip()

    if clean_id.lower() in _DOWNLOAD_ONLY_SENTINELS:
        clean_id = ""
    if clean_name.lower() in _DOWNLOAD_ONLY_SENTINELS:
        clean_name = ""

    return (clean_id or None), (clean_name or None)


def _normalize_shortlist_entries(raw_items: list[Any]) -> list[dict[str, str]]:
    """Normalize shortlist items to ``[{"cardId": ..., "label": ...}]`` without duplicates."""
    seen: set[str] = set()
    normalized: list[dict[str, str]] = []
    for item in raw_items:
        card_id = ""
        label = ""
        if isinstance(item, str):
            text = item.strip()
            if not text:
                continue
            if ":" in text:
                card_id, label = text.split(":", 1)
            else:
                card_id = text
        elif isinstance(item, dict):
            card_id = str(item.get("cardId") or item.get("id") or "").strip()
            label = str(item.get("label") or item.get("title") or item.get("name") or "").strip()
        card_id = card_id.strip()
        label = label.strip()
        if not card_id or card_id in seen:
            continue
        seen.add(card_id)
        normalized.append({"cardId": card_id, "label": label})
    return normalized


def parse_shortlist_env(raw: str) -> list[dict[str, str]]:
    """Parse ``YOTO_PLAYLIST_SHORTLIST`` from JSON array or comma-separated ``cardId:Label`` syntax."""
    text = (raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return _normalize_shortlist_entries(parsed)
        except json.JSONDecodeError as exc:
            logger.warning("Invalid JSON in YOTO_PLAYLIST_SHORTLIST: %s", exc)
            return []
    parts = [p.strip() for p in text.replace("\n", ",").replace(";", ",").split(",")]
    return _normalize_shortlist_entries(parts)


def load_shortlist() -> list[dict[str, str]]:
    """Load shortlist from ``YOTO_SHORTLIST_FILE`` if present, else ``YOTO_PLAYLIST_SHORTLIST`` env."""
    shortlist_path = Path(config.YOTO_SHORTLIST_FILE).expanduser()
    if shortlist_path.is_file():
        try:
            data = json.loads(shortlist_path.read_text(encoding="utf-8"))
            items = data.get("playlists", data) if isinstance(data, dict) else data
            if isinstance(items, list):
                return _normalize_shortlist_entries(items)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Could not read shortlist file %s: %s", shortlist_path, exc)
    return parse_shortlist_env(config.YOTO_PLAYLIST_SHORTLIST)


def save_shortlist(entries: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Persist shortlist entries atomically to ``YOTO_SHORTLIST_FILE``."""
    normalized = _normalize_shortlist_entries(entries)
    shortlist_path = Path(config.YOTO_SHORTLIST_FILE).expanduser()
    shortlist_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = shortlist_path.with_suffix(shortlist_path.suffix + f".{os.getpid()}.tmp")
    payload = {"playlists": normalized}
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, shortlist_path)
    return normalized


def is_configured() -> bool:
    """Return True when Yoto OAuth credentials are available."""
    return is_auth_configured(config.YOTO_AUTH_FILE)


def get_client() -> YotoClient:
    """Return a shared, thread-safe YotoClient for the configured auth file."""
    global _client_instance, _client_auth_path
    auth_path = str(Path(config.YOTO_AUTH_FILE).expanduser())
    with _service_lock:
        if _client_instance is None or _client_auth_path != auth_path:
            _client_instance = YotoClient(auth_path)
            _client_auth_path = auth_path
        elif not Path(auth_path).is_file():
            _client_instance = None
            _client_auth_path = None
            raise YotoNotConfiguredError(f"Yoto auth file not found: {auth_path}")
        return _client_instance


def _get_warm_cached_cards() -> list[dict[str, Any]] | None:
    auth_path = str(Path(config.YOTO_AUTH_FILE).expanduser())
    ttl = max(0, int(config.YOTO_PLAYLIST_CACHE_TTL))
    with _service_lock:
        if (
            _cards_cache is not None
            and _cards_cache_auth_path == auth_path
            and (time.time() - _cards_cache_at) < ttl
        ):
            return list(_cards_cache)
    return None


def get_my_cards(*, refresh: bool = False) -> tuple[list[dict[str, Any]], bool]:
    """Fetch MYO playlists from ``GET /content/mine`` with TTL caching.

    Returns ``(cards, from_cache)``.
    """
    global _cards_cache, _cards_cache_at, _cards_cache_auth_path
    if not refresh:
        warm = _get_warm_cached_cards()
        if warm is not None:
            return warm, True

    client = get_client()
    cards = client.list_my_cards()
    auth_path = str(Path(config.YOTO_AUTH_FILE).expanduser())
    with _service_lock:
        _cards_cache = list(cards)
        _cards_cache_at = time.time()
        _cards_cache_auth_path = auth_path
    return list(cards), False


def get_status() -> dict[str, Any]:
    """Return redacted Yoto integration status and shortlist summary."""
    status = get_auth_status(config.YOTO_AUTH_FILE)
    shortlist = load_shortlist()
    status["shortlist"] = shortlist
    status["shortlist_count"] = len(shortlist)
    status["shortlist_file"] = config.YOTO_SHORTLIST_FILE
    status["auto_archive_default"] = config.YOTO_AUTO_ARCHIVE_DEFAULT
    return status


def _extract_cover_url(card: dict[str, Any] | None) -> str | None:
    if not isinstance(card, dict):
        return None
    meta = card.get("metadata")
    if isinstance(meta, dict):
        cover = meta.get("cover")
        if isinstance(cover, dict):
            return cover.get("imageL") or cover.get("imageM") or cover.get("imageS")
    return None


def list_playlists(*, shortlist_only: bool = False, refresh: bool = False) -> dict[str, Any]:
    """Return shortlisted playlists first, plus optional full MYO playlist list and iOS Shortcut helpers."""
    shortlist_entries = load_shortlist()
    configured = is_configured()
    cards: list[dict[str, Any]] = []
    from_cache = False
    warning: str | None = None

    if configured:
        all_have_labels = bool(shortlist_entries) and all(e.get("label") for e in shortlist_entries)
        if shortlist_only and not refresh and all_have_labels:
            # Fast 0ms path for iOS Shortcuts: use warm cache if available, avoid blocking on network
            warm = _get_warm_cached_cards()
            if warm is not None:
                cards = warm
                from_cache = True
        else:
            try:
                cards, from_cache = get_my_cards(refresh=refresh)
            except (YotoAPIError, YotoNotConfiguredError) as exc:
                warning = str(exc)
                logger.warning("Failed to fetch Yoto playlists: %s", exc)
                if not shortlist_only:
                    raise

    cards_by_id = {str(c.get("cardId")): c for c in cards if c.get("cardId")}
    shortlisted_items: list[dict[str, Any]] = []
    shortlist_ids: set[str] = set()

    for entry in shortlist_entries:
        cid = entry["cardId"]
        shortlist_ids.add(cid)
        live = cards_by_id.get(cid)
        live_title = str(live.get("title") or "").strip() if live else ""
        label = entry.get("label") or live_title or cid
        shortlisted_items.append(
            {
                "cardId": cid,
                "title": live_title or label,
                "label": label,
                "shortlisted": True,
                "updatedAt": live.get("updatedAt") if live else None,
                "coverUrl": _extract_cover_url(live),
            }
        )

    other_items: list[dict[str, Any]] = []
    if not shortlist_only and cards:
        remaining = [c for c in cards if str(c.get("cardId") or "") not in shortlist_ids]
        remaining.sort(key=lambda c: str(c.get("updatedAt") or ""), reverse=True)
        for c in remaining:
            cid = str(c.get("cardId"))
            title = str(c.get("title") or "(untitled)").strip()
            other_items.append(
                {
                    "cardId": cid,
                    "title": title,
                    "label": title,
                    "shortlisted": False,
                    "updatedAt": c.get("updatedAt"),
                    "coverUrl": _extract_cover_url(c),
                }
            )

    playlists = shortlisted_items + other_items

    # Build iOS Shortcut-friendly ordered choice list and label->cardId map
    choice_source = shortlisted_items if shortlisted_items else playlists[:10]
    shortcut_choices = [DOWNLOAD_ONLY_CHOICE]
    shortcut_menu: dict[str, str] = {DOWNLOAD_ONLY_CHOICE: ""}
    used_labels: set[str] = {DOWNLOAD_ONLY_CHOICE}

    for item in choice_source:
        display = item["label"] or item["title"] or item["cardId"]
        if display in used_labels:
            display = f"{display} ({item['cardId']})"
        used_labels.add(display)
        shortcut_choices.append(display)
        shortcut_menu[display] = item["cardId"]

    result: dict[str, Any] = {
        "configured": configured,
        "cached": from_cache,
        "shortlist": shortlisted_items,
        "playlists": playlists,
        "shortcut_choices": shortcut_choices,
        "shortcut_menu": shortcut_menu,
    }
    if warning:
        result["warning"] = warning
    return result


def resolve_target_playlist(
    *,
    playlist_id: str | None = None,
    playlist: str | None = None,
) -> tuple[str, str]:
    """Resolve ``playlist_id`` or ``playlist`` name to ``(cardId, display_title)``.

    Checks shortlist and warm cache first so shortlist requests from iOS Shortcuts
    resolve in 0ms without blocking on a Yoto API roundtrip.
    """
    clean_id, clean_name = normalize_playlist_request(playlist_id, playlist)
    if not clean_id and not clean_name:
        raise YotoPlaylistNotFoundError("No playlist_id or playlist name provided.")

    if not is_configured():
        raise YotoNotConfiguredError("Yoto API 未配置认证文件，无法自动上传到歌单")

    shortlist = load_shortlist()
    warm_cards = _get_warm_cached_cards()

    if clean_id:
        for entry in shortlist:
            if entry["cardId"] == clean_id:
                return clean_id, entry["label"] or clean_id
        if warm_cards:
            for c in warm_cards:
                if c.get("cardId") == clean_id:
                    return clean_id, str(c.get("title") or clean_id)
        return clean_id, clean_id

    assert clean_name is not None
    # 1. Instant match against shortlist (by cardId, exact label, substring, or fuzzy)
    matched = match_card_in_list(clean_name, shortlist)
    if matched:
        return matched

    # 2. Match against warm cached cards
    if warm_cards is not None:
        matched = match_card_in_list(clean_name, warm_cards)
        if matched:
            return matched

    # 3. Live lookup from GET /content/mine (refresh once if warm cache missed)
    cards, _ = get_my_cards(refresh=(warm_cards is not None))
    client = get_client()
    return resolve_card_id(client, playlist_name=clean_name, cards=cards)


def append_tracks_to_playlist(
    specs: list[dict[str, Any]],
    *,
    playlist_id: str | None = None,
    playlist: str | None = None,
    loudnorm: bool = False,
    workers: int = 4,
) -> dict[str, Any]:
    """Upload local audio/icon specs and append them safely to the resolved Yoto playlist."""
    card_id, _matched_title = resolve_target_playlist(
        playlist_id=playlist_id,
        playlist=playlist,
    )
    client = get_client()
    result = append_tracks_to_card(
        client,
        card_id,
        specs,
        icon_auto_convert="auto",
        loudnorm=loudnorm,
        workers=workers,
    )
    invalidate_playlist_cache()
    return result


def upload_downloaded_songs(
    paths: list[str],
    *,
    playlist_id: str | None = None,
    playlist: str | None = None,
    auto_archive: bool = False,
    loudnorm: bool = False,
    workers: int = 4,
) -> dict[str, Any]:
    """Upload one or more already-downloaded songs from ``/downloads`` to a Yoto playlist."""
    if not paths:
        raise ValueError("No song paths provided.")

    resolved, path_errors = resolve_song_files(paths)
    if not resolved:
        raise ValueError(
            "No valid audio files found: " + "; ".join(path_errors or ["empty selection"])
        )

    specs = [
        {
            "audio": item["audio_path"],
            "icon": item["cover_path"],
            "title": item["display_name"],
            "track_title": os.path.basename(item["audio_path"]),
        }
        for item in resolved
    ]

    upload_result = append_tracks_to_playlist(
        specs,
        playlist_id=playlist_id,
        playlist=playlist,
        loudnorm=loudnorm,
        workers=workers,
    )

    archived_count = 0
    archive_errors: list[str] = []
    if auto_archive:
        arch_res = archive_selected([item["audio_rel"] for item in resolved])
        archived_count = arch_res.get("archived", 0)
        archive_errors = arch_res.get("errors", [])

    upload_result["uploaded_paths"] = [item["audio_rel"] for item in resolved]
    upload_result["skipped_errors"] = path_errors
    upload_result["archived"] = archived_count
    upload_result["archive_errors"] = archive_errors
    return upload_result


__all__ = [
    "DOWNLOAD_ONLY_CHOICE",
    "YotoAPIError",
    "YotoNotConfiguredError",
    "YotoPlaylistNotFoundError",
    "YotoTrackLimitError",
    "append_tracks_to_playlist",
    "get_client",
    "get_my_cards",
    "get_status",
    "invalidate_playlist_cache",
    "is_configured",
    "list_playlists",
    "load_shortlist",
    "normalize_playlist_request",
    "parse_shortlist_env",
    "reset_service_state",
    "resolve_target_playlist",
    "save_shortlist",
    "upload_downloaded_songs",
]
