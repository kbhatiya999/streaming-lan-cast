"""seekable-file: a finished HLS video (TS segments or fMP4 segments with sidx) served to a DLNA renderer
as ONE seekable file (servers/hls_file.py or servers/hls_stitch.py), for a renderer whose HLS player fails
(4XVR on the Quest)."""

import logging
from typing import Optional, List, Dict, Any, Tuple

from ..core.session import MediaSession
from ..core.source import Source
from ..utils import log
from .base import ParamSpec, Provides, Strategy, StrategyContext
from .hls_file import HlsFileStrategy
from .stitched_mp4 import StitchedMp4


class SeekableFile(Strategy):
    id = "seekable-file"
    label = "Seekable file"
    requests = "measures"
    params = [ParamSpec("index", "enum", "sidx", "Seek index", ["sidx", "none"])]

    def __init__(self):
        super().__init__()
        self._ts = HlsFileStrategy()
        self._fmp4 = StitchedMp4()

    def requests_for(self, src: Optional[Source]) -> str:
        """Tag is 'measures', except fMP4 whose segment sizes can be reserved from the declared peak
        bitrate (nothing measured), or whose sizes are already saved: those count as 'player'."""
        if src is not None and (src.container == "fmp4" or any(r.container == "fmp4" for r in (src.renditions or []))):
            if self._fmp4.requests_for(src) == "player":
                return "player"
        if src is not None:
            # Check if sizes are cached for fMP4
            try:
                from ..servers.hls_stitch import _index_cache_file, _load_index
                init_url = (src.extras.get("init_url") if src.extras else "") or getattr(src, "init_url", "")
                seg_urls = (src.extras.get("segment_urls") if src.extras else []) or getattr(src, "segment_urls", [])
                if init_url and seg_urls:
                    cfile = _index_cache_file(init_url, seg_urls)
                    if _load_index(cfile, len(seg_urls)) is not None:
                        log("strategies: seekable-file (fMP4) saved sizes match; counts as 'player'", logging.DEBUG)
                        return "player"
                cache_file = src.extras.get("cache_file") if src.extras else None
                if cache_file:
                    num_segs = src.extras.get("num_segs", 0)
                    if _load_index(cache_file, num_segs) is not None:
                        log("strategies: seekable-file (fMP4) saved sizes match; counts as 'player'", logging.DEBUG)
                        return "player"
            except Exception:
                pass
        return self.requests

    def accepts(self, src: Optional[Source], caps) -> Tuple[bool, str]:
        if getattr(caps, "transport", "") == "cast":
            return False, "for DLNA renderers"
        if src is None:
            return True, "HLS as one seekable file"
        if src.protocol != "hls":
            return False, f"source is {src.protocol}, not HLS"
        if not src.is_vod:
            return False, "a live stream has no end to lay out as a file"

        is_fmp4 = (src.container == "fmp4" or any(r.container == "fmp4" for r in (src.renditions or [])))
        if is_fmp4:
            return self._fmp4.accepts(src, caps)
        return self._ts.accepts(src, caps)

    def provides(self, src: Optional[Source]) -> Provides:
        return Provides(seek="vod")

    def start(self, ctx: StrategyContext) -> Optional[MediaSession]:
        is_fmp4 = (ctx.src is not None and (ctx.src.container == "fmp4" or any(r.container == "fmp4" for r in (ctx.src.renditions or []))))
        if is_fmp4:
            session = self._fmp4.start(ctx)
        else:
            session = self._ts.start(ctx)
        if session is not None:
            session.strategy = self.id
        return session
