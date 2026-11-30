"""A requests-compatible session that looks like the owner's browser on the wire.

The helper fetches media the browser already found (sniffed URL plus the browser's own headers: Cookie,
Referer, User-Agent, sec-ch-ua...). With python-requests, the TLS and HTTP/2 fingerprint says "Python"
while the User-Agent says "Chrome": an easy tell that a tool, not the browser's player, is fetching.
curl_cffi sends a real browser's ClientHello and HTTP/2 settings, so with the browser's own headers the
request matches what the site sees from the page.

The impersonation target follows the sniffed User-Agent (Firefox → firefox, Safari → safari, else
chrome). The browser's headers win over curl_cffi's defaults; only transport headers curl manages
itself are dropped. curl_cffi errors surface as the requests exception types the callers already catch.
Without curl_cffi, `browser_session()` returns None and callers keep python-requests.
"""

import logging

from ..utils import log

_TRANSPORT = ("accept-encoding", "content-length", "host", "connection", "transfer-encoding")
_logged = {"on": False}


def _target(headers):
    ua = ""
    for k, v in (headers or {}).items():
        if k.lower() == "user-agent":
            ua = str(v)
            break
    low = ua.lower()
    if "firefox/" in low:
        return "firefox"
    if "safari/" in low and "chrome/" not in low and "chromium/" not in low:
        return "safari"
    return "chrome"


class _BrowserSession:
    def __init__(self, cr):
        self._cr = cr
        self._s = cr.Session()
        try:
            import requests.exceptions as rex
        except ImportError:
            rex = None
        self._rex = rex

    def get(self, url, headers=None, stream=False, timeout=None, **kw):
        # a placeholder UA ("Mozilla/5.0", set where nothing was sniffed) would replace the real browser
        # UA the impersonation sends; leave that one to curl_cffi
        h = {k: v for k, v in (headers or {}).items()
             if k.lower() not in _TRANSPORT and not (k.lower() == "user-agent" and str(v).strip() == "Mozilla/5.0")}
        target = _target(headers)
        ex = self._cr.exceptions
        try:
            try:
                return self._s.get(url, headers=h, stream=stream, timeout=timeout, impersonate=target, **kw)
            except ex.ImpersonateError:
                return self._s.get(url, headers=h, stream=stream, timeout=timeout, impersonate="chrome", **kw)
        except ex.ConnectTimeout as e:
            raise (self._rex.ConnectTimeout(str(e)) if self._rex else TimeoutError(str(e)))
        except (ex.Timeout,) as e:
            raise (self._rex.ReadTimeout(str(e)) if self._rex else TimeoutError(str(e)))
        except (ex.ConnectionError, ex.DNSError, ex.SSLError) as e:
            raise (self._rex.ConnectionError(str(e)) if self._rex else ConnectionError(str(e)))

    def close(self):
        try:
            self._s.close()
        except Exception:
            pass


def browser_session():
    """A browser-fingerprinted session, or None when curl_cffi isn't installed."""
    try:
        from curl_cffi import requests as cr
    except ImportError:
        return None
    if not _logged["on"]:
        _logged["on"] = True
        log("fetch: media requests use the browser's TLS/HTTP2 fingerprint (curl_cffi)", logging.DEBUG)
    return _BrowserSession(cr)
