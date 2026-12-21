"""Unit tests for Yoto Developer API client, service layer, downloader integration, and endpoints."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import struct
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

import config
import downloader
import yoto_api
import yoto_service
from main import app
from validator import _seen


def _make_fake_png(width: int, height: int) -> bytes:
    """Construct minimal PNG header bytes with given width/height for 16x16 detection tests."""
    return b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + struct.pack(">II", width, height) + b"\x08\x06\x00\x00\x00"


def _write_auth_file(path: Path, *, expires_in: int = 3600) -> Path:
    now = int(time.time())
    data = {
        "client_id": "tpc_test_client",
        "redirect_uri": "http://127.0.0.1:8787/callback",
        "scope": yoto_api.DEFAULT_SCOPES,
        "token_type": "Bearer",
        "access_token": "secret_access_token_xyz",
        "refresh_token": "secret_refresh_token_abc",
        "expires_at": now + expires_in,
        "updated_at": now,
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def reset_yoto_state(tmp_path, monkeypatch):
    """Isolate Yoto config files and service caches for every test."""
    monkeypatch.setattr(config, "YOTO_CONFIG_DIR", str(tmp_path / "yoto-config"))
    monkeypatch.setattr(config, "YOTO_AUTH_FILE", str(tmp_path / "yoto-config" / "auth.json"))
    monkeypatch.setattr(config, "YOTO_SHORTLIST_FILE", str(tmp_path / "yoto-config" / "shortlist.json"))
    monkeypatch.setattr(config, "YOTO_PLAYLIST_SHORTLIST", "")
    monkeypatch.setattr(config, "YOTO_PLAYLIST_CACHE_TTL", 300)
    monkeypatch.setattr(config, "YOTO_AUTO_ARCHIVE_DEFAULT", False)
    yoto_service.reset_service_state()
    _seen.clear()
    yield
    yoto_service.reset_service_state()
    _seen.clear()


# ---------------------------------------------------------------------------
# yoto_api low-level tests
# ---------------------------------------------------------------------------


def test_generate_pkce_pair_valid_s256():
    verifier, challenge = yoto_api.generate_pkce_pair()
    expected = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    assert challenge == expected
    assert len(verifier) >= 40


def test_16x16_detection():
    assert yoto_api._is_exact_16x16_png_or_gif(_make_fake_png(16, 16)) is True
    assert yoto_api._is_exact_16x16_png_or_gif(_make_fake_png(32, 32)) is False
    gif16 = b"GIF89a" + struct.pack("<HH", 16, 16) + b"\x00\x00"
    assert yoto_api._is_exact_16x16_png_or_gif(gif16) is True
    assert yoto_api._is_exact_16x16_png_or_gif(b"\xff\xd8\xff\xe0jpegbytes") is False


def test_get_auth_status_redacts_tokens_and_handles_missing(tmp_path):
    missing = tmp_path / "missing.json"
    st_missing = yoto_api.get_auth_status(missing)
    assert st_missing["configured"] is False
    assert st_missing["has_access_token"] is False

    auth_file = _write_auth_file(tmp_path / "auth.json")
    st_ok = yoto_api.get_auth_status(auth_file)
    assert st_ok["configured"] is True
    assert st_ok["has_access_token"] is True
    assert st_ok["has_refresh_token"] is True
    assert "secret_access_token_xyz" not in json.dumps(st_ok)
    assert "secret_refresh_token_abc" not in json.dumps(st_ok)


def test_client_refreshes_expired_token_and_persists(tmp_path):
    auth_file = _write_auth_file(tmp_path / "auth.json", expires_in=-60)
    client = yoto_api.YotoClient(auth_file)

    with patch("yoto_api._token_exchange", return_value={
        "access_token": "new_access_token",
        "refresh_token": "new_refresh_token",
        "expires_in": 7200,
    }) as mock_ex:
        token = client.get_access_token()

    assert token == "new_access_token"
    mock_ex.assert_called_once()
    saved = json.loads(auth_file.read_text(encoding="utf-8"))
    assert saved["access_token"] == "new_access_token"
    assert saved["refresh_token"] == "new_refresh_token"


def test_upload_icon_auto_convert_modes_and_multipart_fallback(tmp_path):
    auth_file = _write_auth_file(tmp_path / "auth.json")
    client = yoto_api.YotoClient(auth_file)

    png16 = tmp_path / "pixel.png"
    png16.write_bytes(_make_fake_png(16, 16))
    with patch.object(client, "request_json", return_value={"displayIcon": {"mediaId": "m16"}}) as mock_req:
        res = client.upload_icon(png16, auto_convert="auto")
    assert res["mediaId"] == "m16"
    assert mock_req.call_args.kwargs["params"]["autoConvert"] == "false"

    jpg_cover = tmp_path / "song_square.jpg"
    jpg_cover.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    # Simulate 415 on raw bytes -> fallback to multipart/form-data
    with patch.object(
        client,
        "request_json",
        side_effect=[
            yoto_api.YotoAPIError(415, "Unsupported Media Type"),
            {"displayIcon": {"mediaId": "m_jpg"}},
        ],
    ) as mock_req:
        res2 = client.upload_icon(jpg_cover, auto_convert="auto")
    assert res2["mediaId"] == "m_jpg"
    assert mock_req.call_count == 2
    assert mock_req.call_args_list[0].kwargs["params"]["autoConvert"] == "true"
    assert mock_req.call_args_list[1].kwargs["extra_headers"]["Content-Type"].startswith("multipart/form-data;")


def test_append_tracks_to_card_preserves_fields_and_strips_readonly(tmp_path):
    auth_file = _write_auth_file(tmp_path / "auth.json")
    client = yoto_api.YotoClient(auth_file)

    audio = tmp_path / "Wheels.m4a"
    audio.write_bytes(b"fake-m4a-data")
    icon = tmp_path / "Wheels_square.jpg"
    icon.write_bytes(b"\xff\xd8\xff\xe0fakejpg")

    existing_card = {
        "cardId": "iokCp",
        "title": "Octonaught",
        "slug": "octonaught-slug",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-02-01T00:00:00Z",
        "userId": "user-123",
        "metadata": {
            "description": "Kids favorite",
            "cover": {"imageL": "https://cdn.yotoplay.com/cover.jpg"},
            "media": {"duration": 100, "fileSize": 1000},
        },
        "content": {
            "playbackType": "linear",
            "config": {"resumeTimeout": 2592000, "onlineOnly": False},
            "chapters": [
                {
                    "key": "existing01",
                    "title": "Track 1",
                    "overlayLabel": "1",
                    "duration": 100,
                    "fileSize": 1000,
                    "tracks": [{"key": "t1", "duration": 100, "fileSize": 1000}],
                }
            ],
        },
    }

    saved_payloads = []

    def fake_save(payload):
        saved_payloads.append(payload)
        return {"card": payload}

    with patch.object(client, "upload_icon", return_value={"mediaId": "icon_sha_1"}), \
         patch.object(client, "upload_audio", return_value={
             "transcodedSha256": "audio_sha_1",
             "duration": 150,
             "fileSize": 2500,
             "format": "opus",
             "channels": "stereo",
         }), \
         patch.object(client, "get_card", return_value=existing_card), \
         patch.object(client, "save_card", side_effect=fake_save):
        res = yoto_api.append_tracks_to_card(
            client,
            "iokCp",
            [{"audio": audio, "icon": icon, "title": "Wheels on the Bus", "track_title": "Wheels.m4a"}],
        )

    assert res["status"] == "appended"
    assert res["previous_tracks"] == 1
    assert res["added_tracks"] == 1
    assert res["total_tracks"] == 2
    assert res["total_duration_sec"] == 250

    payload = saved_payloads[0]
    # Read-only fields stripped
    assert "createdAt" not in payload
    assert "updatedAt" not in payload
    assert "userId" not in payload
    # Preserved existing fields
    assert payload["slug"] == "octonaught-slug"
    assert payload["metadata"]["description"] == "Kids favorite"
    assert payload["metadata"]["cover"]["imageL"] == "https://cdn.yotoplay.com/cover.jpg"
    assert payload["content"]["config"]["onlineOnly"] is False
    # Recomputed totals
    assert payload["metadata"]["media"] == {"duration": 250, "fileSize": 3500}
    # Appended chapter details
    assert len(payload["content"]["chapters"]) == 2
    ch2 = payload["content"]["chapters"][1]
    assert ch2["title"] == "Wheels on the Bus"
    assert ch2["overlayLabel"] == "2"
    assert ch2["display"] == {"icon16x16": "yoto:#icon_sha_1"}
    assert ch2["tracks"][0]["trackUrl"] == "yoto:#audio_sha_1"


def test_append_tracks_enforces_100_track_limit(tmp_path):
    auth_file = _write_auth_file(tmp_path / "auth.json")
    client = yoto_api.YotoClient(auth_file)
    audio = tmp_path / "TooMany.m4a"
    audio.write_bytes(b"data")

    full_card = {
        "cardId": "full1",
        "title": "Full Card",
        "content": {"chapters": [{"key": f"k{i}", "duration": 10, "fileSize": 100} for i in range(100)]},
    }

    with patch.object(client, "upload_audio", return_value={
        "transcodedSha256": "sha", "duration": 10, "fileSize": 100, "format": "opus", "channels": "stereo"
    }), patch.object(client, "get_card", return_value=full_card):
        with pytest.raises(yoto_api.YotoTrackLimitError):
            yoto_api.append_tracks_to_card(client, "full1", [{"audio": audio, "title": "101st"}])


def test_concurrent_appends_to_same_playlist_do_not_lose_tracks(tmp_path):
    """Two threads appending concurrently to the same cardId must serialize GET->POST."""
    auth_file = _write_auth_file(tmp_path / "auth.json")
    client = yoto_api.YotoClient(auth_file)

    a1 = tmp_path / "A.m4a"
    a2 = tmp_path / "B.m4a"
    a1.write_bytes(b"a")
    a2.write_bytes(b"b")

    # Shared mutable "server" state
    server_card = {
        "cardId": "sharedCard",
        "title": "Octonaught",
        "metadata": {"media": {"duration": 60, "fileSize": 500}},
        "content": {
            "chapters": [{"key": "init", "title": "Init", "overlayLabel": "1", "duration": 60, "fileSize": 500}]
        },
    }

    def fake_get_card(cid):
        snapshot = copy.deepcopy(server_card)
        time.sleep(0.05)  # widen race window if lock were missing
        return snapshot

    def fake_save_card(payload):
        nonlocal server_card
        server_card = copy.deepcopy(payload)
        return {"card": server_card}

    def fake_upload_audio(path, **kwargs):
        return {
            "transcodedSha256": f"sha_{Path(path).stem}",
            "duration": 100,
            "fileSize": 1000,
            "format": "opus",
            "channels": "stereo",
        }

    errors = []

    def worker(audio_path, title):
        try:
            yoto_api.append_tracks_to_card(client, "sharedCard", [{"audio": audio_path, "title": title}])
        except Exception as exc:
            errors.append(exc)

    with patch.object(client, "upload_audio", side_effect=fake_upload_audio), \
         patch.object(client, "get_card", side_effect=fake_get_card), \
         patch.object(client, "save_card", side_effect=fake_save_card):
        t1 = threading.Thread(target=worker, args=(a1, "Song A"))
        t2 = threading.Thread(target=worker, args=(a2, "Song B"))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

    assert errors == []
    chapters = server_card["content"]["chapters"]
    assert len(chapters) == 3
    assert {ch["title"] for ch in chapters} == {"Init", "Song A", "Song B"}
    assert [ch["overlayLabel"] for ch in chapters] == ["1", "2", "3"]
    assert server_card["metadata"]["media"] == {"duration": 260, "fileSize": 2500}


# ---------------------------------------------------------------------------
# yoto_service shortlist, cache, and upload tests
# ---------------------------------------------------------------------------


def test_shortlist_env_parsing_and_file_persistence(tmp_path, monkeypatch):
    monkeypatch.setattr(
        config,
        "YOTO_PLAYLIST_SHORTLIST",
        "iokCp:Octonaught, gZ2gH:Music 2026, 4biVM:Adelia 2026, 54Dbp:NumberBlocks Party",
    )
    loaded = yoto_service.load_shortlist()
    assert [x["cardId"] for x in loaded] == ["iokCp", "gZ2gH", "4biVM", "54Dbp"]
    assert loaded[0]["label"] == "Octonaught"

    # Saving shortlist.json overrides env var
    yoto_service.save_shortlist([{"cardId": "4biVM", "label": "Adelia 2026"}])
    reloaded = yoto_service.load_shortlist()
    assert reloaded == [{"cardId": "4biVM", "label": "Adelia 2026"}]


def test_normalize_playlist_request_handles_shortcut_sentinels():
    assert yoto_service.normalize_playlist_request(None, "仅下载到 NAS") == (None, None)
    assert yoto_service.normalize_playlist_request("", "none") == (None, None)
    assert yoto_service.normalize_playlist_request("iokCp", None) == ("iokCp", None)
    assert yoto_service.normalize_playlist_request(None, "Octonaught") == (None, "Octonaught")


def test_list_playlists_shortlist_only_skips_network_when_labeled(tmp_path, monkeypatch):
    auth_file = Path(config.YOTO_AUTH_FILE)
    auth_file.parent.mkdir(parents=True, exist_ok=True)
    _write_auth_file(auth_file)
    monkeypatch.setattr(
        config,
        "YOTO_PLAYLIST_SHORTLIST",
        "iokCp:Octonaught,gZ2gH:Music 2026",
    )

    with patch("yoto_service.get_my_cards", side_effect=AssertionError("Should not call network")):
        data = yoto_service.list_playlists(shortlist_only=True, refresh=False)

    assert data["configured"] is True
    assert [p["cardId"] for p in data["playlists"]] == ["iokCp", "gZ2gH"]
    assert data["shortcut_choices"] == [yoto_service.DOWNLOAD_ONLY_CHOICE, "Octonaught", "Music 2026"]
    assert data["shortcut_menu"] == {
        yoto_service.DOWNLOAD_ONLY_CHOICE: "",
        "Octonaught": "iokCp",
        "Music 2026": "gZ2gH",
    }


def test_upload_downloaded_songs_path_traversal_and_auto_archive(tmp_path):
    audio_dir = tmp_path / "audio" / "2026-12"
    cover_dir = tmp_path / "covers" / "2026-12"
    cropped_dir = tmp_path / "covers-cropped" / "2026-12"
    arch_audio = tmp_path / "archive" / "audio"
    arch_cover = tmp_path / "archive" / "covers"
    arch_cropped = tmp_path / "archive" / "covers-cropped"
    for d in (audio_dir, cover_dir, cropped_dir, arch_audio, arch_cover, arch_cropped):
        d.mkdir(parents=True)

    (audio_dir / "Baby Shark - Pinkfong.m4a").write_bytes(b"m4a")
    (cropped_dir / "Baby Shark - Pinkfong_square.jpg").write_bytes(b"jpg")

    with patch("file_manager.AUDIO_BASE_DIR", str(tmp_path / "audio")), \
         patch("file_manager.COVER_BASE_DIR", str(tmp_path / "covers")), \
         patch("file_manager.COVER_CROPPED_BASE_DIR", str(tmp_path / "covers-cropped")), \
         patch("file_manager.ARCHIVE_AUDIO_DIR", str(arch_audio)), \
         patch("file_manager.ARCHIVE_COVER_DIR", str(arch_cover)), \
         patch("file_manager.ARCHIVE_COVER_CROPPED_DIR", str(arch_cropped)), \
         patch("yoto_service.append_tracks_to_playlist", return_value={
             "status": "appended",
             "cardId": "iokCp",
             "title": "Octonaught",
             "previous_tracks": 5,
             "added_tracks": 1,
             "total_tracks": 6,
             "total_duration_sec": 600,
             "total_size_mb": 5.0,
         }) as mock_append:
        # Path traversal should fail cleanly
        with pytest.raises(ValueError, match="Invalid path"):
            yoto_service.upload_downloaded_songs(["audio/../../etc/passwd"], playlist_id="iokCp")

        res = yoto_service.upload_downloaded_songs(
            ["audio/2026-12/Baby Shark - Pinkfong.m4a"],
            playlist_id="iokCp",
            auto_archive=True,
        )

    assert res["added_tracks"] == 1
    assert res["archived"] == 1
    specs = mock_append.call_args[0][0]
    assert specs[0]["title"] == "Baby Shark - Pinkfong"
    assert specs[0]["icon"].endswith("Baby Shark - Pinkfong_square.jpg")
    assert (arch_audio / "Baby Shark - Pinkfong.m4a").exists()
    assert (arch_cropped / "Baby Shark - Pinkfong_square.jpg").exists()


# ---------------------------------------------------------------------------
# downloader.process_download Yoto integration tests
# ---------------------------------------------------------------------------


def test_process_download_uploads_to_yoto_and_auto_archives(tmp_path):
    mock_ydl_instance = MagicMock()
    mock_ydl_instance.extract_info.return_value = {
        "title": "Octonauts Theme",
        "artist": "BBC",
        "ext": "m4a",
    }
    mock_ydl_instance.prepare_filename.return_value = "/fake/Octonauts Theme - BBC.m4a"
    mock_yt = MagicMock()
    mock_yt.YoutubeDL.return_value.__enter__ = MagicMock(return_value=mock_ydl_instance)
    mock_yt.YoutubeDL.return_value.__exit__ = MagicMock(return_value=False)

    with patch.object(downloader, "yt_dlp", mock_yt), \
         patch("downloader.crop_thumbnail_to_square"), \
         patch("downloader._find_downloaded_icon", return_value="/downloads/covers-cropped/2026-12/Octonauts Theme - BBC_square.jpg"), \
         patch("downloader.append_tracks_to_playlist", return_value={
             "cardId": "iokCp",
             "title": "Octonaught",
             "total_tracks": 12,
         }) as mock_append, \
         patch("downloader.archive_selected", return_value={"archived": 1, "errors": []}) as mock_arch, \
         patch("downloader.send_discord_notification") as mock_notify:
        downloader.process_download(
            "https://youtu.be/octo1",
            playlist_id="iokCp",
            playlist_name="Octonaught",
            auto_archive=True,
        )

    mock_append.assert_called_once()
    mock_arch.assert_called_once()
    mock_notify.assert_called_once()
    assert mock_notify.call_args.kwargs["success"] is True
    assert "Octonaught" in mock_notify.call_args.kwargs["detail"]
    assert "自动归档" in mock_notify.call_args.kwargs["detail"]


def test_process_download_keeps_local_files_when_yoto_upload_fails():
    mock_ydl_instance = MagicMock()
    mock_ydl_instance.extract_info.return_value = {"title": "Good Song", "ext": "m4a"}
    mock_ydl_instance.prepare_filename.return_value = "/fake/Good Song.m4a"
    mock_yt = MagicMock()
    mock_yt.YoutubeDL.return_value.__enter__ = MagicMock(return_value=mock_ydl_instance)
    mock_yt.YoutubeDL.return_value.__exit__ = MagicMock(return_value=False)

    with patch.object(downloader, "yt_dlp", mock_yt), \
         patch("downloader.crop_thumbnail_to_square"), \
         patch("downloader.append_tracks_to_playlist", side_effect=yoto_api.YotoAPIError(500, "Server down")), \
         patch("downloader.archive_selected") as mock_arch, \
         patch("downloader.send_discord_notification") as mock_notify:
        downloader.process_download(
            "https://youtu.be/good1",
            playlist_id="iokCp",
            playlist_name="Octonaught",
            auto_archive=True,
        )

    # Local files must NOT be archived when Yoto upload fails
    mock_arch.assert_not_called()
    mock_notify.assert_called_once()
    assert mock_notify.call_args.kwargs["success"] is False
    assert "文件已保留" in mock_notify.call_args.kwargs["detail"]


# ---------------------------------------------------------------------------
# FastAPI endpoint tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_yoto_status_unconfigured_graceful():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/yoto/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["configured"] is False
    assert data["shortlist"] == []


@pytest.mark.asyncio
async def test_yoto_playlists_and_shortlist_endpoints(monkeypatch):
    auth_file = Path(config.YOTO_AUTH_FILE)
    auth_file.parent.mkdir(parents=True, exist_ok=True)
    _write_auth_file(auth_file)
    monkeypatch.setattr(config, "YOTO_PLAYLIST_SHORTLIST", "iokCp:Octonaught,gZ2gH:Music 2026")

    fake_cards = [
        {"cardId": "other1", "title": "Bedtime Stories", "updatedAt": "2026-12-01T00:00:00Z"},
        {"cardId": "iokCp", "title": "Octonaught", "updatedAt": "2026-11-01T00:00:00Z"},
        {"cardId": "gZ2gH", "title": "Music 2026", "updatedAt": "2026-10-01T00:00:00Z"},
    ]

    transport = ASGITransport(app=app)
    with patch("yoto_service.get_my_cards", return_value=(fake_cards, False)):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/api/yoto/playlists")
            assert resp.status_code == 200
            data = resp.json()
            assert [p["cardId"] for p in data["playlists"]] == ["iokCp", "gZ2gH", "other1"]
            assert data["playlists"][0]["shortlisted"] is True
            assert data["playlists"][2]["shortlisted"] is False
            assert data["shortcut_choices"][0] == yoto_service.DOWNLOAD_ONLY_CHOICE

            # Update shortlist via PUT
            put_resp = await client.put(
                "/api/yoto/shortlist",
                json={"playlists": [{"cardId": "gZ2gH", "label": "Music 2026"}]},
            )
            assert put_resp.status_code == 200
            assert put_resp.json()["count"] == 1


@pytest.mark.asyncio
async def test_download_with_playlist_sentinel_falls_back_to_plain_download():
    """Sending playlist='仅下载到 NAS' works even when Yoto is unconfigured."""
    with patch("main.process_download") as mock_download:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post(
                "/download",
                json={"url": "https://youtu.be/plain123", "playlist": "仅下载到 NAS"},
            )
    assert resp.status_code == 200
    assert resp.json()["status"] == "accepted"
    mock_download.assert_called_once_with("https://youtu.be/plain123")


@pytest.mark.asyncio
async def test_download_with_playlist_unconfigured_returns_400():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/download",
            json={"url": "https://youtu.be/unconf123", "playlist": "Octonaught"},
        )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_download_with_playlist_configured_enqueues_and_dedups_per_playlist(monkeypatch):
    auth_file = Path(config.YOTO_AUTH_FILE)
    auth_file.parent.mkdir(parents=True, exist_ok=True)
    _write_auth_file(auth_file)
    monkeypatch.setattr(
        config,
        "YOTO_PLAYLIST_SHORTLIST",
        "iokCp:Octonaught,4biVM:Adelia 2026",
    )

    with patch("main.process_download") as mock_download:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r1 = await client.post(
                "/download",
                json={"url": "https://youtu.be/song1", "playlist": "Octonaught", "auto_archive": True},
            )
            # Duplicate to same playlist -> duplicate
            r2 = await client.post(
                "/download",
                json={"url": "https://youtu.be/song1", "playlist_id": "iokCp"},
            )
            # Same song to a DIFFERENT playlist -> accepted!
            r3 = await client.post(
                "/download",
                json={"url": "https://youtu.be/song1", "playlist": "Adelia 2026"},
            )

    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["status"] == "accepted"
    assert d1["playlist_id"] == "iokCp"
    assert d1["playlist_name"] == "Octonaught"
    assert d1["auto_archive"] is True

    assert r2.status_code == 200
    assert r2.json()["status"] == "duplicate"

    assert r3.status_code == 200
    assert r3.json()["status"] == "accepted"
    assert r3.json()["playlist_id"] == "4biVM"
    assert mock_download.call_count == 2


@pytest.mark.asyncio
async def test_upload_to_yoto_endpoint_and_alias():
    mock_result = {
        "status": "appended",
        "cardId": "iokCp",
        "title": "Octonaught",
        "previous_tracks": 3,
        "added_tracks": 1,
        "total_tracks": 4,
        "total_duration_sec": 420,
        "total_size_mb": 4.2,
        "uploaded_paths": ["audio/2026-12/Song.m4a"],
        "skipped_errors": [],
        "archived": 0,
        "archive_errors": [],
    }
    transport = ASGITransport(app=app)
    with patch("main.upload_downloaded_songs", return_value=mock_result):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            r1 = await client.post(
                "/api/songs/upload-to-yoto",
                json={"paths": ["audio/2026-12/Song.m4a"], "playlist_id": "iokCp"},
            )
            r2 = await client.post(
                "/api/yoto/append",
                json={"paths": ["audio/2026-12/Song.m4a"], "playlist": "Octonaught"},
            )
            r_empty = await client.post(
                "/api/songs/upload-to-yoto",
                json={"paths": [], "playlist_id": "iokCp"},
            )
            r_no_pl = await client.post(
                "/api/songs/upload-to-yoto",
                json={"paths": ["audio/2026-12/Song.m4a"]},
            )

    assert r1.status_code == 200 and r1.json()["total_tracks"] == 4
    assert r2.status_code == 200 and r2.json()["cardId"] == "iokCp"
    assert r_empty.status_code == 400
    assert r_no_pl.status_code == 400
