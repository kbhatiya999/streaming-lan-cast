"""The picture size of each queued video, read from the video itself.

A playlist name like index-f3-v1-a1.m3u8 says nothing about quality, so the first megabyte of the
first segment is fetched and ffmpeg reports its size. Done in the background, once per video.
"""

import logging
import re
import subprocess
import threading
from typing import Any, Dict

from ..config import NO_WINDOW
from ..core.playlist import parse_hls_manifest_segments
from ..media.probe import strip_picture
from ..utils import _ffmpeg_bin, log
from ..utils.network import normalize_media_url
from .fetch import FetchClient, NullPacer
from .hls_file import pick_variant

_HEAD_BYTES = 1024 * 1024
_known: Dict[str, str] = {}          # media URL without its query -> "1080p" ("" = could not tell)
_pending = set()
_lock = threading.Lock()
_slots = threading.Semaphore(2)      # at most two videos looked at at once


def label(width: int, height: int) -> str:
    for name, h, w in (("8K", 3840, 7000), ("6K", 3000, 5500), ("5K", 2500, 4800), ("4K", 2000, 3500),
                       ("2K", 1400, 2400), ("1080p", 1000, 1800), ("720p", 700, 1200), ("480p", 450, 840)):
        if height >= h or width >= w:
            return name
    return f"{height}p"


def quality_of(item: Dict[str, Any]) -> str:
    """The label if it is known already, else "" (and it is looked up for next time)."""
    media = normalize_media_url(item.get("media") or item.get("url") or "")
    key = media.split("?", 1)[0]
    if ".m3u8" not in key.lower():
        return item.get("res") or ""
    with _lock:
        if key in _known:
            return _known[key] or item.get("res") or ""
        if key not in _pending:
            _pending.add(key)
            threading.Thread(target=_look, args=(key, media, dict(item.get("headers") or {})),
                             daemon=True).start()
    return item.get("res") or ""


def _look(key: str, url: str, headers: Dict[str, str]) -> None:
    found = ""
    try:
        with _slots:
            found = _probe(url, headers)
    except Exception as e:
        log(f"queue_quality: {key.rsplit('/', 1)[-1]}: {type(e).__name__}", logging.DEBUG)
    finally:
        with _lock:
            _pending.discard(key)
            if found:
                _known[key] = found      # a failure is tried again later


def _probe(url: str, headers: Dict[str, str]) -> str:
    ff = _ffmpeg_bin()
    if not ff:
        return ""
    client = FetchClient(pacer=NullPacer(max_bytes=0), default_headers=headers)

    def _get(u: str, limit: int = 0) -> bytes:
        r = client.fetch(u, timeout=12.0)
        try:
            data = b""
            for chunk in r.iter_content(65536):
                data += chunk
                if limit and len(data) >= limit:
                    break
            return data
        finally:
            r.close()

    text = _get(url).decode("utf-8", "replace")
    if "#EXT-X-STREAM-INF" in text and "#EXTINF" not in text:
        url = pick_variant(text, url)
        text = _get(url).decode("utf-8", "replace")
    init_url, segs = parse_hls_manifest_segments(text, url)
    if not segs:
        return ""
    head = (_get(init_url) if init_url else b"") + strip_picture(_get(segs[0].url, _HEAD_BYTES))
    out = subprocess.run([ff, "-hide_banner", "-i", "pipe:0"], input=head, capture_output=True,
                         timeout=20, creationflags=NO_WINDOW).stderr.decode("utf-8", "replace")
    m = re.search(r"Video:.*?[ ,](\d{3,5})x(\d{3,5})", out)
    return label(int(m.group(1)), int(m.group(2))) if m else ""
