"""VPN-only networking: internet traffic leaves through the VPN or not at all.

The owner runs a VPN on this computer. The TV, the Quest and the other renderers are not on it, so:
- every internet request the helper makes must route through the VPN tunnel (checked here, before the
  request), and
- no renderer may be handed an internet URL to fetch itself (direct-url, DASH manifests with origin
  segment URLs, Cast thumbnails): see `vpn_only()` callers.

`vpn_status()` asks the OS which interface carries traffic to a public address (`route -n get` on
macOS, `ip route get` on Linux). A tunnel interface (utun/tun/wg/ppp/ipsec...) means the VPN carries it.
IPv6 is checked too: a v6 route that goes around the tunnel is a leak. Results are cached for a few
seconds, so callers can check before every request.

Two separate switches (owner, 2026-11-18: "if vpn is on it should go through vpn if not on then also
fine; it was about having strategies such that a leak doesn't happen"):
- `vpn_only` (default on): no renderer is ever handed an internet URL to fetch itself (direct-url, origin
  MPDs, Cast card pictures). That is the leak protection, whatever the VPN's state.
- `require_vpn` (default off): refuse every internet request while the VPN isn't carrying traffic (casts
  refused, a cast stopped when the VPN drops). Off: the helper's requests take the computer's route,
  through the VPN when it's up.
Config: `[network] vpn_only` / `[network] require_vpn`. Environment: SLC_REQUIRE_VPN, or SLC_VPN_ONLY
(tests), which sets both when SLC_REQUIRE_VPN is absent.
"""

import ipaddress
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import Tuple

_PROBE_V4 = "1.1.1.1"                       # only routed, never contacted
_PROBE_V6 = "2606:4700:4700::1111"
_TUNNEL = re.compile(r"^(utun|tun|tap|wg|ppp|ipsec|gpd|zt|tailscale|nordlynx|proton|mullvad)", re.I)
_TTL = 3.0

_lock = threading.Lock()
_cache = {"at": 0.0, "ok": True, "detail": ""}
_last_logged = {"ok": None}


class VpnDown(ConnectionError):
    """An internet request was refused because the VPN isn't carrying traffic."""


def vpn_only() -> bool:
    """Whether the VPN-only policy is on (default on)."""
    env = os.environ.get("SLC_VPN_ONLY")
    if env is not None:
        return env.strip().lower() not in ("0", "false", "no", "off")
    try:
        from ..config.loader import get_settings
        return bool(getattr(get_settings().network, "vpn_only", True))
    except Exception:
        return True


def vpn_required() -> bool:
    """Whether internet requests are refused while the VPN is down (default off)."""
    env = os.environ.get("SLC_REQUIRE_VPN")
    if env is None:
        env = os.environ.get("SLC_VPN_ONLY")
    if env is not None:
        return env.strip().lower() not in ("0", "false", "no", "off")
    try:
        from ..config.loader import get_settings
        return bool(getattr(get_settings().network, "require_vpn", False))
    except Exception:
        return False


def _route_iface(dest: str, v6: bool = False) -> str:
    """The interface the OS routes dest through ('' = no route)."""
    try:
        if sys.platform == "darwin":
            cmd = ["route", "-n", "get"] + (["-inet6"] if v6 else []) + [dest]
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=2).stdout
            m = re.search(r"interface:\s*(\S+)", out)
            return m.group(1) if m else ""
        if sys.platform.startswith("linux"):
            out = subprocess.run(["ip", "-6" if v6 else "-4", "route", "get", dest],
                                 capture_output=True, text=True, timeout=2).stdout
            m = re.search(r"\bdev\s+(\S+)", out)
            return m.group(1) if m else ""
    except Exception:
        return ""
    return "?"                                # unknown platform: see _fallback_v4


def _fallback_v4() -> Tuple[bool, str]:
    """No route tool (Windows): the VPN is up when the source address for the internet differs from the
    one used on the LAN (a tunnel gets its own address)."""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect((_PROBE_V4, 80))
        inet = s.getsockname()[0]
        s.close()
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.0.1", 80))
        lan = s.getsockname()[0]
        s.close()
    except OSError as e:
        return False, f"no internet route ({e})"
    return (inet != lan), f"internet source {inet}, LAN source {lan}"


def _check() -> Tuple[bool, str]:
    v4 = _route_iface(_PROBE_V4)
    if v4 == "?":
        return _fallback_v4()
    if not v4:
        return False, "no IPv4 route to the internet"
    if not _TUNNEL.match(v4):
        return False, f"internet traffic goes out {v4}, not through the VPN"
    v6 = _route_iface(_PROBE_V6, v6=True)
    if v6 and v6 != "?" and not _TUNNEL.match(v6):
        return False, f"IPv6 goes out {v6}, around the VPN"
    return True, f"through {v4}" + (f", IPv6 through {v6}" if v6 else ", no IPv6 route")


def vpn_status(fresh: bool = False) -> Tuple[bool, str]:
    """(ok, detail). ok is always True when require_vpn is off; the VPN's real state is still checked
    and logged when it changes, so the log says which route requests take."""
    if not vpn_required():
        up, detail = _vpn_state(fresh)
        return True, ("through the VPN: " if up else "not through the VPN (require_vpn is off): ") + detail
    return _vpn_state(fresh)


def _vpn_state(fresh: bool = False) -> Tuple[bool, str]:
    now = time.monotonic()
    with _lock:
        if not fresh and now - _cache["at"] < _TTL:
            return _cache["ok"], _cache["detail"]
    ok, detail = _check()
    with _lock:
        _cache.update(at=time.monotonic(), ok=ok, detail=detail)
        changed = _last_logged["ok"] is not ok
        _last_logged["ok"] = ok
    if changed:
        from . import log
        if vpn_required():
            log(f"vpn: {'up' if ok else 'DOWN'}: {detail}", logging.INFO if ok else logging.WARNING)
        else:
            log(f"vpn: {'up' if ok else 'off'}: {detail}"
                + ("" if ok else "; requests go out directly (require_vpn is off)"), logging.INFO)
    return ok, detail


def is_local_host(host: str) -> bool:
    """LAN, loopback and link-local destinations never need the VPN (renderers, our own servers)."""
    h = (host or "").strip("[]").lower()
    if not h or h == "localhost" or h.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False                          # a name: an internet host
    return ip.is_private or ip.is_loopback or ip.is_link_local


def require_vpn(url_or_host: str = "", what: str = "") -> None:
    """Raise VpnDown unless the VPN carries internet traffic (only when require_vpn is on). LAN/loopback
    destinations pass."""
    if not vpn_required():
        return
    host = url_or_host
    if "://" in url_or_host:
        host = urllib.parse.urlsplit(url_or_host).hostname or ""
    if host and is_local_host(host):
        return
    ok, detail = vpn_status()
    if not ok:
        raise VpnDown(f"VPN is not carrying traffic ({detail}); refusing {what or host or 'internet access'}")
