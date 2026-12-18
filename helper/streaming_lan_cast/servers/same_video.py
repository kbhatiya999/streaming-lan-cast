"""Whether a replacement link is the video that was saved, so a playlist never plays something else.

Links expire. A fallback that takes whatever answers can pick the page's trailer or a neighbouring
video, and then save it as the entry. A replacement has to run as long as the saved video.
"""

import logging
import re
from typing import Any, Dict

from ..utils import log
from .fetch import FetchClient, NullPacer
from .hls_file import pick_variant

_PREVIEW = re.compile(r"preview|trailer|teaser|sample|heatmap|\bfree_|/thumb", re.I)
_QUALITY_TAG = re.compile(r"(?:\d{3,4}p?|[248]k)", re.I)
_lengths: Dict[str, float] = {}


def _name(url: str) -> str:
    return _QUALITY_TAG.sub("", url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1])


def _length(url: str, headers: Dict[str, str], slicer: Any) -> float:
    """How long the video at url plays, in seconds; 0 when that can't be read."""
    if url in _lengths:
        return _lengths[url]
    got = 0.0
    try:
        if ".m3u8" in url.split("?", 1)[0].lower():
            client = FetchClient(pacer=NullPacer(max_bytes=0), default_headers=headers)

            def _text(u: str) -> str:
                r = client.fetch(u, timeout=10.0)
                try:
                    return r.read().decode("utf-8", "replace") if r.status_code in (200, 206) else ""
                finally:
                    r.close()

            text = _text(url)
            if "#EXT-X-STREAM-INF" in text and "#EXTINF" not in text:
                text = _text(pick_variant(text, url))
            got = sum(float(x) for x in re.findall(r"#EXTINF:([\d.]+)", text))
        elif slicer is not None:
            got = float(slicer.probe_duration(url, headers=headers) or 0.0)
    except Exception as e:
        log(f"same_video: can't read a replacement's length: {type(e).__name__}", logging.DEBUG)
    if got > 0:
        _lengths[url] = got
    return got


def same_video(url: str, saved_url: str, saved_duration: float, headers: Dict[str, str],
               slicer: Any = None) -> bool:
    if url == saved_url:
        return True
    ok = not (_PREVIEW.search(url.split("?", 1)[0]) and not _PREVIEW.search(saved_url.split("?", 1)[0]))
    want = float(saved_duration or 0.0)
    if ok:
        got = _length(url, headers, slicer) if want > 0 else 0.0
        if want > 0 and got > 0:
            ok = abs(got - want) <= max(5.0, want * 0.02)
        else:                       # nothing to compare: only the same file name, e.g. a re-signed link
            ok = _name(url) == _name(saved_url)
    if not ok:
        log(f"same_video: not using {url.split('?', 1)[0].rsplit('/', 1)[-1][:50]} in place of the saved video")
    return ok
