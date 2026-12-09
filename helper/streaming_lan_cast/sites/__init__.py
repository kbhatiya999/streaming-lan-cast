"""Site intelligence plugin architecture for streaming-lan-cast."""

from .base import SitePlugin
from .registry import SiteRegistry
from .kick import KickPlugin
from .youtube import YouTubePlugin
from .astala import AstalaPlugin
from .faphouse import FaphousePlugin
from .generic import GenericSitePlugin

__all__ = [
    "SitePlugin",
    "SiteRegistry",
    "KickPlugin",
    "YouTubePlugin",
    "AstalaPlugin",
    "FaphousePlugin",
    "GenericSitePlugin",
]
