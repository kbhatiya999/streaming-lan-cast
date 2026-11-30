"""Shared HTTP fetch engine with resilience, browser headers, retries, and pacing.

Consolidates upstream network fetching across servers and strategies:
- Browser-correct headers (Sec-Fetch-Mode, Sec-Fetch-Site, User-Agent)
- Retries on connection resets and network-level disconnects (e.g. ISP CDN filtering)
- curl_cffi impersonation fallback for 403/410 responses when available
- Redirect tracking and diagnostic logging
- Pacer enforcement: requires an explicit Pacer instance (no default), applies
  playback-window pacing, and restricts NullPacer fetches to <= 1 MB.
- Works with 'requests' (when available) and falls back cleanly to 'urllib.request'
"""

import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, Iterator, Mapping, Optional, Tuple

from ..core.pacer import NullPacer, PacerBase
from ..utils import log

_IMPERSONATE_OWNS = (
    "user-agent",
    "accept",
    "accept-encoding",
    "accept-language",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
)


class FetchError(Exception):
    """Raised when an upstream HTTP request fails fatally."""
    def __init__(self, code: int, reason: str):
        super().__init__(f"HTTP {code}: {reason}")
        self.code = code
        self.reason = reason


class FetchResponse:
    """Standardized response object abstracting requests/urllib responses with pacing."""

    def __init__(
        self,
        status_code: int,
        headers: Mapping[str, str],
        reader,
        closer=None,
        pacer: Optional[PacerBase] = None,
        drip_bps: Optional[float] = None,
        media_t: Optional[float] = None,
    ):
        self.status_code = status_code
        self.headers = headers
        self._reader = reader
        self._closer = closer
        self._pacer = pacer
        self._drip_bps = drip_bps          # the video's bitrate (bits/s), when known
        self._media_t = media_t            # media time of the body's first byte, when known
        self._bytes_read = 0
        self._drip_from = None             # (monotonic, bytes) where the current drip started

    def _pace(self, n: int) -> None:
        """Hold back a chunk only while it lies past the pacer's window: inside the window the body
        streams at full speed (start, seek, catching up); past it, at the video's bitrate x 1.2."""
        if not (self._pacer and self._drip_bps and self._media_t is not None):
            return
        t = self._media_t + (self._bytes_read * 8.0) / self._drip_bps
        if not self._pacer.over_limit(t):
            self._drip_from = None
            return
        rate = self._pacer.drip_rate(self._drip_bps)
        if not rate:
            return
        now = time.monotonic()
        if self._drip_from is None:
            # the chunk that crosses the limit is dripped too (a large chunk must not slip through)
            self._drip_from = (now, self._bytes_read - n)
        t0, b0 = self._drip_from
        due = (self._bytes_read - b0) / rate            # when this many bytes may have arrived
        delay = due - (now - t0)
        if delay > 0:
            time.sleep(min(delay, 5.0))

    def _check_bytes_read(self, n: int):
        self._bytes_read += n
        if self._pacer and getattr(self._pacer, "is_null", False):
            max_b = getattr(self._pacer, "max_bytes", 1048576)
            if max_b > 0 and self._bytes_read > max_b:
                self.close()
                raise FetchError(413, f"NullPacer: body passed the {max_b}-byte limit for non-cast fetches")

    def read(self, n: int = -1) -> bytes:
        if isinstance(self._reader, (bytes, bytearray)):
            data = bytes(self._reader) if n < 0 else bytes(self._reader[:n])
            self._check_bytes_read(len(data))
            return data
        if callable(self._reader):
            data = self._reader(n)
            self._check_bytes_read(len(data))
            return data
        if hasattr(self._reader, "read"):
            data = self._reader.read(n) if n >= 0 else self._reader.read()
            self._check_bytes_read(len(data))
            return data
        return b""

    def iter_content(self, chunk_size: int = 65536) -> Iterator[bytes]:
        def _handle_chunk(chunk: bytes) -> bytes:
            self._check_bytes_read(len(chunk))
            self._pace(len(chunk))
            return chunk

        if hasattr(self._reader, "iter_content"):
            for chunk in self._reader.iter_content(chunk_size=chunk_size):
                if chunk:
                    yield _handle_chunk(chunk)
            return

        if isinstance(self._reader, (bytes, bytearray)):
            # read() ignores n for a bytes body, so the loop below would repeat it forever
            for i in range(0, len(self._reader), chunk_size):
                yield _handle_chunk(bytes(self._reader[i:i + chunk_size]))
            return

        while True:
            chunk = self.read(chunk_size)            # read() already counts the bytes
            if not chunk:
                break
            self._pace(len(chunk))
            yield chunk

    def close(self):
        if callable(self._closer):
            try:
                self._closer()
            except Exception:
                pass
        elif hasattr(self._reader, "close"):
            try:
                self._reader.close()
            except Exception:
                pass


class FetchClient:
    """Resilient HTTP client for fetching manifests, segments, and media streams with pacing."""

    def __init__(
        self,
        pacer: PacerBase,
        default_headers: Optional[Dict[str, str]] = None,
        max_retries: int = 3,
        time_mapper: Optional[Callable[[int], float]] = None,
    ):
        if pacer is None:
            raise TypeError("FetchClient requires an explicit pacer (e.g. Pacer or NullPacer); cannot be None")
        self.pacer = pacer
        self.default_headers = default_headers or {}
        self.max_retries = max_retries
        self.time_mapper = time_mapper

        self._requests_sess = None
        self._cffi_sess = None

        try:
            import requests
            from .browser_session import browser_session
            # the browser's TLS/HTTP2 fingerprint with the browser's headers, not python-requests'
            self._requests_sess = browser_session() or requests.Session()
        except ImportError:
            pass

        try:
            from curl_cffi import requests as cffi_requests
            self._cffi_sess = cffi_requests.Session()
        except Exception:
            pass

    def fetch(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 12.0,
        range_header: Optional[str] = None,
        media_t: Optional[float] = None,
        bitrate_bps: Optional[float] = None,
    ) -> FetchResponse:
        """Executes resilient GET with connection retries, browser fingerprint, and pacing."""
        from ..utils.network import normalize_media_url
        from ..utils.vpn import require_vpn
        url = normalize_media_url(url)
        require_vpn(url, "fetch")          # internet requests only through the VPN

        req_headers = dict(self.default_headers)
        if headers:
            req_headers.update(headers)
        if range_header:
            req_headers["Range"] = range_header

        # Compute media_t from range_header if time_mapper provided and media_t not given
        if media_t is None and range_header and self.time_mapper:
            m = re.search(r"bytes=(\d+)", range_header)
            if m:
                try:
                    media_t = self.time_mapper(int(m.group(1)))
                except Exception:
                    pass

        # Apply pacer
        if media_t is not None:
            self.pacer.admit(media_t, what=url)

        if self._requests_sess is not None:
            resp = self._fetch_requests(url, req_headers, timeout, bitrate_bps=bitrate_bps, media_t=media_t)
        else:
            resp = self._fetch_urllib(url, req_headers, timeout, bitrate_bps=bitrate_bps, media_t=media_t)

        # Enforce NullPacer max_bytes check on declared Content-Length
        if getattr(self.pacer, "is_null", False):
            hdrs = {str(k).lower(): v for k, v in (resp.headers or {}).items()}
            try:
                declared = int(hdrs.get("content-length") or -1)
            except (TypeError, ValueError):
                declared = -1
            max_b = getattr(self.pacer, "max_bytes", 1048576)
            if max_b > 0 and declared > max_b:
                resp.close()
                raise FetchError(
                    413,
                    f"NullPacer: body is {declared} bytes, over the {max_b}-byte limit for non-cast fetches ({hdrs.get('content-type', '?')})"
                )

        return resp

    def fetch_bytes(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 15.0,
        max_bytes: Optional[int] = None,
        media_t: Optional[float] = None,
    ) -> bytes:
        """Fetches and returns the full byte content of a URL with pacing and size limits."""
        if getattr(self.pacer, "is_null", False):
            limit = getattr(self.pacer, "max_bytes", 1048576)
            max_bytes = min(max_bytes or limit, limit)

        resp = self.fetch(url, headers=headers, timeout=timeout, media_t=media_t)
        try:
            if resp.status_code >= 400:
                raise FetchError(resp.status_code, f"Upstream error {resp.status_code}")
            if max_bytes is None:
                return resp.read()
            hdrs = {str(k).lower(): v for k, v in (resp.headers or {}).items()}
            try:
                declared = int(hdrs.get("content-length") or -1)
            except (TypeError, ValueError):
                declared = -1
            if declared > max_bytes:
                raise FetchError(413, f"body is {declared} bytes, over the {max_bytes}-byte limit "
                                      f"({hdrs.get('content-type', '?')})")
            buf = bytearray()
            for chunk in resp.iter_content(65536):
                buf += chunk
                if len(buf) > max_bytes:
                    raise FetchError(413, f"body passed the {max_bytes}-byte limit "
                                          f"({hdrs.get('content-type', '?')})")
            return bytes(buf)
        finally:
            resp.close()

    def _fetch_requests(
        self,
        url: str,
        headers: Dict[str, str],
        timeout: float,
        bitrate_bps: Optional[float] = None,
        media_t: Optional[float] = None,
    ) -> FetchResponse:
        import requests

        last_err = None
        for attempt in range(self.max_retries + 1):
            try:
                r = self._requests_sess.get(url, headers=headers, stream=True, timeout=timeout)
                # Impersonate fallback on 403 / 410 or HTML challenge masquerading as 200 on media URLs
                is_html_on_media = (
                    r.status_code == 200
                    and "text/html" in r.headers.get("Content-Type", "").lower()
                    and any(url.split("?")[0].lower().endswith(ext) for ext in (".mp4", ".m3u8", ".mpd", ".ts", ".m4s", ".webm"))
                )
                if (r.status_code in (403, 410) or is_html_on_media) and self._cffi_sess is not None:
                    log(f"fetch: HTTP {r.status_code} ({r.headers.get('Content-Type')}) from {urllib.parse.urlsplit(url).netloc}; "
                        "retrying with browser fingerprint", logging.DEBUG)
                    r.close()
                    ch = {k: v for k, v in headers.items() if k.lower() not in _IMPERSONATE_OWNS}
                    r = self._cffi_sess.get(url, headers=ch, stream=True, timeout=timeout, impersonate="chrome")

                if getattr(r, "history", None):
                    hops = " -> ".join(f"{h.status_code} {urllib.parse.urlsplit(h.headers.get('Location', '')).netloc}"
                                       for h in r.history)
                    log(f"fetch: redirected {hops} -> {r.status_code}", logging.DEBUG)

                # Return unified FetchResponse with pacer
                it = r.iter_content(chunk_size=65536)

                def reader(n=-1):
                    if n is None or n < 0:
                        return b"".join(it)
                    try:
                        return next(it)
                    except StopIteration:
                        return b""

                return FetchResponse(
                    r.status_code,
                    r.headers,
                    reader,
                    closer=r.close,
                    pacer=self.pacer,
                    drip_bps=bitrate_bps,
                    media_t=media_t,
                )

            except requests.exceptions.ConnectionError as e:
                last_err = e
                if attempt == self.max_retries or isinstance(e, requests.exceptions.ConnectTimeout):
                    break
                backoff = 0.25 * (2 ** attempt)
                log(f"fetch: {urllib.parse.urlsplit(url).netloc} attempt {attempt + 1} connection error; retrying in {backoff:.2f}s", logging.DEBUG)
                time.sleep(backoff)

        raise FetchError(502, f"Connection failed after {self.max_retries} retries: {last_err}")

    def _fetch_urllib(
        self,
        url: str,
        headers: Dict[str, str],
        timeout: float,
        bitrate_bps: Optional[float] = None,
        media_t: Optional[float] = None,
    ) -> FetchResponse:
        req = urllib.request.Request(url, headers=headers)
        last_err = None

        for attempt in range(self.max_retries + 1):
            try:
                r = urllib.request.urlopen(req, timeout=timeout)
                return FetchResponse(
                    r.getcode() or 200,
                    r.headers,
                    r,
                    closer=r.close,
                    pacer=self.pacer,
                    drip_bps=bitrate_bps,
                    media_t=media_t,
                )
            except urllib.error.HTTPError as e:
                # HTTP errors are responses from the server, do not retry blindly
                return FetchResponse(
                    e.code,
                    e.headers,
                    e,
                    closer=e.close,
                    pacer=self.pacer,
                    drip_bps=bitrate_bps,
                    media_t=media_t,
                )
            except (urllib.error.URLError, TimeoutError, ConnectionResetError) as e:
                last_err = e
                if attempt == self.max_retries:
                    break
                backoff = 0.25 * (2 ** attempt)
                time.sleep(backoff)

        raise FetchError(502, f"Urllib connection failed: {last_err}")
