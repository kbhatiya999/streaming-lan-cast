"""Media session and device capability models for the Unified Media Engine."""

import logging


class DeviceCaps:
    """Receiver hardware and demuxer capabilities for media format negotiation."""
    def __init__(self, can_dash=False, can_hls=True, needs_clean_url=False,
                 can_dlna_hls_vod=False, requires_segment_ranges=False,
                 hls_mime_type=None,
                 supported_codecs=None, model="", profile=None, watch_policy=None):
        if profile is None and model:
            from .profile import DeviceProfileRegistry
            profile = DeviceProfileRegistry.resolve(model=model)

        self.profile = profile
        self.can_dash = can_dash
        self.can_hls = can_hls
        self.needs_clean_url = needs_clean_url or (profile.needs_clean_url if profile else False)
        self.can_dlna_hls_vod = can_dlna_hls_vod or (getattr(profile, "can_dlna_hls_vod", False) if profile else False)
        self.requires_segment_ranges = requires_segment_ranges or (getattr(profile, "requires_segment_ranges", False) if profile else False)
        self.hls_mime_type = hls_mime_type or (getattr(profile, "hls_mime_type", "application/vnd.apple.mpegurl") if profile else "application/vnd.apple.mpegurl")
        self.supports_demuxed_ts = profile.supports_demuxed_ts if profile else True
        self.supported_codecs = supported_codecs or (profile.supported_codecs if profile else {"avc", "aac"})
        self.model = model or (profile.name if profile else "")
        self.watch_policy = watch_policy or getattr(profile, "watch_policy", None)


class MediaSession:
    """Encapsulates a running local HTTP media server and its lifecycle."""
    def __init__(self, local_url, mime_type, title, is_vod=False, duration=0.0,
                 meta=None, httpd=None, cleanups=None, extra=None, pipeline=None,
                 watch_policy=None):
        self.local_url = local_url
        self.mime_type = mime_type
        self.title = title
        self.is_vod = is_vod
        self.duration = duration
        self.meta = meta
        self.httpd = httpd
        self.cleanups = cleanups or []
        self.extra = extra or {}
        self.pipeline = pipeline
        self.watch_policy = watch_policy

    def add_cleanup(self, fn):
        """Register an additional cleanup callback."""
        if callable(fn):
            self.cleanups.append(fn)

    def cleanup(self):
        """Clean up background remuxing subprocesses, temp directories, and HTTP servers."""
        if self.pipeline:
            try:
                self.pipeline.close()
            except Exception as e:
                logging.getLogger("slc.session").warning(f"MediaSession pipeline close error: {e}")
        for fn in self.cleanups:
            try:
                fn()
            except Exception as e:
                logging.getLogger("slc.session").warning(f"MediaSession cleanup error: {e}")
        if self.httpd:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
            try:
                self.httpd.server_close()
            except Exception:
                pass
