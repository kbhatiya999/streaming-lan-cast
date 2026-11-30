"""Application Lifecycle & Bootstrap Coordinator for streaming-lan-cast.

Separates lifecycle, directory initialization, config generation, and security
hardening from runtime business logic (streaming, casting, transcoding, HTTP server).
"""

import configparser
import logging
import os
import re
import secrets
import sys
import tempfile
import time
from typing import Optional, Tuple

from ..config.paths import slc_home

from ..config.models import AppSettings
from .logging import LogManager
from .platform import PLATFORM

DEFAULT_CONFIG_TEMPLATE = """# ==============================================================================
# streaming-lan-cast Configuration File
# Location: ~/.streaming-lan-cast/config.ini
#
# Precedence Order:
#   1. CLI Arguments (e.g. --quality 720p, --port 8088, --profile quest2)
#   2. Environment Variables (e.g. SLC_LOG_LEVEL=DEBUG, SLC_CONTROL_PORT=9988)
#   3. This configuration file (~/.streaming-lan-cast/config.ini)
#   4. Built-in defaults
# ==============================================================================

[logging]
# Global logging level: DEBUG, INFO, WARNING, ERROR
level = INFO

# Output logs to console/stdout in addition to log files (true / false)
console = true

# Maximum size per log file in bytes before rotation (default: 10485760 = 10 MB)
max_bytes = 10485760

# Number of rotated backup log files to preserve
backup_count = 1

# Subsystem-specific log levels (comma-separated list of subsystem:LEVEL)
# Available subsystems: control, cast, dlna, proxy, manifest, pipeline, player
# Example:
# subsystems = control:INFO,proxy:DEBUG,dlna:INFO

[network]
# Control server listening port for browser extension communication (default: 9988)
control_port = 9988

# Local HTTP media reverse-proxy listening port (default: 8088)
proxy_port = 8088

# UPnP DMR discovery and notification port (default: 9197)
dmr_port = 9197

# Local binding interface (default: 127.0.0.1 for security)
bind_host = 127.0.0.1

# Renderers never fetch the internet themselves (the TV/headset isn't on your VPN) (default: true)
vpn_only = true

# Refuse to cast while the VPN is down (default: false: casts use whatever route the computer has)
require_vpn = false

[playback]
# Default media stream quality (best, 1080p60, 720p, 480p, worst)
default_quality = best

# Target number of HLS segments behind the live edge (default: 2)
live_edge = 2

# Number of concurrent download worker threads for segments
threads = 3

# Internal ringbuffer size for stream ingestion
ringbuffer = 8M

# Aggressive low-latency mode (forces live_edge = 1) (true / false)
low_latency = false

# Seconds to wait for slow on-demand VOD feeds before timeout (default: 60)
vod_pull_wait = 60

# How far ahead of the playback position media may be fetched from the site, in seconds
# (default: 180). Inside it, fetching runs at full speed; past it, at the video's own rate.
max_ahead_s = 180

# Disable TLS certificate verification for upstream media fetches (not recommended)
insecure = false

[device]
# Default target TV or renderer IP address (optional)
# default_tv = 192.168.1.50

# Device profile override (e.g. quest2, airscreen, bravia, webos, tizen, vlc)
# profile = quest2

# Force HLS delivery pipeline even for DLNA renderers that support MP4 (true / false)
force_hls = false

# Maximum vertical resolution for H.264 video streams
h264_max_height = 1088

# Google Cast custom receiver application ID
cast_app_id = C4B6F8FF

[site_allow]
# site = tags allowed beyond "player" (comma separated): reads-ahead, measures, downloads
# eporner.com = measures
# youtube.com = reads-ahead, downloads
"""


def ensure_app_dirs(token_dir: Optional[str] = None, log_dir: Optional[str] = None) -> Tuple[str, str]:
    """Ensure ~/.streaming-lan-cast/ and ~/.streaming-lan-cast/logs/ exist with secure permissions."""
    t_dir = os.path.abspath(token_dir or slc_home())
    l_dir = os.path.abspath(log_dir or os.path.join(t_dir, "logs"))

    try:
        os.makedirs(t_dir, mode=0o700, exist_ok=True)
        if PLATFORM.name in ("darwin", "linux"):
            os.chmod(t_dir, 0o700)
    except OSError:
        pass

    try:
        os.makedirs(l_dir, mode=0o700, exist_ok=True)
        if PLATFORM.name in ("darwin", "linux"):
            os.chmod(l_dir, 0o700)
    except OSError:
        pass

    return t_dir, l_dir


def generate_default_config_file(path: str, overwrite: bool = False) -> bool:
    """Generate default commented config.ini if absent, using atomic write and 0600 permissions.

    Returns True if a new file was written, False if existing was preserved.
    """
    resolved_path = os.path.abspath(path)
    if os.path.exists(resolved_path) and not overwrite:
        return False

    parent_dir = os.path.dirname(resolved_path)
    if parent_dir:
        os.makedirs(parent_dir, mode=0o700, exist_ok=True)

    # Atomic write pattern: write to tmp file in same directory, then rename
    tmp_path = f"{resolved_path}.tmp.{os.getpid()}"
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(tmp_path, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(DEFAULT_CONFIG_TEMPLATE)

        # Harden file permissions
        PLATFORM.secure_file_permissions(tmp_path, dirpath=parent_dir)

        # Atomic rename replacing destination
        os.replace(tmp_path, resolved_path)
        return True
    except Exception as e:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        logging.getLogger("slc.lifecycle").warning(f"Could not generate default config at {path}: {e}")
        return False


def ensure_auth_token(token_file: Optional[str] = None, token_dir: Optional[str] = None) -> Tuple[str, bool, str]:
    """Load or generate the shared authentication secret token and enforce permissions."""
    t_dir = token_dir or slc_home()
    t_file = token_file or os.path.join(t_dir, "token")

    os.makedirs(t_dir, mode=0o700, exist_ok=True)

    token = ""
    if os.path.exists(t_file):
        try:
            with open(t_file, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if len(content) >= 16:
                    token = content
        except Exception:
            token = ""

    if not token:
        token = secrets.token_hex(16)
        try:
            fd = os.open(t_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(token + "\n")
        except Exception as e:
            logging.getLogger("slc.lifecycle").error(f"token: could not write {t_file}: {e}")

    # Verify and harden file permissions
    is_secure, detail = PLATFORM.secure_file_permissions(t_file, dirpath=t_dir)
    return token, is_secure, detail


def rotate_logs_on_version_update(logfile: str, current_version: str) -> bool:
    """Archive old logs when version updates."""
    try:
        size = os.path.getsize(logfile)
    except OSError:
        return False
    if size == 0:
        return False

    try:
        with open(logfile, "rb") as f:
            f.seek(max(0, size - 4096))
            tail = f.read().decode("utf-8", "replace").splitlines()
        last = next((ln for ln in reversed(tail) if ln.strip()), "")
        m = re.search(r"\[([0-9]+\.[0-9]+\.[0-9]+)\]", last)
        if m and m.group(1) != current_version:
            os.replace(logfile, logfile + ".old")
            return True
    except Exception:
        pass
    return False


class AppLifecycle:
    """Unified application lifecycle coordinator."""

    _bootstrapped = False

    @classmethod
    def bootstrap(
        cls,
        process_type: str = "cli",
        config_file: Optional[str] = None,
        require_token: bool = False,
    ) -> AppSettings:
        """Execute pre-flight bootstrap sequence across filesystem, config, logging, and security.

        Order of execution:
        1. Ensure ~/.streaming-lan-cast/ and logs/ exist (mode 0700).
        2. Generate default config.ini if absent (mode 0600).
        3. Install safe URL opener.
        4. Load typed AppSettings hierarchy.
        5. Initialize LogManager with resolved settings.
        6. Validate/generate auth token (if daemon or require_token).
        """
        from ..config import (
            CONFIG_FILE,
            HELPER_VERSION,
            LOGFILE,
            TOKEN_FILE,
            get_settings,
        )
        from ..utils.network import _install_safe_url_opener

        # 0. File descriptor limit pre-flight
        if PLATFORM.name in ("darwin", "linux"):
            try:
                import resource
                soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
                target = min(hard, 10240) if hard > 0 else 10240
                if soft < target:
                    resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
            except Exception:
                pass

        # 1. Filesystem pre-flight
        t_dir, l_dir = ensure_app_dirs()

        # 2. Config generation pre-flight
        cfg_target = config_file or CONFIG_FILE
        generate_default_config_file(cfg_target)

        # 3. Safe URL opener
        _install_safe_url_opener()

        # 4. Settings loading
        settings = get_settings(ini_path=config_file)

        # 5. Logging initialization
        LogManager.setup(
            process_type=process_type,
            level=settings.logging.level,
            log_dir=settings.logging.log_dir or l_dir,
            console=settings.logging.console,
            config_file=config_file,
        )

        # 6. Security & Token verification (for daemon or when required)
        if process_type == "daemon" or require_token:
            rotate_logs_on_version_update(LOGFILE, HELPER_VERSION)
            token, is_ok, detail = ensure_auth_token(token_file=TOKEN_FILE, token_dir=t_dir)
            if not is_ok:
                logging.getLogger("slc.lifecycle").fatal(
                    f"ABORT: token file is not owner-only ({detail}); "
                    f"fix its permissions (chmod 600 {TOKEN_FILE}) and restart."
                )
                raise SystemExit(1)

        cls._bootstrapped = True
        return settings
