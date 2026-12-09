"""Registry for site intelligence plugins."""

import logging
from typing import Dict, List, Optional
from ..utils import log
from .base import SitePlugin
from .kick import KickPlugin
from .youtube import YouTubePlugin
from .astala import AstalaPlugin
from .faphouse import FaphousePlugin
from .generic import GenericSitePlugin


class SiteRegistry:
    """Manages discovery and resolution of SitePlugin instances."""

    _PLUGINS: List[SitePlugin] = [
        KickPlugin(),
        YouTubePlugin(),
        AstalaPlugin(),
        FaphousePlugin(),
    ]
    _DEFAULT: SitePlugin = GenericSitePlugin()

    @classmethod
    def register(cls, plugin: SitePlugin) -> None:
        """Register a custom site plugin."""
        cls._PLUGINS.insert(0, plugin)

    @classmethod
    def resolve(cls, url: str) -> SitePlugin:
        """Resolve the optimal SitePlugin matching the given URL."""
        if not url:
            return cls._DEFAULT
        for p in cls._PLUGINS:
            try:
                if p.matches(url):
                    return p
            except Exception as e:
                log(f"sites.registry: error matching plugin {p.id}: {e}", logging.DEBUG)
        return cls._DEFAULT

    @classmethod
    def get(cls, site_id_or_url: str) -> SitePlugin:
        """Lookup plugin by id (e.g. 'kick', 'youtube') or URL."""
        if not site_id_or_url:
            return cls._DEFAULT
        target = site_id_or_url.strip().lower()
        for p in cls._PLUGINS:
            if p.id.lower() == target:
                return p
        return cls.resolve(site_id_or_url)
