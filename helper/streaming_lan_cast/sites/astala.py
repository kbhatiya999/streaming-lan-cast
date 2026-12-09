"""Site plugin for AstalaVR (astalavr.com)."""

from typing import List
from .base import SitePlugin
from ..media.deobfuscate import deobfuscate_astala_url, is_astala_url


class AstalaPlugin(SitePlugin):
    id: str = "astala"
    domains: List[str] = ["astalavr.com"]

    def deobfuscate_url(self, candidate_url: str) -> str:
        """Deobfuscates token parameter in AstalaVR CDN URLs."""
        if is_astala_url(candidate_url):
            return deobfuscate_astala_url(candidate_url)
        return candidate_url
