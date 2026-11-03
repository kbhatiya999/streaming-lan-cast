"""Media session and device capability models for the Unified Media Engine."""

from ..utils import log


class DeviceCaps:
    """Receiver hardware and demuxer capabilities for media format negotiation."""
    def __init__(self, can_dash=False, can_hls=True, needs_clean_url=False,
                 supported_codecs=None, model=""):
        self.can_dash = can_dash
        self.can_hls = can_hls
        self.needs_clean_url = needs_clean_url
        self.supported_codecs = supported_codecs or {"avc", "aac"}
        self.model = model or ""


class MediaSession:
    """Encapsulates a running local HTTP media server and its lifecycle."""
    def __init__(self, local_url, mime_type, title, is_vod=False, duration=0.0,
                 meta=None, httpd=None, cleanups=None, extra=None):
        self.local_url = local_url
        self.mime_type = mime_type
        self.title = title
        self.is_vod = is_vod
        self.duration = duration
        self.meta = meta
        self.httpd = httpd
        self.cleanups = cleanups or []
        self.extra = extra or {}

    def cleanup(self):
        """Clean up background remuxing subprocesses, temp directories, and HTTP servers."""
        for fn in self.cleanups:
            try:
                fn()
            except Exception as e:
                log(f"MediaSession cleanup error: {e}")
        if self.httpd:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
