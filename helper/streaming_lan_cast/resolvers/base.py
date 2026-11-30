"""Base abstract site resolver interface for streaming-lan-cast.

Site resolvers extract facts from a website and output typed Source objects.
Resolvers contain zero media serving code; serving is delegated to generic delivery strategies.
"""

from abc import ABC, abstractmethod
from typing import Dict, List, Optional

from ..core.session import DeviceCaps
from ..core.source import Source


class BaseResolver(ABC):
    """Abstract site resolver that discovers and models playable media sources."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Friendly name of the resolver."""
        pass

    @abstractmethod
    def can_resolve(self, url: str, hmap: Optional[Dict[str, str]] = None) -> bool:
        """Returns True if this resolver recognizes and handles the given URL."""
        pass

    @abstractmethod
    def resolve(
        self,
        url: str,
        hmap: Optional[Dict[str, str]] = None,
        caps: Optional[DeviceCaps] = None,
        quality: Optional[str] = None,
        extra: Optional[Dict] = None,
    ) -> List[Source]:
        """Resolves the page into one or more typed Source instances, ordered by preference."""
        pass
