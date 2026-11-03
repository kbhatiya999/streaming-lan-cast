"""Smart logging architecture: signal-over-noise engine for streaming-lan-cast."""

import collections
import configparser
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from ..config import (
    CAST_LOG,
    CONFIG_FILE,
    DAEMON_LOG,
    HELPER_VERSION,
    LOG_DIR,
    LOG_MAX,
)
from .platform import PLATFORM


class ChromecastNoiseFilter(logging.Filter):
    """Filters out repetitive PING/PONG heartbeats while preserving connection and state events."""

    NOISE_PATTERNS = (
        "heartbeat",
        '"type": "PING"',
        '"type": "PONG"',
        '"type":"PING"',
        '"type":"PONG"',
        "urn:x-cast:com.google.cast.tp.heartbeat",
        "tp.heartbeat",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            for pat in self.NOISE_PATTERNS:
                if pat in msg:
                    return False
        except Exception:
            pass
        return True


class RateLimitFilter(logging.Filter):
    """Suppresses identical consecutive messages within a sliding time window (default 5.0s)."""

    def __init__(self, window_seconds: float = 5.0):
        super().__init__()
        self.window = window_seconds
        self._lock = threading.Lock()
        self._last_seen: Dict[str, float] = {}

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            key = f"{record.levelno}:{record.name}:{msg[:100]}"
            now = time.monotonic()
            with self._lock:
                last = self._last_seen.get(key, 0.0)
                if now - last < self.window:
                    return False
                self._last_seen[key] = now
                if len(self._last_seen) > 500:
                    self._last_seen = {
                        k: t for k, t in self._last_seen.items() if now - t < self.window * 2
                    }
        except Exception:
            pass
        return True


class RingBufferHandler(logging.Handler):
    """Thread-safe in-memory circular buffer of formatted log lines."""

    def __init__(self, capacity: int = 200):
        super().__init__()
        self.capacity = capacity
        self._buffer: collections.deque = collections.deque(maxlen=capacity)
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            with self._lock:
                self._buffer.append(msg)
        except Exception:
            self.handleError(record)

    def get_tail(self, count: int = 100) -> List[str]:
        with self._lock:
            n = min(count, len(self._buffer))
            if n <= 0:
                return []
            return list(self._buffer)[-n:]

    def clear(self) -> None:
        with self._lock:
            self._buffer.clear()


class BinaryStderrClassifier:
    """Classifies raw stderr lines from external CLI binaries (ffmpeg, yt-dlp, streamlink)."""

    FFMPEG_ERROR_PATTERNS = (
        "[error]",
        "Invalid data found",
        "Error opening input",
        "Connection refused",
        "Server returned 40",
        "Server returned 50",
    )

    FFMPEG_WARN_PATTERNS = (
        "DTS discontinuity",
        "Non-monotonous DTS",
        "frame drop",
        "past duration too large",
    )

    FFMPEG_PROGRESS_REGEX = re.compile(r"frame=\s*\d+.*fps=")

    @classmethod
    def classify_ffmpeg(cls, line: str) -> Tuple[int, str]:
        clean = line.strip()
        if not clean:
            return (0, "")
        if cls.FFMPEG_PROGRESS_REGEX.search(clean):
            return (logging.DEBUG, clean)
        for pat in cls.FFMPEG_ERROR_PATTERNS:
            if pat in clean:
                return (logging.ERROR, clean)
        for pat in cls.FFMPEG_WARN_PATTERNS:
            return (logging.WARNING, clean)
        return (logging.DEBUG, clean)

    @classmethod
    def classify_ytdlp(cls, line: str) -> Tuple[int, str]:
        clean = line.strip()
        if not clean:
            return (0, "")
        if "No supported JavaScript runtime could be found" in clean:
            return (logging.DEBUG, clean)
        if "WARNING:" in clean:
            return (logging.WARNING, clean)
        if "ERROR:" in clean:
            return (logging.ERROR, clean)
        return (logging.INFO, clean)

    @classmethod
    def classify_streamlink(cls, line: str) -> Tuple[int, str]:
        clean = line.strip()
        if not clean:
            return (0, "")
        lower = clean.lower()
        if "[error]" in lower or "error:" in lower:
            return (logging.ERROR, clean)
        if "[warning]" in lower or "warning:" in lower:
            return (logging.WARNING, clean)
        return (logging.INFO, clean)


class SafeRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler with owner-only (0600) permissions on POSIX."""

    def _open(self):
        if PLATFORM.name != "windows":
            try:
                fd = os.open(self.baseFilename, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                return os.fdopen(fd, self.mode, encoding=self.encoding)
            except OSError:
                pass
        return super()._open()


class ShortNameFormatter(logging.Formatter):
    """Formats console messages with short subsystem name (e.g. '[cast]' instead of '[slc.cast]')."""

    def format(self, record: logging.LogRecord) -> str:
        orig_name = record.name
        if orig_name.startswith("slc."):
            record.name = orig_name[4:]
        try:
            return super().format(record)
        finally:
            record.name = orig_name


class LogManager:
    """Central logging controller and configuration manager for streaming-lan-cast."""

    _lock = threading.RLock()
    _initialized = False
    _ring_buffer: Optional[RingBufferHandler] = None
    _file_handler: Optional[SafeRotatingFileHandler] = None
    _console_handler: Optional[logging.Handler] = None
    _process_type = "daemon"
    _log_dir = LOG_DIR
    _log_file = DAEMON_LOG
    _root_level = logging.INFO
    _subsystems: Dict[str, int] = {}

    @classmethod
    def is_initialized(cls) -> bool:
        return cls._initialized

    @classmethod
    def setup(
        cls,
        process_type: str = "daemon",
        level: Optional[str] = None,
        log_dir: Optional[str] = None,
        console: bool = True,
        config_file: Optional[str] = None,
    ) -> None:
        """Initialize the logging subsystem for the current process (daemon or cast worker)."""
        with cls._lock:
            cls._process_type = process_type
            cls._log_dir = os.path.abspath(log_dir or LOG_DIR)
            try:
                os.makedirs(cls._log_dir, mode=0o700, exist_ok=True)
            except OSError:
                pass

            cls._log_file = os.path.join(cls._log_dir, f"{process_type}.log")

            # Check config.ini if present
            config_path = config_file or CONFIG_FILE
            ini_level: Optional[str] = None
            ini_subsystems: Dict[str, str] = {}
            if config_path and os.path.exists(config_path):
                try:
                    cp = configparser.ConfigParser()
                    cp.read(config_path, encoding="utf-8")
                    if cp.has_section("logging"):
                        ini_level = cp.get("logging", "level", fallback=None)
                        for k, v in cp.items("logging"):
                            k_clean = k.strip().lower()
                            if k_clean == "level":
                                continue
                            elif k_clean == "subsystems":
                                for part in v.split(","):
                                    if ":" in part:
                                        s, l = part.split(":", 1)
                                        ini_subsystems[s.strip()] = l.strip()
                            else:
                                ini_subsystems[k.strip()] = v.strip()
                except Exception:
                    pass

            # Resolve base logging level: arg > env var > config.ini > INFO
            env_level = os.environ.get("SLC_LOG_LEVEL")
            target_level_name = (level or env_level or ini_level or "INFO").upper()
            cls._root_level = getattr(logging, target_level_name, logging.INFO)

            # Formatter for persistent files and in-memory ring buffer
            file_formatter = logging.Formatter(
                fmt="%(asctime)s [%(process)d] [%(levelname)s] [%(name)s] %(message)s",
                datefmt="%H:%M:%S",
            )
            # Formatter for console output: matches existing "[subsystem] message" convention
            console_formatter = ShortNameFormatter(fmt="[%(name)s] %(message)s")

            # Close existing handlers if re-initializing
            if cls._file_handler:
                try:
                    cls._file_handler.close()
                except Exception:
                    pass
            if cls._console_handler:
                try:
                    cls._console_handler.close()
                except Exception:
                    pass

            # Setup rotating file handler
            try:
                cls._file_handler = SafeRotatingFileHandler(
                    cls._log_file,
                    maxBytes=LOG_MAX,
                    backupCount=1,
                    encoding="utf-8",
                )
                cls._file_handler.setFormatter(file_formatter)
                cls._file_handler.setLevel(cls._root_level)
                cls._file_handler.addFilter(RateLimitFilter(5.0))
            except OSError:
                cls._file_handler = None

            # Setup in-memory ring buffer
            cls._ring_buffer = RingBufferHandler(capacity=200)
            cls._ring_buffer.setFormatter(file_formatter)
            cls._ring_buffer.setLevel(cls._root_level)
            cls._ring_buffer.addFilter(RateLimitFilter(5.0))

            # Setup console handler
            if console:
                cls._console_handler = logging.StreamHandler(sys.stdout)
                cls._console_handler.setFormatter(console_formatter)
                cls._console_handler.setLevel(cls._root_level)
                cls._console_handler.addFilter(RateLimitFilter(5.0))
            else:
                cls._console_handler = None

            # Configure slc namespace parent logger
            slc_logger = logging.getLogger("slc")
            slc_logger.setLevel(cls._root_level)
            slc_logger.handlers.clear()
            slc_logger.propagate = False

            if cls._file_handler:
                slc_logger.addHandler(cls._file_handler)
            if cls._ring_buffer:
                slc_logger.addHandler(cls._ring_buffer)
            if cls._console_handler:
                slc_logger.addHandler(cls._console_handler)

            # Configure 3rd-party loggers with smart filters
            cls._configure_third_party_loggers()

            # Apply subsystem overrides from config.ini
            for sub, lvl in ini_subsystems.items():
                cls.set_level(lvl, sub)

            # Parse granular subsystem overrides from env (e.g. SLC_LOG_CONFIG="cast:DEBUG,media:INFO")
            cfg = os.environ.get("SLC_LOG_CONFIG", "").strip()
            if cfg:
                for part in cfg.split(","):
                    if ":" in part:
                        sub, lvl = part.split(":", 1)
                        cls.set_level(lvl.strip(), sub.strip())

            cls._initialized = True

    @classmethod
    def _configure_third_party_loggers(cls) -> None:
        """Attach smart filters and sinks to 3rd-party libraries."""
        # 1. pychromecast: keep at DEBUG/INFO, but drop heartbeats
        pyc_logger = logging.getLogger("pychromecast")
        for h in pyc_logger.handlers:
            if h not in (cls._file_handler, cls._ring_buffer, cls._console_handler):
                try:
                    h.close()
                except Exception:
                    pass
        pyc_logger.handlers.clear()
        pyc_logger.propagate = False
        pyc_logger.setLevel(cls._root_level)
        noise_filter = ChromecastNoiseFilter()
        pyc_logger.addFilter(noise_filter)

        if cls._file_handler:
            pyc_logger.addHandler(cls._file_handler)
        if cls._ring_buffer:
            pyc_logger.addHandler(cls._ring_buffer)
        if cls._console_handler:
            pyc_logger.addHandler(cls._console_handler)

        # 2. urllib3: suppress pool reuse notices
        logging.getLogger("urllib3").setLevel(logging.WARNING)

        # 3. zeroconf: suppress continuous mDNS multicast queries
        logging.getLogger("zeroconf").setLevel(logging.WARNING)

    @classmethod
    def get_logger(cls, subsystem: str = "cast") -> logging.Logger:
        """Return a namespaced logger with smart filtering attached."""
        if not cls._initialized:
            cls.setup()
        name = subsystem.strip() if subsystem else "cast"
        logger = logging.getLogger(f"slc.{name}")
        # Custom display name on log record for console formatter
        return logger

    @classmethod
    def set_level(cls, level_name: str, subsystem: Optional[str] = None) -> bool:
        """Dynamically update log level globally or for a specific subsystem."""
        lvl = getattr(logging, level_name.upper(), None)
        if lvl is None:
            return False
        with cls._lock:
            if subsystem:
                sub_clean = subsystem.strip()
                cls._subsystems[sub_clean] = lvl
                logging.getLogger(f"slc.{sub_clean}").setLevel(lvl)
                if sub_clean == "pychromecast":
                    logging.getLogger("pychromecast").setLevel(lvl)
            else:
                cls._root_level = lvl
                logging.getLogger("slc").setLevel(lvl)
                if cls._file_handler:
                    cls._file_handler.setLevel(lvl)
                if cls._ring_buffer:
                    cls._ring_buffer.setLevel(lvl)
                if cls._console_handler:
                    cls._console_handler.setLevel(lvl)
        return True

    @classmethod
    def get_level(cls) -> str:
        """Return current root log level name."""
        return logging.getLevelName(cls._root_level)

    @classmethod
    def get_tail(cls, count: int = 100) -> List[str]:
        """Return recent in-memory log lines."""
        if not cls._ring_buffer:
            return []
        return cls._ring_buffer.get_tail(count)

    @classmethod
    def read_file_tail(cls, filepath: str, count: int = 50) -> List[str]:
        """Safely read the last `count` lines of a log file without reading the entire file."""
        if not os.path.exists(filepath):
            return []
        try:
            size = os.path.getsize(filepath)
            if size == 0:
                return []
            # Read last 64 KB or the whole file if smaller
            chunk_size = min(size, 65536)
            with open(filepath, "rb") as f:
                f.seek(size - chunk_size)
                data = f.read(chunk_size)
            lines = data.decode("utf-8", "replace").splitlines()
            return lines[-count:]
        except Exception:
            return []

    @classmethod
    def log_binary_stderr(cls, tool: str, line: str) -> None:
        """Classify and route an external binary stderr line."""
        clean = line.strip()
        if not clean:
            return
        if tool == "ffmpeg":
            lvl, msg = BinaryStderrClassifier.classify_ffmpeg(clean)
        elif tool == "yt-dlp":
            lvl, msg = BinaryStderrClassifier.classify_ytdlp(clean)
        elif tool == "streamlink":
            lvl, msg = BinaryStderrClassifier.classify_streamlink(clean)
        else:
            lvl, msg = (logging.INFO, clean)

        if lvl > 0 and msg:
            logger = cls.get_logger(tool)
            logger.log(lvl, msg)
