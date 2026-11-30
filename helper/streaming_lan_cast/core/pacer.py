"""Playback clock and request pacer to enforce playback-rate downloads.

Prevents unbounded read-ahead by regulating network fetch timing based on renderer
reported position and a maximum buffer ceiling (default 180 s, the owner's choice).

Components:
- PlaybackClock: Tracks renderer position via DLNA/Cast reports with wall-clock extrapolation.
- Pacer: Regulates network requests within max_ahead_s window, enforces drip rate while ahead,
         and provides stop-summary metrics.
- NullPacer: Permits unpaced access strictly capped at 1 MB per response body for hermetic
             tests and non-media metadata (playlists, keys, probe, options).
"""

import logging
import threading
import time
from typing import Optional

def log(*a, **kw):
    # imported on use: utils imports core (process -> core.platform), so a top-level import is circular
    from ..utils import log as _log
    return _log(*a, **kw)


def _short(what: str) -> str:
    """A log label for a request: the last part of a URL's path, never its signed query."""
    if not what or "://" not in what:
        return what
    path = what.split("?", 1)[0].rstrip("/")
    return ".../" + path.rsplit("/", 1)[-1][:60]


class PacerBase:
    """Abstract base for pacing clients."""
    is_null: bool = False
    max_bytes: Optional[int] = None

    def admit(self, media_t: Optional[float] = None, what: str = "", sleep: bool = True) -> float:
        raise NotImplementedError

    def drip_rate(self, bitrate_bps: Optional[float] = None) -> Optional[float]:
        raise NotImplementedError

    def over_limit(self, media_t: Optional[float]) -> bool:
        return False

    def would_wait(self, media_t: Optional[float]) -> bool:
        return False

    def allow(self, t0: float, t1: float, ttl: float = 60.0) -> None:
        return None

    def summary(self) -> str:
        raise NotImplementedError


class PlaybackClock:
    """The renderer's playback position, for the pacer.

    Drivers report the position (DLNA RelTime, Cast current_time), whether the renderer is playing,
    and the duration when the renderer knows it. Between reports the position advances only while
    the renderer is playing, and for at most STALE_S after the last report: a renderer that stops
    reporting (paused, buffering, a slow poll) must not let the window grow without bound. Before
    the first report the clock runs from the start (or seek) offset by wall clock.
    """

    STALE_S = 45.0          # the DLNA poll can be ~30 s apart; beyond this the position holds

    def __init__(self, start_offset: float = 0.0):
        self._start_offset = max(0.0, float(start_offset))
        self._start_mono = time.monotonic()
        self._last_pos = self._start_offset
        self._last_at = self._start_mono
        self._has_reported = False
        self._playing = True
        self.duration = 0.0
        self._lock = threading.Lock()

    def report(self, pos_s: float, at: Optional[float] = None, playing: Optional[bool] = None,
               duration: Optional[float] = None) -> None:
        """Record the renderer's position (and, when known, its play state and the duration)."""
        with self._lock:
            self._last_pos = max(0.0, float(pos_s))
            self._last_at = float(at) if at is not None else time.monotonic()
            self._has_reported = True
            if playing is not None:
                self._playing = bool(playing)
            if duration and duration > 0:
                self.duration = float(duration)

    def set_playing(self, playing: bool) -> None:
        """The renderer started or stopped playing (pause, buffering): fold the time played so far
        into the position, then advance (or not) from now."""
        now = time.monotonic()
        with self._lock:
            if self._has_reported and self._playing:
                self._last_pos += min(max(0.0, now - self._last_at), self.STALE_S)
            elif not self._has_reported and self._playing:
                self._last_pos = self._start_offset + (now - self._start_mono)
                self._has_reported = True
            self._last_at = now
            self._playing = bool(playing)

    def seek(self, pos_s: float) -> None:
        """A seek: the position jumps, and the window moves with it."""
        now = time.monotonic()
        with self._lock:
            self._last_pos = max(0.0, float(pos_s))
            self._last_at = now
            self._start_offset = self._last_pos
            self._start_mono = now
            self._has_reported = True

    def position(self) -> float:
        """The estimated playback position in seconds."""
        now = time.monotonic()
        with self._lock:
            if not self._has_reported:
                return max(0.0, self._start_offset + (now - self._start_mono))
            if not self._playing:
                return self._last_pos
            return max(0.0, self._last_pos + min(max(0.0, now - self._last_at), self.STALE_S))


class Pacer(PacerBase):
    """Regulates network fetching rate to look like a real player.

    Media inside the window (up to max_ahead_s past the playback position, default 180 s) is fetched
    at full speed. A request past it waits (at most MAX_WAIT_S per request); a byte stream that runs
    past it is dripped at the video's bitrate x 1.2 (see FetchResponse), so the renderer sees a slow
    network, never a stall.
    """

    MAX_WAIT_S = 8.0

    def __init__(self, clock: PlaybackClock, max_ahead_s: float = 180.0):
        self.clock = clock
        self.max_ahead_s = max(1.0, float(max_ahead_s))
        self.hold_backs = 0
        self.longest_hold = 0.0
        self.peak_ahead = 0.0
        self._allow = []                  # [(t0, t1, expires)]: short reads a player makes far ahead
        self._lock = threading.Lock()

    def allow(self, t0: float, t1: float, ttl: float = 60.0) -> None:
        """Let media between t0 and t1 through for ttl seconds: a small, bounded read a player makes far
        from the playhead (reading the end of a file to learn its length). Not for streams: a seek moves
        the clock instead (PlaybackClock.seek)."""
        with self._lock:
            now = time.monotonic()
            self._allow = [a for a in self._allow if a[2] > now] + [(float(t0), float(t1), now + ttl)]
        log(f"pacer: allowing a short read at {t0:.0f}-{t1:.0f}s for {ttl:.0f}s", logging.DEBUG)

    def _allowed(self, media_t: float) -> bool:
        now = time.monotonic()
        with self._lock:
            return any(a[0] <= media_t <= a[1] and a[2] > now for a in self._allow)

    def ahead_by(self, media_t: float) -> float:
        """Seconds media_t lies past the playback position (negative = behind)."""
        return float(media_t) - self.clock.position()

    def over_limit(self, media_t: Optional[float]) -> bool:
        """True when media_t is past the window: the bytes for it should be dripped."""
        if media_t is None or self._allowed(media_t):
            return False
        ahead = self.ahead_by(media_t)
        with self._lock:
            if ahead > self.peak_ahead:
                self.peak_ahead = ahead
        return ahead > self.max_ahead_s

    def would_wait(self, media_t: Optional[float]) -> bool:
        """A check with no side effects (no count, no log, no sleep)."""
        return media_t is not None and not self._allowed(media_t) and self.ahead_by(media_t) > self.max_ahead_s

    def admit(self, media_t: Optional[float] = None, what: str = "", sleep: bool = True) -> float:
        """Determine wait time before fetching media at media_t seconds.

        Returns wait duration in seconds (0.0 = fetch immediately).
        If sleep=True and wait > 0, sleeps for that duration before returning.
        """
        if media_t is None or self._allowed(media_t):
            return 0.0

        pos = self.clock.position()
        ahead = media_t - pos

        with self._lock:
            if ahead > self.peak_ahead:
                self.peak_ahead = ahead

            if ahead <= self.max_ahead_s:
                return 0.0

            excess = ahead - self.max_ahead_s
            wait_s = min(excess, self.MAX_WAIT_S)
            self.hold_backs += 1
            if wait_s > self.longest_hold:
                self.longest_hold = wait_s

        what = _short(what)
        log(
            f"pacer: {what or 'media'} at {media_t:.1f}s is {ahead:.1f}s ahead of playback ({pos:.1f}s); waiting {wait_s:.1f}s",
            logging.DEBUG,
        )

        if sleep and wait_s > 0:
            time.sleep(wait_s)

        return wait_s

    def drip_rate(self, bitrate_bps: Optional[float] = None) -> Optional[float]:
        """Calculates drip rate in bytes per second while ahead of playhead.

        Returns None if bitrate is unavailable or unpaced. Segments and byte streams
        stream at bitrate * 1.2 to avoid stalls while pacing.
        """
        if not bitrate_bps or bitrate_bps <= 0:
            return None
        return (bitrate_bps / 8.0) * 1.2

    def summary(self) -> str:
        """Summary for the stop log."""
        with self._lock:
            if self.hold_backs == 0:
                return f"pacer: held back 0 times, peak {self.peak_ahead:.1f}s ahead"
            return (
                f"pacer: held back {self.hold_backs} times, longest {self.longest_hold:.1f}s, "
                f"peak {self.peak_ahead:.1f}s ahead"
            )


class NullPacer(PacerBase):
    """Admits everything immediately; strictly caps responses at 1 MB.

    Used only for hermetic unit tests, probe/tune options, and non-media metadata
    fetches outside an active cast session. Refuses response bodies over 1 MB (1,048,576 bytes)
    so it cannot be used as an accidental backdoor for full video downloading.
    """
    is_null: bool = True
    max_bytes: int = 1048576  # 1 MB

    def __init__(self, max_bytes: Optional[int] = None):
        # playlists can pass 1 MB (a long VOD, a DVR window): their readers ask for more, explicitly.
        # max_bytes=0 disables the size limit for streaming proxies.
        if max_bytes is not None:
            self.max_bytes = int(max_bytes)

    def admit(self, media_t: Optional[float] = None, what: str = "", sleep: bool = True) -> float:
        return 0.0

    def drip_rate(self, bitrate_bps: Optional[float] = None) -> Optional[float]:
        return None

    def summary(self) -> str:
        return "pacer: null"
