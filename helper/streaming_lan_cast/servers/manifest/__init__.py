"""Declarative Manifest AST engine for HLS, DASH, and proxy manipulation."""

from .ast import (
    HlsSegment,
    HlsTag,
    HlsVariant,
    ManifestAST,
)
from .crypto import (
    KeyCache,
    fetch_key,
    parse_key_tag,
    rewrite_key_tag,
)
from .rewriter import (
    absolutize_mpd,
    extract_query_param,
    mpd_filter_height,
    mpd_video_heights,
    rewrite_manifest,
)
from .variants import (
    _H264_MAXH,
    _VCODEC_ORDER,
    codec_family,
    master_url_candidates,
    page_hls_ladder,
    parse_master_variants,
    prefer_h264_codec,
)

__all__ = [
    "HlsTag",
    "HlsSegment",
    "HlsVariant",
    "ManifestAST",
    "rewrite_manifest",
    "extract_query_param",
    "absolutize_mpd",
    "mpd_video_heights",
    "mpd_filter_height",
    "codec_family",
    "parse_master_variants",
    "master_url_candidates",
    "page_hls_ladder",
    "prefer_h264_codec",
    "KeyCache",
    "parse_key_tag",
    "fetch_key",
    "rewrite_key_tag",
    "_H264_MAXH",
    "_VCODEC_ORDER",
]
