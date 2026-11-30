"""HTTP streaming servers and proxy handlers."""

from .base import ThreadingHTTPServer, bind_server_with_fallback
from .fetch import FetchClient, FetchError, FetchResponse
from .segment_cache import SegmentCache
from .hls_stitch import StitchedSegmentIndex, make_stitched_mp4_server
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
    _prefer_h264_codec,
    make_hls_proxy,
)
from .live_pipe import (
    _TsPace,
    make_handler,
)
from .transcode import (
    _hls_duration,
    _hls_media_parts,
    _hls_video_codec,
    _make_transcode_server,
    _start_transcode_h264,
)
import hashlib
import re
import unicodedata


def slugify(title: str, maxlen: int = 60, default: str = "video") -> str:
    """Normalize title to ASCII slug: [a-z0-9-], collapsed runs of dashes, at most maxlen chars."""
    if not title:
        return default
    # NFKD decomposition to separate base letters from diacritics
    s = unicodedata.normalize("NFKD", str(title)).encode("ascii", "ignore").decode("ascii")
    # Lowercase and replace non-alphanumeric chars with '-'
    s = re.sub(r"[^a-z0-9]+", "-", s.lower())
    # Collapse multiple dashes and strip boundary dashes
    s = re.sub(r"-+", "-", s).strip("-")
    # Truncate to maxlen and strip any trailing dash
    s = s[:maxlen].rstrip("-")
    return s or default


def media_path(page_url: str = "", title: str = "", ext: str = "mp4", media_url: str = "") -> str:
    """Unique local media path per video: /<id>/<slug>.<ext>

    - id: first 8 hex characters of sha1(page_url or media_url fallback).
    - slug: NFKD ASCII slug of title ([a-z0-9-]), collapsed runs, max 60 chars, fallback 'video'.
    - ext: file extension without dot.
    """
    target = page_url if isinstance(page_url, str) and page_url else (media_url if isinstance(media_url, str) else "")
    ident = hashlib.sha1(target.encode("utf-8", "replace")).hexdigest()[:8]
    clean_ext = ext.lstrip(".") if isinstance(ext, str) else "mp4"
    title_str = title if isinstance(title, str) else ""
    slug = slugify(title_str)
    return f"/{ident}/{slug}.{clean_ext}"


__all__ = [
    "slugify",
    "media_path",
    "HlsSegment",
    "HlsTag",
    "HlsVariant",
    "ManifestAST",
    "extract_query_param",
    "rewrite_manifest",
    "ThreadingHTTPServer",
    "bind_server_with_fallback",
    "FetchClient",
    "FetchError",
    "FetchResponse",
    "SegmentCache",
    "StitchedSegmentIndex",
    "make_stitched_mp4_server",
    "_build_mpd",
    "_dash_url_refresher",
    "_make_dash_server",
    "_probe_dash_ranges",
    "_youtube_format_urls",
    "_make_dir_server",
    "make_file_vod_handler",
    "make_hls_proxy",
    "_cf_get",
    "_prefer_h264_codec",
    "_TsPace",
    "make_handler",
    "_hls_duration",
    "_hls_media_parts",
    "_hls_video_codec",
    "_make_transcode_server",
    "_start_transcode_h264",
]
