"""In-memory thread-safe SegmentCache with single-flight deduplication and read-ahead.

Eliminates redundant upstream downloads when renderers (like 4XVR on Oculus Quest)
request media segments in 1 MiB HTTP Range slices.
"""

from collections import OrderedDict
import logging
import threading
from typing import Callable, Dict, Optional, Tuple

from ..utils import log


class SegmentCache:
    """Thread-safe bounded in-memory cache for media segments."""

    def __init__(self, max_segments: int = 8):
        self.max_segments = max(2, max_segments)
        self._cache: OrderedDict[str, bytes] = OrderedDict()
        self._in_flight: Dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0

    def get(self, url: str) -> Optional[bytes]:
        """Returns cached segment data if present, updating LRU order."""
        with self._lock:
            if url in self._cache:
                self._hits += 1
                self._cache.move_to_end(url)
                return self._cache[url]
            return None

    def put(self, url: str, data: bytes):
        """Stores segment data in cache, evicting oldest if capacity exceeded."""
        with self._lock:
            if url in self._cache:
                self._cache.move_to_end(url)
                self._cache[url] = data
                return

            while len(self._cache) >= self.max_segments:
                evicted_url, _ = self._cache.popitem(last=False)
                log(f"segment_cache: evicted LRU segment {evicted_url.rsplit('/', 1)[-1]}", logging.DEBUG)

            self._cache[url] = data

    def get_or_fetch(self, url: str, fetch_fn: Callable[[str], bytes]) -> bytes:
        """Retrieves segment from cache or fetches it once with single-flight deduplication."""
        event_to_wait = None

        with self._lock:
            if url in self._cache:
                self._hits += 1
                self._cache.move_to_end(url)
                return self._cache[url]

            if url in self._in_flight:
                # Another thread is already downloading this segment: wait for it
                event_to_wait = self._in_flight[url]
            else:
                # We become the designated downloader (true upstream miss)
                self._misses += 1
                event = threading.Event()
                self._in_flight[url] = event

        if event_to_wait is not None:
            # Wait for downloader thread to complete
            event_to_wait.wait(timeout=25.0)
            with self._lock:
                if url in self._cache:
                    self._hits += 1
                    return self._cache[url]
                # If downloader failed, fall through to retry
                if url not in self._in_flight:
                    self._misses += 1
                    event = threading.Event()
                    self._in_flight[url] = event

        # Download segment
        try:
            data = fetch_fn(url)
            self.put(url, data)
            return data
        finally:
            with self._lock:
                ev = self._in_flight.pop(url, None)
                if ev is not None:
                    ev.set()

    def get_slice(
        self,
        url: str,
        start: Optional[int],
        end: Optional[int],
        fetch_fn: Callable[[str], bytes],
    ) -> Tuple[bytes, int]:
        """Returns a byte slice [start:end + 1] and the total segment size."""
        data = self.get_or_fetch(url, fetch_fn)
        total_len = len(data)

        if start is None and end is None:
            return data, total_len

        s = 0 if start is None else max(0, start)
        e = (total_len - 1) if end is None else min(end, total_len - 1)

        if s >= total_len or s > e:
            return b"", total_len

        return data[s : e + 1], total_len

    def prefetch(self, url: str, fetch_fn: Callable[[str], bytes], pacer: Optional[Any] = None, media_t: Optional[float] = None):
        """Asynchronously prefetches a future segment in a background thread."""
        if pacer is not None and media_t is not None:
            if hasattr(pacer, "admit") and pacer.admit(media_t, sleep=False) > 0:
                return

        with self._lock:
            if url in self._cache or url in self._in_flight:
                return

        def _worker():
            try:
                self.get_or_fetch(url, fetch_fn)
            except Exception as e:
                log(f"segment_cache: prefetch error for {url.rsplit('/', 1)[-1]}: {e}", logging.DEBUG)

        t = threading.Thread(target=_worker, name=f"prefetch-{url.rsplit('/', 1)[-1][:20]}", daemon=True)
        t.start()

    def clear(self):
        """Clears all cached segments and in-flight states."""
        with self._lock:
            self._cache.clear()
            self._in_flight.clear()

    def stats(self) -> dict:
        """Returns performance statistics."""
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "cached_segments": len(self._cache),
                "in_flight": len(self._in_flight),
                "max_segments": self.max_segments,
            }
