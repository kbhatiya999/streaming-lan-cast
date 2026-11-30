"""Media session and device capability models for the Unified Media Engine."""

import logging


class DeviceCaps:
    """Receiver hardware and demuxer capabilities for media format negotiation."""
    def __init__(self, can_dash=None, can_hls=None, needs_clean_url=False,
                 hls_vod=False, hls_fmp4=None, direct_url=None,
                 file_fmp4=None, range_slice_bytes=None, requires_segment_ranges=False,
                 hls_mime_type=None,
                 vcodecs=None, acodecs=None, model="", profile=None, watch_policy=None, transport=""):
        if profile is None and model:
            from .profile import DeviceProfileRegistry
            profile = DeviceProfileRegistry.resolve(model=model)

        self.profile = profile
        self.can_dash = can_dash if can_dash is not None else (getattr(profile, "can_dash", False) if profile else False)
        self.can_hls = can_hls if can_hls is not None else (getattr(profile, "can_hls", True) if profile else True)
        self.needs_clean_url = needs_clean_url or (profile.needs_clean_url if profile else False)
        self.hls_vod = hls_vod or (getattr(profile, "hls_vod", False) if profile else False)
        self.hls_fmp4 = hls_fmp4 if hls_fmp4 is not None else (getattr(profile, "hls_fmp4", False) if profile else False)
        self.direct_url = direct_url if direct_url is not None else (getattr(profile, "direct_url", True) if profile else True)
        self.file_fmp4 = file_fmp4 if file_fmp4 is not None else (getattr(profile, "file_fmp4", True) if profile else True)
        self.range_slice_bytes = range_slice_bytes if range_slice_bytes is not None else (getattr(profile, "range_slice_bytes", 1048576) if profile else 1048576)
        self.requires_segment_ranges = requires_segment_ranges or (getattr(profile, "requires_segment_ranges", False) if profile else False)
        self.hls_mime_type = hls_mime_type or (getattr(profile, "hls_mime_type", "application/vnd.apple.mpegurl") if profile else "application/vnd.apple.mpegurl")
        self.hls_separate_audio = profile.hls_separate_audio if profile else True
        self.hls_prefer_ts = bool(getattr(profile, "hls_prefer_ts", False)) if profile else False
        self.vcodecs = set(vcodecs or (profile.vcodecs if profile else {"avc"}))
        self.acodecs = set(acodecs or (profile.acodecs if profile else {"aac"}))
        self.max_height = getattr(profile, "max_height", 0) if profile else 0
        self.transport = transport        # "cast" | "dlna" | "" (unknown): some strategies serve only one
        self.model = model or (profile.name if profile else "")
        self.watch_policy = watch_policy or getattr(profile, "watch_policy", None)


class MediaSession:
    """Encapsulates a running local HTTP media server and its lifecycle."""
    def __init__(self, local_url, mime_type, title, is_vod=False, duration=0.0,
                 meta=None, httpd=None, cleanups=None, extra=None, pipeline=None,
                 watch_policy=None, strategy=""):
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
        self.strategy = strategy          # delivery the adapter chose ("proxied-hls", "stitched-mp4", ...)
        self.rendition = ""               # what is cast, for the session record ("720p H.264 TS")
        self.forced = False               # an explicit quality the device profile says it can't play
        self.clock = None
        self.pacer = None

    def add_cleanup(self, fn):
        """Register an additional cleanup callback."""
        if callable(fn):
            self.cleanups.append(fn)

    def cleanup(self):
        """Clean up background remuxing subprocesses, temp directories, and HTTP servers."""
        if self.pacer and hasattr(self.pacer, "summary") and not getattr(self.pacer, "is_null", False):
            try:
                from ..utils import log
                log(self.pacer.summary(), logging.INFO)
            except Exception:
                pass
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
