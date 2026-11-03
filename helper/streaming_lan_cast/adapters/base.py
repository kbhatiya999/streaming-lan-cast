"""Base adapter class for source-specific and protocol-specific stream preparation."""

from abc import ABC, abstractmethod


class BaseSourceAdapter(ABC):
    """Base class for all source stream adapters."""

    @abstractmethod
    def can_handle(self, args, target: str, hmap: dict) -> bool:
        """Returns True if this adapter can handle the given target/request."""
        pass

    @abstractmethod
    def prepare(self, args, ip: str, caps, tv: str, hmap: dict, cleanups: list):
        """Prepares and launches the media server, returning a MediaSession, or None if skipped/failed."""
        pass
