"""Generic fallback site plugin."""

from typing import Any, Dict, List, Optional
from ..core.source import Source
from .base import SitePlugin


class GenericSitePlugin(SitePlugin):
    id: str = "generic"
    domains: List[str] = []

    def matches(self, url: str) -> bool:
        return True  # Fallback matches any URL

    def resolve_source(
        self,
        url: str,
        headers: Dict[str, str],
        caps: Any,
        quality: str = "best",
        extra: Optional[Dict[str, Any]] = None,
    ) -> Optional[List[Source]]:
        from ..resolvers.registry import ResolverRegistry
        return ResolverRegistry.resolve(url, hmap=headers, caps=caps, quality=quality, extra=extra)
