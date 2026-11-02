"""Device discovery via DLNA/UPnP SSDP and Google Cast mDNS."""

import errno as errno_mod
import html
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from ..config import TOKEN_DIR
from ..utils import _tcp_open, log

_DISC_ERR = {"errno": 0, "name": "", "where": "", "logged": 0.0, "last": ""}


def _disc_note(where, exc):
    err = getattr(exc, "errno", None)
    if not err:
        return
    _DISC_ERR.update(errno=err, name=errno_mod.errorcode.get(err, str(err)), where=where)


def _avtransport_control_url(desc_xml, base_url):
    """Extract the AVTransport <controlURL> from a UPnP device description and resolve it
    against base_url (handles relative paths and absolute-with-host correctly). Returns an
    absolute control URL or None. Shared by SSDP discovery and the direct --tv path."""
    for block in re.findall(r"<service>(.*?)</service>", desc_xml, re.S):
        if "AVTransport" in block:
            m = re.search(r"<controlURL>(.*?)</controlURL>", block, re.S)
            if m:
                ctrl = urllib.parse.urljoin(base_url, m.group(1).strip())
                # pin to the device's own host: a spoofed/hostile description can't redirect our
                # SOAP POSTs at some other LAN service (request-forgery).
                if urllib.parse.urlparse(ctrl).hostname != urllib.parse.urlparse(base_url).hostname:
                    return None
                return ctrl
            break
    return None


def _parse_dlna_device(location):
    """Fetch a UPnP device description and return a device dict if it's an
    AVTransport-capable MediaRenderer; else None."""
    try:
        with urllib.request.urlopen(location, timeout=4) as r:
            xml = r.read().decode("utf-8", "replace")
    except Exception:
        return None
    ctrl = _avtransport_control_url(xml, location)
    if not ctrl:
        return None  # not a renderer we can drive
    name = re.search(r"<friendlyName>(.*?)</friendlyName>", xml, re.S)
    udn = re.search(r"<UDN>(.*?)</UDN>", xml, re.S)
    model = re.search(r"<modelName>(.*?)</modelName>", xml, re.S)
    host = urllib.parse.urlparse(location).hostname
    return {
        "id": (udn.group(1).strip() if udn else host),
        "name": html.unescape(name.group(1).strip()) if name else host,
        "host": host,
        "model": html.unescape(model.group(1).strip()) if model else "",
        "kind": "dlna",
        "control_url": ctrl,
    }


def _primary_multicast_ip():
    """The local IP the OS uses to reach the multicast group: the right NIC,
    found instantly without enumerating adapters."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("239.255.255.250", 1900))
        return s.getsockname()[0]
    except OSError:
        return ""
    finally:
        s.close()


def _ssdp_search(src_ip, timeout):
    """One SSDP M-SEARCH from src_ip ('' = default NIC); return a set of LOCATION URLs."""
    msg = (
        "M-SEARCH * HTTP/1.1\r\n"
        "HOST: 239.255.255.250:1900\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 1\r\n"
        "ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n\r\n"
    ).encode("ascii")
    locs = set()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        if src_ip:
            s.bind((src_ip, 0))
        s.settimeout(0.4)
        s.sendto(msg, ("239.255.255.250", 1900))
        s.sendto(msg, ("239.255.255.250", 1900))   # 2 probes; UDP can drop
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, _addr = s.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            m = re.search(r"LOCATION:\s*(\S+)", data.decode("utf-8", "replace"), re.I)
            if m:
                locs.add(m.group(1).strip())
    except OSError as e:
        _disc_note("ssdp", e)
    finally:
        s.close()
    return locs


def _candidate_source_ips():
    """Fast (no subprocess) list of local IPv4 source addresses to probe, with
    loopback / APIPA / Tailscale-CGNAT filtered out. Returns [''] (default NIC)
    if none survive."""
    ips = set()
    p = _primary_multicast_ip()
    if p:
        ips.add(p)
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    out = []
    for ip in ips:
        if ip.startswith("127.") or ip.startswith("169.254."):
            continue
        if ip.startswith("100."):                      # Tailscale CGNAT 100.64.0.0/10
            try:
                if 64 <= int(ip.split(".")[1]) <= 127:
                    continue
            except (IndexError, ValueError):
                pass
        out.append(ip)
    return out or [""]


def discover_dlna_renderers(timeout=1.8):
    """Fast SSDP discovery of DLNA MediaRenderers: probe ALL real LAN interfaces
    in PARALLEL (one timeout window total, not per-NIC), then fetch device
    descriptions in parallel. Tailscale/VPN/APIPA IPs are filtered out."""
    srcs = _candidate_source_ips()
    locs = set()
    with ThreadPoolExecutor(max_workers=max(2, len(srcs))) as ex:
        for found in ex.map(lambda ip: _ssdp_search(ip, timeout), srcs):
            locs |= found
    if not locs:                      # last resort: OS default interface
        locs = _ssdp_search("", timeout)
    devices, seen = [], set()
    if locs:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for dev in ex.map(_parse_dlna_device, list(locs)):
                if dev and dev["id"] not in seen:
                    seen.add(dev["id"])
                    devices.append(dev)
    devices.sort(key=lambda d: d["name"].lower())
    return devices


def discover_cast_devices(timeout=2.0):
    """mDNS browse for _googlecast._tcp devices. Returns device dicts (kind='cast'); [] if
    zeroconf isn't installed (cast support is optional)."""
    try:
        from zeroconf import ServiceBrowser, Zeroconf
    except Exception:
        return []
    found = {}

    def _txt(props, key):
        v = props.get(key.encode()) if isinstance(props, dict) else None
        if v is None and isinstance(props, dict):
            v = props.get(key)
        return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else (v or "")

    class _Listener:
        def add_service(self, zc, type_, name):
            try:
                info = zc.get_service_info(type_, name, timeout=1500)
            except Exception:
                info = None
            if not info:
                return
            try:
                addrs = info.parsed_addresses()
            except Exception:
                addrs = []
            host = next((a for a in addrs if ":" not in a), addrs[0] if addrs else None)
            if not host:
                return
            props = info.properties or {}
            uid = _txt(props, "id") or name
            found[uid] = {
                "id": "cast:" + uid,
                "name": _txt(props, "fn") or host,
                "host": host,
                "model": _txt(props, "md") or "",
                "kind": "cast",
                "port": info.port or 8009,
                "uuid": _txt(props, "id"),
            }

        def update_service(self, *a):
            pass

        def remove_service(self, *a):
            pass

    try:
        zc = Zeroconf()
    except Exception as e:
        zc = None                      # no multicast socket on this network
        _disc_note("mdns", e)
    if zc is not None:
        try:
            ServiceBrowser(zc, "_googlecast._tcp.local.", _Listener())
            time.sleep(timeout)
        except Exception:
            pass
        finally:
            try:
                zc.close()
            except Exception:
                pass
    return list(found.values())


CAST_HOSTS_FILE = os.path.join(TOKEN_DIR, "cast-hosts.json")
_known_cast_hosts = None


def _cast_hosts():
    """Hosts known to be Cast devices. A TV's Cast port sleeps in standby, so once a host is seen answering
    Cast it's remembered (persisted across restarts) and kept on the Cast path rather than demoted to the
    DLNA player, which can't run the branded receiver."""
    global _known_cast_hosts
    if _known_cast_hosts is None:
        try:
            with open(CAST_HOSTS_FILE, encoding="utf-8") as f:
                _known_cast_hosts = set(json.load(f))
        except Exception:
            _known_cast_hosts = set()
    return _known_cast_hosts


def _remember_cast_host(host):
    hosts = _cast_hosts()
    if host and host not in hosts:
        hosts.add(host)
        try:
            os.makedirs(TOKEN_DIR, exist_ok=True)
            with open(CAST_HOSTS_FILE, "w", encoding="utf-8") as f:
                json.dump(sorted(hosts), f)
        except Exception:
            pass


def discover_all_devices():
    """DLNA (SSDP) + Cast (mDNS) renderers, discovered in parallel and merged. One physical device
    can answer on both (an Android TV, a modern TV with Chromecast built-in): each way of reaching
    it is listed as its own entry, the entries of one host share a group, and one of them is marked
    preferred. Cast is preferred: it drives the branded receiver (own title, tolerant playback,
    remote exit) over a plain HLS proxy; SLC_PREFER_DLNA=1 prefers the DLNA (MPEG-TS/SOAP) entry."""
    devs = []
    _DISC_ERR.update(errno=0, name="", where="")
    with ThreadPoolExecutor(max_workers=2) as ex:
        futs = [ex.submit(discover_dlna_renderers), ex.submit(discover_cast_devices)]
        for f in futs:
            try:
                devs += f.result()
            except Exception:
                pass
    prefer_dlna = os.environ.get("SLC_PREFER_DLNA") == "1"
    by_host = {}
    for d in devs:
        if d.get("host"):
            by_host.setdefault(d["host"], {})
            by_host[d["host"]].setdefault(d.get("kind") or "dlna", d)
    for h, ways in by_host.items():
        if "cast" in ways:
            _remember_cast_host(h)
    known = _cast_hosts()
    for h, ways in by_host.items():
        if "cast" not in ways and "dlna" in ways and (h in known or _tcp_open(h, 8009, timeout=1.5)):
            d = ways["dlna"]
            log(f"discover: {d.get('name', h)} is a Cast device too")
            ways["cast"] = {"id": "cast:" + h, "name": d["name"], "host": h, "model": d.get("model", ""),
                            "kind": "cast", "port": 8009}
            _remember_cast_host(h)
    out = [d for d in devs if not d.get("host")]
    for h, ways in by_host.items():
        for kind, d in ways.items():
            d["group"] = h
            d["preferred"] = (kind == ("dlna" if prefer_dlna else "cast")) if len(ways) > 1 else True
            out.append(d)
    out.sort(key=lambda d: (d["name"].lower(), d.get("kind") != ("dlna" if prefer_dlna else "cast")))
    if not out and _DISC_ERR["errno"]:
        _what = f"{_DISC_ERR['name']} ({_DISC_ERR['where']})"
        if _what != _DISC_ERR["last"] or time.monotonic() - _DISC_ERR["logged"] > 600:
            _DISC_ERR.update(last=_what, logged=time.monotonic())
            _hint = (" On macOS this is the Local Network permission: allow the helper's Python under "
                     "System Settings > Privacy & Security > Local Network (a Homebrew Python upgrade "
                     "installs a new binary, which loses it)." if sys.platform == "darwin" else
                     " A firewall or a VPN that owns the LAN route can cause it.")
            log(f"discover: nothing answered, and the LAN sockets failed with {_what}.{_hint}")
    return out


_dev_cache = []
_dev_lock = threading.Lock()
_dev_scanned = False


def _refresh_devices():
    global _dev_cache, _dev_scanned
    devs = discover_all_devices()
    with _dev_lock:
        _dev_cache = devs
        _dev_scanned = True


def cached_devices():
    with _dev_lock:
        if _dev_scanned:
            return list(_dev_cache)
    _refresh_devices()
    with _dev_lock:
        return list(_dev_cache)


def peek_device_by_host(host, kind=""):
    """A discovered device by host WITHOUT triggering a scan (None if unknown). Lets /cast learn
    a target's kind (dlna vs cast) + cast details from the warm cache without blocking. A host
    reachable both ways has an entry per way; `kind` names the one wanted, else the preferred."""
    if not host:
        return None
    with _dev_lock:
        cache = list(_dev_cache) if _dev_scanned else []
    ways = [d for d in cache if d.get("host") == host]
    if kind:
        for d in ways:
            if d.get("kind") == kind:
                return d
    return next((d for d in ways if d.get("preferred")), ways[0] if ways else None)
