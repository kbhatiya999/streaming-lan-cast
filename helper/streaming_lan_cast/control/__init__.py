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
from .launcher import (
    build_cast_args,
    launch_proxy,
    launch_stop,
    spawn_proxy,
)
from .qualities import (
    _youtube_meta,
    fetch_stream_title,
    resolve_qualities,
    resolve_recording,
    stream_meta,
)
from .server import (
    _check_latest_version,
    _refresh_ytdlp,
    serve_control,
)
from .state import CastStateManager

__all__ = [
    "CastStateManager",
    "_avtransport_control_url",
    "_cast_hosts",
    "_check_latest_version",
    "_parse_dlna_device",
    "_primary_multicast_ip",
    "_refresh_ytdlp",
    "_remember_cast_host",
    "_ssdp_search",
    "_youtube_meta",
    "build_cast_args",
    "cached_devices",
    "discover_all_devices",
    "discover_cast_devices",
    "discover_dlna_renderers",
    "fetch_stream_title",
    "launch_proxy",
    "launch_stop",
    "peek_device_by_host",
    "resolve_qualities",
    "resolve_recording",
    "serve_control",
    "spawn_proxy",
    "stream_meta",
]
