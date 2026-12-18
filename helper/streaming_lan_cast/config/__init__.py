"""Configuration constants, file paths, and runtime flags for streaming-lan-cast."""

import os
import sys
import tempfile

from .loader import (
    coerce_bool,
    coerce_int,
    get_settings,
    load_settings,
    reload_settings,
)
from .models import (
    AppSettings,
    DeviceSettings,
    LoggingSettings,
    NetworkSettings,
    PlaybackSettings,
)
from .paths import slc_home

HELPER_VERSION = "0.6.0"
VERSION_URL = "https://fabriziosantidev.github.io/streaming-lan-cast/version.json"

DEFAULT_URL = ""
DEFAULT_TV = ""
DMR_PORT = 9197
AVT = "urn:schemas-upnp-org:service:AVTransport:1"

# Temporary communication and state files
PIDFILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-proxy.pid")
STATEFILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-state.json")
PROXY_LOG = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-cast.log")
PROXY_ERR_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-proxy-error.json")
PROXY_CTL_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-proxy-ctl.json")
PROXY_LINK_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-link.json")      # proxy->control: the TV takes less than this quality needs
# worker -> control: what the running cast serves (core/session_record.py)
SESSION_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-session.json")
# control -> worker: the Source the control server probed and chose from (owner-only; no headers)
SOURCE_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-source.json")
# control -> worker: multi-video queue playlist items
PLAYLIST_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-playlist.json")

# Token directory and secret auth token file
TOKEN_DIR = slc_home()
CONFIG_FILE = os.path.join(TOKEN_DIR, "config.ini")
YTDLP_STAMP = os.path.join(TOKEN_DIR, "ytdlp-refreshed")
TOKEN_FILE = os.path.join(TOKEN_DIR, "token")
TUNING_FILE = os.path.join(TOKEN_DIR, "tuning.json")
ATTEMPTS_FILE = os.path.join(TOKEN_DIR, "attempts.json")
LAST_CAST_FILE = os.path.join(TOKEN_DIR, "last_cast.json")
FAILED_CAST_FILE = os.path.join(TOKEN_DIR, "failed_cast.json")
QUEUE_CACHE_FILE = os.path.join(TOKEN_DIR, "queue.json")
SAVED_PLAYLISTS_FILE = os.path.join(TOKEN_DIR, "playlists.json")
MEDIA_SERVER_PORT = 43905

# Log directories and files (split by process to prevent multi-process lock contention)
LOG_DIR = os.path.join(TOKEN_DIR, "logs")
DAEMON_LOG = os.path.join(LOG_DIR, "daemon.log")
CAST_LOG = os.path.join(LOG_DIR, "cast.log")
LOGFILE = DAEMON_LOG      # backward-compatibility alias for daemon
PROXY_LOG = CAST_LOG      # backward-compatibility alias for active cast session
LOG_MAX = 10 * 1024 * 1024  # 10 MB per file, max 20 MB with .old

# DLNA headers & flags
DLNA_LIVE_CF = "DLNA.ORG_OP=00;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=8D500000000000000000000000000000"
DLNA_VOD_CF = "DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
MIME = "video/mpeg"
DLNA_MAX_RETRIES = 6

VOD_PULL_WAIT = 60

# Platform flags
IS_WIN = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WIN else 0
FROZEN = getattr(sys, "frozen", False)

# Google Cast Receiver App ID (branded receiver by default)
# From config.ini [device] cast_app_id; SLC_CAST_APP_ID overrides it (the loader applies both).
_CAST_RECEIVER_APP = get_settings().device.cast_app_id or "C4B6F8FF"

_CAST_SNAP_FIELDS = ("url", "device", "name", "title", "quality", "strategy")
# Shared state tracking dicts
_UPDATE = {"latest": "", "min_ext": ""}
_REPLAY = {
    "anchor": None, "t0": 0.0, "gd": 0, "window": 43200.0,
    "live": 0, "at": 0.0, "text": "",
    "rec": "", "rec_text": "", "rec_at": 0.0, "rec_dur": 0.0,
    "stitch": False, "base": None, "tail": None, "tail_seq": -1
}
_SEG_SERVED = {"at": 0.0}
_PROXY_STATS = {"bytes_served": 0, "upstream_errors": 0}
_PAGE_NOTE = {"last": ""}
_PUSH = {"since": 0.0, "sent": 0, "media": 0.0, "queued": 0}
_WIN = {"ended_at": 0.0}
_AWAKE = {"held": []}
_DEVICE_CACHE = {"devices": [], "at": 0.0}
