"""Background download task using yt-dlp."""

import json
import logging
import os
from datetime import datetime

import yt_dlp

from config import AUDIO_BASE_DIR, COVER_BASE_DIR, COVER_CROPPED_BASE_DIR, FAILED_LOG_PATH
from file_manager import archive_selected
from image import crop_thumbnail_to_square
from notifier import send_discord_notification
from validator import remove_download
from yoto_service import append_tracks_to_playlist

logger = logging.getLogger(__name__)


def _record_failure(url: str, error: str) -> None:
    """Append a JSON line to failed.log for later retry."""
    entry = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "url": url,
        "error": error,
    }
    try:
        with open(FAILED_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        logger.warning("Could not write to failed.log: %s", e)


# Filename template understood by yt-dlp (YouTube Music populates these fields)
_NAME_TEMPLATE = "%(title)s - %(artist)s [%(album)s]"


def _build_download_target(query: str) -> str:
    """Return a yt-dlp download target from a URL or plain-text search query."""
    if query.startswith("http"):
        return query
    return f"ytsearch1:{query}"


def _build_ydl_opts(audio_dir: str, cover_dir: str) -> dict:
    """Return yt-dlp options that download to *audio_dir* and *cover_dir*."""
    return {
        "format": "bestaudio/best",
        "noplaylist": True,
        "outtmpl": {
            "default": os.path.join(audio_dir, f"{_NAME_TEMPLATE}.%(ext)s"),
            "thumbnail": os.path.join(cover_dir, f"{_NAME_TEMPLATE}.%(ext)s"),
        },
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "m4a",
            }
        ],
        "writethumbnail": True,
        "updatetime": False,
    }


def _build_display_name(info: dict) -> str:
    """Build a human-readable display name from yt-dlp info metadata.

    Format: "Title - Artist [Album]", with missing parts omitted gracefully.
    """
    title = info.get("title", "")
    artist = info.get("artist", "")
    album = info.get("album", "")

    if not artist and not album:
        return title
    if not artist:
        return f"{title} [{album}]"
    if not album:
        return f"{title} - {artist}"
    return f"{title} - {artist} [{album}]"


def _find_downloaded_icon(base_filename: str, cover_dir: str, cropped_dir: str) -> str | None:
    """Return the square cropped cover path if present, else fallback original cover."""
    square = os.path.join(cropped_dir, f"{base_filename}_square.jpg")
    if os.path.isfile(square):
        return square
    for ext in (".jpg", ".jpeg", ".png", ".webp"):
        candidate = os.path.join(cover_dir, f"{base_filename}{ext}")
        if os.path.isfile(candidate):
            return candidate
    return None


def process_download(
    query: str,
    *,
    playlist_id: str | None = None,
    playlist_name: str | None = None,
    auto_archive: bool = False,
    dedup_key: str | None = None,
) -> None:
    """Download audio and cover art for *query* (URL or search text).

    Files are stored under a YYYY-MM subdirectory of today's date.
    If *playlist_id* or *playlist_name* is provided, uploads the downloaded audio
    and square cover icon to that Yoto MYO playlist, optionally archiving the
    local files afterwards. Sends a Discord notification on completion.
    """
    month_folder = datetime.now().strftime("%Y-%m")
    audio_dir = os.path.join(AUDIO_BASE_DIR, month_folder)
    cover_dir = os.path.join(COVER_BASE_DIR, month_folder)
    cropped_dir = os.path.join(COVER_CROPPED_BASE_DIR, month_folder)

    target = _build_download_target(query)
    ydl_opts = _build_ydl_opts(audio_dir, cover_dir)

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target, download=False)
            if "entries" in info:
                info = info["entries"][0]

            base_filename = os.path.splitext(
                os.path.basename(ydl.prepare_filename(info))
            )[0]

            ydl.download([target])

        crop_thumbnail_to_square(base_filename, cover_dir, cropped_dir)
        display_name = _build_display_name(info)

    except Exception as exc:
        logger.error("Download failed for %s: %s", query, exc)
        _record_failure(query, str(exc))
        remove_download(dedup_key or query)
        send_discord_notification(query, success=False, detail=str(exc))
        return

    if not playlist_id and not playlist_name:
        logger.info("Downloaded and archived to %s: %s", month_folder, display_name)
        send_discord_notification(
            display_name, success=True, detail=f"已归档至 {month_folder}"
        )
        return

    # Optional Yoto playlist upload (never deletes local files if upload fails)
    audio_path = os.path.join(audio_dir, f"{base_filename}.m4a")
    icon_path = _find_downloaded_icon(base_filename, cover_dir, cropped_dir)
    target_label = playlist_name or playlist_id or ""

    try:
        yoto_res = append_tracks_to_playlist(
            [
                {
                    "audio": audio_path,
                    "icon": icon_path,
                    "title": display_name,
                    "track_title": f"{base_filename}.m4a",
                }
            ],
            playlist_id=playlist_id,
            playlist=playlist_name,
        )
        resolved_title = yoto_res.get("title") or target_label
        total_tracks = yoto_res.get("total_tracks")
        logger.info(
            "Downloaded (%s) and uploaded to Yoto playlist %r (%s): %s (tracks=%s)",
            month_folder,
            resolved_title,
            yoto_res.get("cardId"),
            display_name,
            total_tracks,
        )

        archived = False
        archive_err = ""
        if auto_archive:
            audio_rel = f"audio/{month_folder}/{base_filename}.m4a"
            arch_res = archive_selected([audio_rel])
            archived = arch_res.get("archived", 0) > 0
            if arch_res.get("errors"):
                archive_err = "; ".join(arch_res["errors"])
                logger.warning("Auto-archive partial error for %s: %s", display_name, archive_err)

        detail_lines = [
            f"已下载至 {month_folder}",
            f"🎵 已添加到 Yoto 歌单「{resolved_title}」(共 {total_tracks} 首)",
        ]
        if archived:
            detail_lines.append("📦 已自动归档到本地 archive")
        elif archive_err:
            detail_lines.append(f"⚠️ 自动归档失败: {archive_err}")

        send_discord_notification(
            display_name, success=True, detail="\n".join(detail_lines)
        )

    except Exception as yoto_exc:
        logger.error(
            "Downloaded %s to %s, but Yoto upload to %r failed: %s",
            display_name,
            month_folder,
            target_label,
            yoto_exc,
        )
        _record_failure(query, f"Yoto upload failed ({target_label}): {yoto_exc}")
        send_discord_notification(
            display_name,
            success=False,
            detail=(
                f"本地下载成功 ({month_folder})，文件已保留\n"
                f"⚠️ 上传到 Yoto 歌单「{target_label}」失败: {yoto_exc}"
            ),
        )
