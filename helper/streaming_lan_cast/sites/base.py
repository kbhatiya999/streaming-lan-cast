"""Base contract for domain-specific site intelligence plugins."""

from abc import ABC
from typing import Any, Dict, List, Optional
from ..core.source import Source


class SitePlugin(ABC):
    """Encapsulates all domain-specific quirks, resolution logic, and anti-bot rules."""

    id: str = "generic"
    domains: List[str] = []

    def matches(self, url: str) -> bool:
        """Returns True if this plugin handles the given page or media URL."""
        if not url:
            return False
        from ..core.tuning import extract_site_domain
        d = extract_site_domain(url)
        if not d:
            from ..strategies import extract_site
            d = extract_site(url)
        d = (d or "").strip().lower()
        if d.startswith("www."):
            d = d[4:]
        for dom in self.domains:
            dom = dom.strip().lower()
            if dom.startswith("www."):
                dom = dom[4:]
            if d == dom or d.endswith("." + dom):
                return True
        return False

    def resolve_source(
        self,
        url: str,
        headers: Dict[str, str],
        caps: Any,
        quality: str = "best",
        extra: Optional[Dict[str, Any]] = None,
    ) -> Optional[List[Source]]:
        """Custom resolver logic for this domain, returning candidate Sources."""
        return None

    def deobfuscate_url(self, candidate_url: str) -> str:
        """Transforms scrambled CDN tokens or URLs (e.g. AstalaVR anti-scraping tokens)."""
        return candidate_url

    def correct_probe_metadata(self, renditions: List[Any], playing_url: str, headers: Dict[str, str]) -> None:
        """Corrects lying container/codec metadata (e.g. FlixCDN declaring AVC for HEVC)."""
        pass

    def resolve_live_or_recording(self, page_url: str, quality: str = "") -> Dict[str, Any]:
        """Site-specific live recording lookup (e.g. Kick API). Returns {'live': bool|None, 'rec': str}."""
        return {"live": None, "rec": ""}

    def refresh_stream_url(self, page_url: str, format_id: str) -> Optional[str]:
        """Dynamic URL refresher for expiring tokens (e.g. YouTube DASH itags)."""
        return None

    def refresh_stream_urls(self, page_url: str, format_ids: List[str]) -> Dict[str, str]:
        """Dynamic batch URL refresher for expiring tokens."""
        res = {}
        for fid in format_ids:
            u = self.refresh_stream_url(page_url, fid)
            if u:
                res[str(fid)] = u
        return res

    def extract_metadata(self, page_url: str) -> Dict[str, Any]:
        """Extracts display metadata (title, sub/author, img) for receiver UI cards."""
        return {}

    @property
    def default_site_allow(self) -> List[str]:
        """Default allowed request tags under [site_allow]."""
        return ["player"]
