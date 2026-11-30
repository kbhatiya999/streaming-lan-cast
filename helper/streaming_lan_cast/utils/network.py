"""Network utilities: LAN IP resolution, TCP checks, safe URL opening, and URL sanitization."""

import gzip
import os
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple


def _install_safe_url_opener() -> None:
    """Block dangerous URL protocols (file://, ftp://, etc.) while preserving standard error processing."""
    class _ProtocolFilterHandler(urllib.request.BaseHandler):
        def default_open(self, req):
            scheme = req.type.lower()
            if scheme not in ("http", "https"):
                raise urllib.error.URLError(f"blocked protocol: {scheme}://")
            # every in-process urllib request: internet hosts only through the VPN
            from .vpn import VpnDown, require_vpn
            try:
                require_vpn(req.full_url, "request")
            except VpnDown as e:
                raise urllib.error.URLError(str(e))
            return None

    urllib.request.install_opener(urllib.request.build_opener(_ProtocolFilterHandler()))


def lan_ip(target: str = "") -> str:
    """Find our local LAN IP address that routes to target."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # If no target specified, connect to UPnP multicast address 239.255.255.250
        # which routes via the physical local LAN interface (en0) rather than VPN tunnels
        s.connect((target or "239.255.255.250", 1900 if not target else 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        pass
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
    from .vpn import VpnDown, require_vpn
    try:
        require_vpn(url, "request")      # the curl_cffi fallback below doesn't pass the urllib guard
    except VpnDown:
        return 0, ""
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
    """Redact sensitive query tokens from URL for safe logging. The parameter names stay (values become
    '…'), so the log still shows whether a URL was signed (?hash=…&expires=…) without leaking tokens."""
    if not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
        keys = [kv.split("=", 1)[0] for kv in parts.query.split("&") if kv]
        query = "&".join(f"{k}=…" for k in keys[:8]) + ("&…" if len(keys) > 8 else "")
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))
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


# What the link to the TV carried, segment by segment: (when, bytes, seconds taken, seconds of media).
# Only segments the proxy already held in full are counted, so the source's own pace is out of it.
_LINK = {"samples": [], "lock": threading.Lock()}


def _link_sample(nbytes, secs, dur):
    if nbytes < 131072 or secs <= 0 or not dur or dur <= 0:
        return
    with _LINK["lock"]:
        _LINK["samples"].append((time.monotonic(), nbytes, secs, dur))
        del _LINK["samples"][:-16]


def _sock_unsent(sock):
    """Bytes handed to the kernel that the other end has not yet taken, or None where the system
    cannot say."""
    try:
        if sys.platform.startswith("linux"):
            import fcntl, termios, struct
            buf = fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, b"\0" * 4)
            return struct.unpack("i", buf)[0]
        if sys.platform == "darwin":
            return sock.getsockopt(socket.SOL_SOCKET, 0x1024)      # SO_NWRITE
    except (OSError, ValueError, AttributeError):
        pass
    return None


def _await_drain(sock, timeout=20.0):
    """Wait until the other end has taken everything written to sock, so the time measured is the
    time the bytes took to arrive and not the time the kernel took to accept them."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        left = _sock_unsent(sock)
        if not left:
            return
        time.sleep(0.02)


def normalize_media_url(u: str) -> str:
    """De-obfuscates signed media tokens with scrambled unix timestamp prefixes (e.g. AstalaVR)
    and unescapes HTML entity artifacts."""
    if not u or not isinstance(u, str):
        return u
    clean = u.replace("&amp;", "&").strip()
    now_str = str(int(time.time()))
    now_p2 = now_str[:2]  # Current epoch prefix (e.g. "17")
    now_p3 = now_str[:3]  # Current epoch prefix (e.g. "179")

    def _sub(m):
        prefix, ts, rest = m.group(1), m.group(2), m.group(3)
        if ts.startswith("71") and now_p2 == "17":
            ts = "17" + ts[2:]
        elif ts.startswith("197") and now_p3 == "179":
            ts = "179" + ts[3:]
        return f"{prefix}{ts}{rest}"

    return re.sub(r"([?&]token=)(\d{10})(-[A-Za-z0-9%_\-]+)", _sub, clean, flags=re.I)


def extract_page_media_sources(page_url: str, default_headers: Optional[Dict[str, str]] = None) -> List[str]:
    """Fetch a video's parent HTML page and dynamically discover direct video source URLs (e.g. AstalaVR ladder)."""
    if not page_url or not str(page_url).startswith("http"):
        return []
    hdrs = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    if default_headers:
        for k, v in default_headers.items():
            if k.lower() in ("cookie", "referer", "origin", "user-agent"):
                hdrs[k] = v
    if "Referer" not in hdrs:
        hdrs["Referer"] = page_url

    try:
        req = urllib.request.Request(page_url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            raw = resp.read()
            encoding = resp.headers.get_content_charset() or "utf-8"
            html = raw.decode(encoding, errors="ignore")

        raw_urls = []
        for src in re.findall(r'<(?:source|dl8-source)\s+[^>]*src=[\"\']([^\"\']+)[\"\']', html, re.I):
            raw_urls.append(src)
        for src in re.findall(r'<video\s+[^>]*src=[\"\']([^\"\']+)[\"\']', html, re.I):
            raw_urls.append(src)
        for m in re.findall(r'\"contentUrl\"\s*:\s*\"([^\"]+)\"', html, re.I):
            raw_urls.append(m)

        out = []
        for u in raw_urls:
            u_str = u.replace("\\/", "/").replace('\\"', "").strip()
            if not u_str.startswith("http"):
                u_str = urllib.parse.urljoin(page_url, u_str)
            norm = normalize_media_url(u_str)
            if re.search(r'\.(?:mp4|m3u8|webm|mpd)(?:\?|$)', norm, re.I) and norm not in out:
                out.append(norm)
        return out
    except Exception:
        return []




