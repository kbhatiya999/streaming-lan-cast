"""Core engine and session management for streaming-lan-cast."""

from .engine import (
    _classify_source,
    _declares_drm,
    _headers_list_to_map,
    _hls_is_vod,
    _mp4_moov_at_end,
    _proto_target,
    _quality_rank,
    _resolve_hls_url,
    _resolve_youtube,
    _safe_quality,
    _source_reachable,
    _start_file_remux,
    _start_youtube_remux,
    _write_header_config,
    _yt_codec_family,
    parse_replay_headers,
    prepare_media_server,
    probe_stream,
)
from .profile import DeviceProfile, DeviceProfileRegistry
from .session import DeviceCaps, MediaSession

__all__ = [
    "DeviceCaps",
    "DeviceProfile",
    "DeviceProfileRegistry",
    "MediaSession",
    "_classify_source",
    "_declares_drm",
    "_headers_list_to_map",
    "_hls_is_vod",
    "_mp4_moov_at_end",
    "_proto_target",
    "_quality_rank",
    "_resolve_hls_url",
    "_resolve_youtube",
    "_safe_quality",
    "_source_reachable",
    "_start_file_remux",
    "_start_youtube_remux",
    "_write_header_config",
    "_yt_codec_family",
    "parse_replay_headers",
    "prepare_media_server",
    "probe_stream",
]
