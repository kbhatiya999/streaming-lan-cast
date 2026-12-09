"""Site plugin for FapHouse and FlixCDN networks."""

import logging
from typing import Any, Dict, List
from ..utils import log
from .base import SitePlugin


class FaphousePlugin(SitePlugin):
    id: str = "faphouse"
    domains: List[str] = ["faphouse.com", "flixcdn.com"]

    def correct_probe_metadata(self, renditions: List[Any], playing_url: str, headers: Dict[str, str]) -> None:
        """Fixes FlixCDN master playlists declaring avc1 when segments are actually av01."""
        from ..media.probe import hls_video_codecs
        actual = hls_video_codecs(playing_url, headers)
        if len(actual) != 1:
            return
        real = next(iter(actual))
        playing = next((r for r in renditions if getattr(r, "url", "") == playing_url), None)
        declared = getattr(playing, "vcodec", "") if playing is not None else ""
        if playing is None:
            fams = {getattr(r, "vcodec", "") for r in renditions}
            declared = next(iter(fams)) if len(fams) == 1 else ""
        if not declared or declared == real:
            return
        fixed = [r for r in renditions if getattr(r, "vcodec", "") == declared]
        for r in fixed:
            r.vcodec = real
        log(f"sites.faphouse: corrected lying master codec ({declared} -> {real}) for {len(fixed)} renditions", logging.WARNING)
