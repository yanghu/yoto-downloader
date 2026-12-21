import asyncio
import logging
import os

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import config
from config import BASE_DOWNLOAD_DIR, ensure_dirs
from downloader import process_download
from file_manager import archive_all, archive_selected, delete_files, list_all_songs
from logging_setup import setup_logging
from validator import extract_url_id, is_duplicate, record_download, validate_url
from yoto_service import (
    YotoAPIError,
    YotoNotConfiguredError,
    YotoPlaylistNotFoundError,
    YotoTrackLimitError,
    get_status as get_yoto_status,
    list_playlists as list_yoto_playlists,
    normalize_playlist_request,
    resolve_target_playlist,
    save_shortlist,
    upload_downloaded_songs,
)

ensure_dirs()
setup_logging()

logger = logging.getLogger(__name__)

app = FastAPI(title="Yoto Downloader API")

# Serve downloaded files (covers) so the frontend can display thumbnails
if os.path.isdir(BASE_DOWNLOAD_DIR):
    app.mount("/downloads", StaticFiles(directory=BASE_DOWNLOAD_DIR), name="downloads")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


class DownloadRequest(BaseModel):
    url: str
    playlist_id: str | None = None
    playlist: str | None = None
    auto_archive: bool | None = None


class DeleteRequest(BaseModel):
    paths: list[str]


class ArchiveSelectedRequest(BaseModel):
    paths: list[str]


class ShortlistItem(BaseModel):
    cardId: str
    label: str = ""


class ShortlistUpdateRequest(BaseModel):
    playlists: list[ShortlistItem]


class UploadToYotoRequest(BaseModel):
    paths: list[str]
    playlist_id: str | None = None
    playlist: str | None = None
    auto_archive: bool = False


@app.get("/")
async def serve_frontend():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/songs")
async def get_songs():
    return list_all_songs()


@app.delete("/api/songs")
async def delete_songs(request: DeleteRequest):
    if not request.paths:
        raise HTTPException(status_code=400, detail="No paths provided")
    results = delete_files(request.paths)
    return {"results": results}


@app.post("/api/songs/archive")
async def archive_songs():
    result = archive_all()
    return result


@app.post("/api/songs/archive-selected")
async def archive_songs_selected(request: ArchiveSelectedRequest):
    if not request.paths:
        raise HTTPException(status_code=400, detail="No paths provided")
    result = archive_selected(request.paths)
    return result


# ─────────────────────────── Yoto Developer API ───────────────────────────


@app.get("/api/yoto/status")
async def yoto_status():
    return get_yoto_status()


@app.get("/api/yoto/playlists")
async def yoto_playlists(
    shortlist_only: bool = Query(default=False),
    refresh: bool = Query(default=False),
):
    try:
        return await asyncio.to_thread(
            list_yoto_playlists,
            shortlist_only=shortlist_only,
            refresh=refresh,
        )
    except YotoAPIError as exc:
        raise HTTPException(status_code=502, detail=f"Yoto API 请求失败: {exc}")


@app.put("/api/yoto/shortlist")
async def update_yoto_shortlist(request: ShortlistUpdateRequest):
    try:
        entries = [item.model_dump() for item in request.playlists]
        saved = save_shortlist(entries)
        return {"playlists": saved, "count": len(saved)}
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"保存常用歌单失败: {exc}")


async def _handle_upload_to_yoto(request: UploadToYotoRequest):
    if not request.paths:
        raise HTTPException(status_code=400, detail="No paths provided")

    clean_id, clean_name = normalize_playlist_request(request.playlist_id, request.playlist)
    if not clean_id and not clean_name:
        raise HTTPException(status_code=400, detail="请选择目标 Yoto 歌单 (playlist_id 或 playlist)")

    try:
        result = await asyncio.to_thread(
            upload_downloaded_songs,
            request.paths,
            playlist_id=clean_id,
            playlist=clean_name,
            auto_archive=request.auto_archive,
        )
        logger.info(
            "Uploaded %d existing song(s) to Yoto playlist %r (%s), archived=%d",
            result.get("added_tracks", 0),
            result.get("title"),
            result.get("cardId"),
            result.get("archived", 0),
        )
        return result
    except YotoNotConfiguredError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except YotoPlaylistNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except (YotoTrackLimitError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except YotoAPIError as exc:
        raise HTTPException(status_code=502, detail=f"Yoto API 上传失败: {exc}")


@app.post("/api/songs/upload-to-yoto")
async def upload_songs_to_yoto(request: UploadToYotoRequest):
    return await _handle_upload_to_yoto(request)


@app.post("/api/yoto/append")
async def yoto_append_songs(request: UploadToYotoRequest):
    return await _handle_upload_to_yoto(request)


# ─────────────────────────── Download Endpoint ───────────────────────────


@app.post("/download")
async def trigger_download(request: DownloadRequest, background_tasks: BackgroundTasks):
    try:
        validate_url(request.url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    url_id = extract_url_id(request.url)
    clean_id, clean_name = normalize_playlist_request(request.playlist_id, request.playlist)

    # Backward-compatible plain download flow (no target playlist requested)
    if not clean_id and not clean_name:
        if is_duplicate(request.url):
            return {
                "status": "duplicate",
                "id": url_id,
                "message": f"今日已下载过 [{url_id}]，跳过重复请求",
            }

        try:
            record_download(request.url)
            background_tasks.add_task(process_download, request.url)

            return {
                "status": "accepted",
                "id": url_id,
                "message": f"已收到下载请求 [{url_id}]，NAS 已开始处理...",
            }
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"提交任务失败: {str(e)}")

    # Download + automatically append to target Yoto MYO playlist
    try:
        resolved_id, resolved_title = await asyncio.to_thread(
            resolve_target_playlist,
            playlist_id=clean_id,
            playlist=clean_name,
        )
    except YotoNotConfiguredError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except YotoPlaylistNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except YotoAPIError as exc:
        raise HTTPException(status_code=502, detail=f"查询 Yoto 歌单失败: {exc}")

    dedup_key = f"{request.url}#{resolved_id}"
    if is_duplicate(dedup_key):
        return {
            "status": "duplicate",
            "id": url_id,
            "playlist_id": resolved_id,
            "playlist_name": resolved_title,
            "message": f"今日已提交过 [{url_id}] -> 「{resolved_title}」，跳过重复请求",
        }

    effective_auto_archive = (
        config.YOTO_AUTO_ARCHIVE_DEFAULT
        if request.auto_archive is None
        else request.auto_archive
    )

    try:
        record_download(dedup_key)
        background_tasks.add_task(
            process_download,
            request.url,
            playlist_id=resolved_id,
            playlist_name=resolved_title,
            auto_archive=effective_auto_archive,
            dedup_key=dedup_key,
        )

        return {
            "status": "accepted",
            "id": url_id,
            "playlist_id": resolved_id,
            "playlist_name": resolved_title,
            "auto_archive": effective_auto_archive,
            "message": f"已收到下载请求 [{url_id}]，完成后将自动添加到「{resolved_title}」",
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"提交任务失败: {str(e)}")
