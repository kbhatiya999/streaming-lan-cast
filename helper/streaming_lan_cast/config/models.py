"""Strongly typed immutable configuration models for streaming-lan-cast."""

from dataclasses import dataclass, field
import os
import tempfile
from typing import Dict, List, Optional

from .paths import slc_home


@dataclass(slots=True, frozen=True)
class LoggingSettings:
    """Configuration for logging levels, sinks, and rotation."""
    level: str = "INFO"
    subsystems: Dict[str, str] = field(default_factory=dict)
    log_dir: str = ""
    max_bytes: int = 10 * 1024 * 1024  # 10 MB per file
    backup_count: int = 1
    console: bool = True


@dataclass(slots=True, frozen=True)
class NetworkSettings:
    """Configuration for network binding and listening ports."""
    control_port: int = 9988
    proxy_port: int = 8088
    dmr_port: int = 9197
    bind_host: str = "127.0.0.1"
    vpn_only: bool = True          # renderers never fetch the internet themselves (the leak protection)
    require_vpn: bool = False      # refuse internet requests while the VPN is down
    guess_master_urls: bool = False  # try playlist names the page never asked for (404s a site can notice)


@dataclass(slots=True, frozen=True)
class PlaybackSettings:
    """Defaults for stream ingestion, buffering, and segmentation."""
    default_quality: str = "best"
    live_edge: int = 2
    threads: int = 3
    ringbuffer: str = "8M"
    low_latency: bool = False
    vod_pull_wait: int = 60
    insecure: bool = False
    max_ahead_s: float = 180.0


@dataclass(slots=True, frozen=True)
class DeviceSettings:
    """Device discovery, profile override, and hardware cap settings."""
    default_tv: str = ""
    profile: str = ""
    force_hls: bool = False
    h264_max_height: int = 1088
    cast_app_id: str = "C4B6F8FF"


@dataclass(slots=True, frozen=True)
class AppSettings:
    """Top-level unified application configuration."""
    logging: LoggingSettings = field(default_factory=LoggingSettings)
    network: NetworkSettings = field(default_factory=NetworkSettings)
    playback: PlaybackSettings = field(default_factory=PlaybackSettings)
    device: DeviceSettings = field(default_factory=DeviceSettings)
    site_allow: Dict[str, List[str]] = field(default_factory=dict)

    token_dir: str = field(
        default_factory=slc_home
    )
    config_file: str = field(
        default_factory=lambda: os.path.join(
            slc_home(), "config.ini"
        )
    )
    token_file: str = field(
        default_factory=lambda: os.path.join(
            slc_home(), "token"
        )
    )
    pid_file: str = field(
        default_factory=lambda: os.path.join(
            tempfile.gettempdir(), "streaming-lan-cast-proxy.pid"
        )
    )
    state_file: str = field(
        default_factory=lambda: os.path.join(
            tempfile.gettempdir(), "streaming-lan-cast-state.json"
        )
    )

    helper_version: str = "0.6.0"
    version_url: str = "https://fabriziosantidev.github.io/streaming-lan-cast/version.json"
    is_windows: bool = field(default_factory=lambda: os.name == "nt")
    frozen: bool = False
