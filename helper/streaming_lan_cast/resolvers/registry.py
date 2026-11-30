"""Central registry coordinating site resolvers in priority order."""

import logging
from typing import Dict, List, Optional

from ..core.session import DeviceCaps
from ..core.source import Source
from ..utils import log
from .base import BaseResolver
from .generic import GenericResolver
from .kick import KickResolver
from .twitch import TwitchResolver
from .youtube import YouTubeResolver


class ResolverRegistry:
    """Matches page requests against specialized site resolvers or the universal generic resolver."""

    _RESOLVERS: List[BaseResolver] = [
        YouTubeResolver(),
        TwitchResolver(),
        KickResolver(),
        GenericResolver(),  # Fallback
    ]

    @classmethod
    def list_resolvers(cls) -> List[str]:
        return [r.name for r in cls._RESOLVERS]

    @classmethod
    def find_resolver(cls, url: str, hmap: Optional[Dict[str, str]] = None) -> BaseResolver:
        for r in cls._RESOLVERS:
            if r.can_resolve(url, hmap):
                return r
        return cls._RESOLVERS[-1]

    @classmethod
    def resolve(
        cls,
        url: str,
        hmap: Optional[Dict[str, str]] = None,
        caps: Optional[DeviceCaps] = None,
        quality: Optional[str] = None,
        extra: Optional[Dict] = None,
    ) -> List[Source]:
        """Resolves a URL into one or more typed Source instances."""
        resolver = cls.find_resolver(url, hmap)
        log(f"resolvers: selected [{resolver.name}] for {url[:60]}", logging.DEBUG)
        return resolver.resolve(url, hmap=hmap, caps=caps, quality=quality, extra=extra)
