"""Configuration constants, file paths, and runtime flags for streaming-lan-cast."""

import os
import sys
import tempfile

HELPER_VERSION = "0.5.17"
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
PROXY_NOLIVE_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-nolive")
PROXY_SEEK_FILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-seekable")

# Token directory and secret auth token file
TOKEN_DIR = os.path.join(os.path.expanduser("~"), ".streaming-lan-cast")
YTDLP_STAMP = os.path.join(TOKEN_DIR, "ytdlp-refreshed")
TOKEN_FILE = os.path.join(TOKEN_DIR, "token")

# Log files and rotation
LOGFILE = os.path.join(tempfile.gettempdir(), "streaming-lan-cast.log")
LOG_MAX = 50 * 1024 * 1024

# DLNA headers & flags
DLNA_LIVE_CF = "DLNA.ORG_OP=00;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=8D500000000000000000000000000000"
DLNA_VOD_CF = "DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"
MIME = "video/mpeg"
DLNA_MAX_RETRIES = 6

VOD_SPOOL_DIR = os.path.join(tempfile.gettempdir(), "streaming-lan-cast-vod")
VOD_PULL_WAIT = 60

# Platform flags
IS_WIN = os.name == "nt"
NO_WINDOW = 0x08000000 if IS_WIN else 0
FROZEN = getattr(sys, "frozen", False)

# Google Cast Receiver App ID (branded receiver by default)
_CAST_RECEIVER_APP = os.environ.get("SLC_CAST_APP_ID", "C4B6F8FF")

_CAST_SNAP_FIELDS = ("url", "device", "name", "title", "quality")
try:
    _H264_MAXH = int(os.environ.get("SLC_H264_MAXH", "1088") or 1088)
except (ValueError, TypeError):
    _H264_MAXH = 1088

# Shared state tracking dicts
_UPDATE = {"latest": "", "min_ext": ""}
_REPLAY = {
    "anchor": None, "t0": 0.0, "gd": 0, "window": 43200.0,
    "live": 0, "at": 0.0, "text": "",
    "rec": "", "rec_text": "", "rec_at": 0.0, "rec_dur": 0.0,
    "stitch": False, "base": None, "tail": None, "tail_seq": -1
}
_SEG_SERVED = {"at": 0.0}
_PAGE_NOTE = {"last": ""}
_PUSH = {"since": 0.0, "sent": 0, "media": 0.0, "queued": 0}
_WIN = {"ended_at": 0.0}
_AWAKE = {"held": []}
_DEVICE_CACHE = {"devices": [], "at": 0.0}
