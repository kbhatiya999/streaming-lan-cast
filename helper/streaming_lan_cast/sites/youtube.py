"""Site plugin for YouTube (youtube.com, youtu.be)."""

import json
import logging
import subprocess
from typing import Any, Dict, List, Optional

from ..config import NO_WINDOW
from ..core.source import Source
from ..utils import _ytdlp_cmd, log
from .base import SitePlugin


class YouTubePlugin(SitePlugin):
    id: str = "youtube"
    domains: List[str] = ["youtube.com", "youtu.be"]

    @property
    def default_site_allow(self) -> List[str]:
        return ["player", "reads-ahead", "downloads"]

    def resolve_source(
        self,
        url: str,
        headers: Dict[str, str],
        caps: Any,
        quality: str = "best",
        extra: Optional[Dict[str, Any]] = None,
    ) -> Optional[List[Source]]:
        from ..resolvers.youtube import YouTubeResolver
        return YouTubeResolver.resolve(url, hmap=headers, caps=caps, quality=quality, extra=extra)

    def extract_metadata(self, page_url: str) -> Dict[str, Any]:
        """Extracts YouTube thumbnail, title, and author for Cast/receiver display."""
        import re
        meta: Dict[str, Any] = {}
        vid = re.search(r"(?:v=|youtu\.be/|/live/|/shorts/)([A-Za-z0-9_-]{11})", page_url or "")
        if vid:
            meta["img"] = f"https://i.ytimg.com/vi/{vid.group(1)}/hqdefault.jpg"
        try:
            from ..control.qualities import stream_meta
            sm = stream_meta(page_url)
            if sm.get("title"):
                meta["title"] = sm["title"]
            if sm.get("author"):
                meta["sub"] = sm["author"]
        except Exception:
            pass
        return meta

    def refresh_stream_urls(self, page_url: str, format_ids: List[str]) -> Dict[str, str]:
        """Fetch newly issued upstream DASH/HLS URLs for YouTube format IDs."""
        cmd = _ytdlp_cmd()
        if not cmd:
            return {}
        try:
            out = subprocess.run(
                cmd + ["-J", "--no-warnings", "--no-playlist", "--", page_url],
                capture_output=True,
                text=True,
                timeout=45,
                creationflags=NO_WINDOW,
            )
            fmts = json.loads(out.stdout or "").get("formats") or []
        except Exception as e:
            log(f"sites.youtube: yt-dlp re-resolve failed: {type(e).__name__}: {str(e)[:80]}", logging.WARNING)
            return {}
        want = {str(i) for i in format_ids}
        return {
            str(f["format_id"]): f["url"]
            for f in fmts
            if str(f.get("format_id")) in want and f.get("url") and f.get("protocol") == "https"
        }
