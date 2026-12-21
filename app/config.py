"""Application configuration: directory paths and environment settings."""

import os

# Base download directory, mapped to Docker volume
BASE_DOWNLOAD_DIR = "/downloads"

# Top-level category directories
AUDIO_BASE_DIR = os.path.join(BASE_DOWNLOAD_DIR, "audio")
COVER_BASE_DIR = os.path.join(BASE_DOWNLOAD_DIR, "covers")
COVER_CROPPED_BASE_DIR = os.path.join(BASE_DOWNLOAD_DIR, "covers-cropped")

# Archive directories (songs that have been added to Yoto cards)
ARCHIVE_AUDIO_DIR = os.path.join(BASE_DOWNLOAD_DIR, "archive", "audio")
ARCHIVE_COVER_DIR = os.path.join(BASE_DOWNLOAD_DIR, "archive", "covers")
ARCHIVE_COVER_CROPPED_DIR = os.path.join(BASE_DOWNLOAD_DIR, "archive", "covers-cropped")

# Discord Webhook (optional; notifications are skipped when not set)
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL")

# Log directory, mapped to Docker volume (override via LOG_DIR env var for tests)
LOG_DIR = os.environ.get("LOG_DIR", "/logs")
APP_LOG_PATH = os.path.join(LOG_DIR, "app.log")
FAILED_LOG_PATH = os.path.join(LOG_DIR, "failed.log")

# Yoto Developer API integration (all optional; service degrades gracefully when unconfigured)
YOTO_CONFIG_DIR = os.environ.get("YOTO_CONFIG_DIR", "/config")
YOTO_AUTH_FILE = os.environ.get("YOTO_AUTH_FILE", os.path.join(YOTO_CONFIG_DIR, "auth.json"))
YOTO_SHORTLIST_FILE = os.environ.get(
    "YOTO_SHORTLIST_FILE", os.path.join(YOTO_CONFIG_DIR, "shortlist.json")
)
# Comma-separated `cardId:Label` (or `cardId`) pairs, OR JSON array of {"cardId", "label"}
YOTO_PLAYLIST_SHORTLIST = os.environ.get("YOTO_PLAYLIST_SHORTLIST", "")
YOTO_PLAYLIST_CACHE_TTL = int(os.environ.get("YOTO_PLAYLIST_CACHE_TTL", "300"))
YOTO_AUTO_ARCHIVE_DEFAULT = os.environ.get("YOTO_AUTO_ARCHIVE", "false").strip().lower() in (
    "1",
    "true",
    "yes",
)


def ensure_dirs() -> None:
    """Create all required download directories if they do not exist."""
    for path in (
        AUDIO_BASE_DIR,
        COVER_BASE_DIR,
        COVER_CROPPED_BASE_DIR,
        ARCHIVE_AUDIO_DIR,
        ARCHIVE_COVER_DIR,
        ARCHIVE_COVER_CROPPED_DIR,
        LOG_DIR,
    ):
        os.makedirs(path, exist_ok=True)
