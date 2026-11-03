"""Network utilities: LAN IP resolution, TCP checks, safe URL opening, and URL sanitization."""

import gzip
import os
import re
import socket
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple


def _install_safe_url_opener() -> None:
    """Block dangerous URL protocols (file://, ftp://, etc.)."""
    class _SafeOpener(urllib.request.OpenerDirector):
        def __init__(self):
            super().__init__()
            self.add_handler(urllib.request.HTTPHandler())
            self.add_handler(urllib.request.HTTPSHandler())

        def open(self, fullurl, data=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT):
            u = fullurl.full_url if isinstance(fullurl, urllib.request.Request) else str(fullurl)
            p = urllib.parse.urlsplit(u).scheme.lower()
            if p not in ("http", "https"):
                raise urllib.error.URLError(f"blocked protocol: {p}://")
            return super().open(fullurl, data=data, timeout=timeout)

    urllib.request.install_opener(_SafeOpener())


def lan_ip(target: str = "") -> str:
    """Find our local LAN IP address that routes to target."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((target or "8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _tcp_open(host: str, port: int, timeout: float = 4.0) -> bool:
    """Check if TCP host:port is reachable."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _cf_get(url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 12.0) -> Tuple[int, str]:
    """HTTP GET using urllib with curl_cffi fallback."""
    hdrs = dict(headers or {})
    hdrs.setdefault("User-Agent", "Mozilla/5.0")
    try:
        req = urllib.request.Request(url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            return r.status, body.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        pass

    try:
        from curl_cffi import requests as c_req

        res = c_req.get(url, headers=hdrs, timeout=timeout, impersonate="chrome")
        return res.status_code, res.text
    except Exception:
        return 0, ""


def _headers_list_to_map(headers: Optional[List[str]]) -> Dict[str, str]:
    """Convert ['Name=Val', ...] list into {Name: Val} map."""
    m = {}
    for h in headers or []:
        if "=" in h:
            k, v = h.split("=", 1)
            m[k.strip()] = v.strip()
    return m


def _write_header_config(headers: Optional[List[str]]) -> str:
    """Write streamlink config file containing HTTP headers."""
    if not headers:
        return ""
    try:
        fd, path = tempfile.mkstemp(prefix="slc-hdr-", suffix=".cfg")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for h in headers:
                if "=" in h:
                    k, v = h.split("=", 1)
                    f.write(f"http-header={k.strip()}={v.strip()}\n")
        return path
    except Exception:
        return ""


def _redact_url(url: str) -> str:
    """Redact sensitive query tokens from URL for safe logging."""
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except Exception:
        return url[:60]


def _safe_quality(value: str) -> str:
    """Sanitize quality input string."""
    q = (value or "").strip()
    if re.match(r"^[A-Za-z0-9_+-]+$", q):
        return q
    return "best"


def _ver_at_least(ver, want) -> bool:
    """Compare version tuple e.g. (1, 36)."""
    if not ver:
        return False
    try:
        if isinstance(ver, str):
            parts = tuple(int(x) for x in ver.split(".")[:2])
        elif isinstance(ver, (list, tuple)):
            parts = tuple(int(x) for x in ver[:2])
        else:
            return False
        return parts >= want
    except Exception:
        return False


def find_available_port(host: str = "0.0.0.0", start_port: int = 8088, max_attempts: int = 20) -> int:
    """Find the first available TCP port starting from start_port.

    Tries up to max_attempts sequential ports by probing socket bind with SO_REUSEADDR.
    Raises OSError if no available port is found.
    """
    for offset in range(max_attempts):
        port = start_port + offset
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((host, port))
                return port
        except OSError:
            continue
    raise OSError(f"No available port found in range {start_port}..{start_port + max_attempts - 1} on {host}")

