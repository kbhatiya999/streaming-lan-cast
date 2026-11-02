"""Control daemon and device discovery."""

from .discovery import (
    _avtransport_control_url,
    _cast_hosts,
    _parse_dlna_device,
    _primary_multicast_ip,
    _remember_cast_host,
    _ssdp_search,
    cached_devices,
    discover_all_devices,
    discover_cast_devices,
    discover_dlna_renderers,
    peek_device_by_host,
)
from .server import (
    _check_latest_version,
    _refresh_ytdlp,
    _youtube_meta,
    serve_control,
    stream_meta,
)

__all__ = [
    "_avtransport_control_url",
    "_cast_hosts",
    "_check_latest_version",
    "_parse_dlna_device",
    "_primary_multicast_ip",
    "_refresh_ytdlp",
    "_remember_cast_host",
    "_ssdp_search",
    "_youtube_meta",
    "cached_devices",
    "discover_all_devices",
    "discover_cast_devices",
    "discover_dlna_renderers",
    "peek_device_by_host",
    "serve_control",
    "stream_meta",
]
