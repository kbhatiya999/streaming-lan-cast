"""HLS AES-128 encryption key caching and proxying."""

import re
import threading
import time
from typing import Dict, Optional
import urllib.parse
import urllib.request


class KeyCache:
    """Thread-safe in-memory cache for AES-128 decryption keys."""

    def __init__(self, ttl: float = 3600.0) -> None:
        self._lock = threading.Lock()
        self._cache: Dict[str, tuple[bytes, float]] = {}
        self.ttl = ttl

    def get(self, url: str) -> Optional[bytes]:
        with self._lock:
            entry = self._cache.get(url)
            if not entry:
                return None
            key_bytes, expire_at = entry
            if time.time() > expire_at:
                del self._cache[url]
                return None
            return key_bytes

    def put(self, url: str, key_bytes: bytes) -> None:
        with self._lock:
            self._cache[url] = (key_bytes, time.time() + self.ttl)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()


def parse_key_tag(tag_line: str) -> Optional[Dict[str, str]]:
    """Parse #EXT-X-KEY tag into attribute map."""
    clean = tag_line.strip()
    if not clean.startswith("#EXT-X-KEY:"):
        return None

    value = clean[len("#EXT-X-KEY:"):]
    attrs: Dict[str, str] = {}
    for match in re.finditer(r'([A-Z0-9-]+)=(?:"([^"]*)"|([^,]*))', value):
        k = match.group(1)
        v = match.group(2) if match.group(2) is not None else match.group(3)
        attrs[k] = (v or "").strip()
    return attrs


def fetch_key(
    key_url: str,
    headers: Optional[Dict[str, str]] = None,
    cache: Optional[KeyCache] = None,
    timeout: float = 6.0,
) -> bytes:
    """Fetch AES-128 encryption key with caching and replay headers."""
    if cache is not None:
        cached = cache.get(key_url)
        if cached is not None:
            return cached

    req_hdrs = dict(headers or {})
    req_hdrs.setdefault("User-Agent", "Mozilla/5.0")
    from ...core.pacer import NullPacer
    from ..fetch import FetchClient
    client = FetchClient(NullPacer(), default_headers=req_hdrs)
    try:
        key_data = client.fetch_bytes(key_url, timeout=timeout, max_bytes=1024)
    except Exception:
        key_data = b""

    if cache is not None and key_data:
        cache.put(key_url, key_data)

    return key_data


def rewrite_key_tag(tag_line: str, base_url: str, proxy_prefix: str = "/p?u=") -> str:
    """Rewrite URI inside #EXT-X-KEY directive to proxy endpoint."""
    clean = tag_line.strip()
    m = re.search(r'URI="([^"]+)"', clean)
    if not m:
        return clean
    au = urllib.parse.urljoin(base_url, m.group(1))
    return clean[:m.start(1)] + proxy_prefix + urllib.parse.quote(au, safe="") + clean[m.end(1):]
