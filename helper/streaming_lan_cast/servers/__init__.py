"""HTTP streaming servers and proxy handlers."""

from .base import ThreadingHTTPServer, bind_server_with_fallback
from .dash_server import (
    _build_mpd,
    _dash_url_refresher,
    _make_dash_server,
    _probe_dash_ranges,
    _youtube_format_urls,
)
from .dir_server import _make_dir_server
from .file_vod import make_file_vod_handler
from .manifest import (
    HlsSegment,
    HlsTag,
    HlsVariant,
    ManifestAST,
    extract_query_param,
    rewrite_manifest,
)
from .hls_proxy import (
    _cf_get,
    _classify_stream,
    _hls_variants,
    _media_signature,
    _page_hls_ladder,
    _prefer_h264_codec,
    _resolve_sniffed_master,
    make_hls_proxy,
)
from .live_pipe import (
    VodSpool,
    _TsPace,
    make_handler,
    make_vod_handler,
)
from .transcode import (
    _hls_duration,
    _hls_media_parts,
    _hls_video_codec,
    _make_transcode_server,
    _start_transcode_h264,
)

__all__ = [
    "ThreadingHTTPServer",
    "bind_server_with_fallback",
    "_build_mpd",
    "_dash_url_refresher",
    "_make_dash_server",
    "_probe_dash_ranges",
    "_youtube_format_urls",
    "_make_dir_server",
    "make_file_vod_handler",
    "make_hls_proxy",
    "_cf_get",
    "_classify_stream",
    "_hls_variants",
    "_media_signature",
    "_page_hls_ladder",
    "_prefer_h264_codec",
    "_resolve_sniffed_master",
    "VodSpool",
    "_TsPace",
    "make_handler",
    "make_vod_handler",
    "_hls_duration",
    "_hls_media_parts",
    "_hls_video_codec",
    "_make_transcode_server",
    "_start_transcode_h264",
]
