"""Hardware transport driver for DLNA / UPnP AVTransport renderers."""

import html
import re
import time
import urllib.parse
import urllib.request

from ..config import (
    _PUSH,
    AVT,
    DLNA_LIVE_CF,
    DLNA_MAX_RETRIES,
    DLNA_VOD_CF,
    DMR_PORT,
    MIME,
)
from ..core.session import MediaSession
from ..utils import log


def soap(control_url, action, inner, retries=3):
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
        f'<u:{action} xmlns:u="{AVT}">{inner}</u:{action}>'
        "</s:Body></s:Envelope>"
    ).encode("utf-8")
    last = None
    for _ in range(retries):
        try:
            req = urllib.request.Request(control_url, data=body, method="POST")
            req.add_header("Content-Type", 'text/xml; charset="utf-8"')
            req.add_header("SOAPAction", f'"{AVT}#{action}"')
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            time.sleep(0.7)
    raise last


def _didl(url, title, upnp_class, protocol_info):
    """Shared DIDL-Lite metadata envelope for SetAVTransportURI (namespaces, item wrapper,
    title + res). Only upnp:class and protocolInfo differ between the live-TS and HLS paths."""
    return (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
        'xmlns:sec="http://www.sec.co.kr/dlna">'
        '<item id="0" parentID="-1" restricted="1">'
        f"<dc:title>{html.escape(title)}</dc:title>"
        f"<upnp:class>{upnp_class}</upnp:class>"
        f'<res protocolInfo="{protocol_info}">{html.escape(url)}</res>'
        "</item></DIDL-Lite>"
    )


def didl(stream_url, title):
    cls = "object.item.videoItem.videoBroadcast"
    proto = f"http-get:*:{MIME}:{DLNA_LIVE_CF}"
    return _didl(stream_url, title, cls, proto)


def didl_vod(stream_url, title, mime):
    proto = f"http-get:*:{mime}:*" if "mpegurl" in mime else f"http-get:*:{mime}:{DLNA_VOD_CF}"
    return _didl(stream_url, title, "object.item.videoItem", proto)


def didl_hls(playlist_url, title, mime="application/vnd.apple.mpegurl"):
    """Construct DIDL metadata for an on-demand HLS playlist to allow native seeking."""
    clean_mime = mime or "application/vnd.apple.mpegurl"
    return _didl(playlist_url, title, "object.item.videoItem", f"http-get:*:{clean_mime}:*")


def set_and_play(control_url, url, title, meta=None):
    log("SetAVTransportURI ...")
    soap(control_url, "SetAVTransportURI",
         f"<InstanceID>0</InstanceID><CurrentURI>{html.escape(url)}</CurrentURI>"
         f"<CurrentURIMetaData>{html.escape(meta or didl(url, title))}</CurrentURIMetaData>")
    time.sleep(0.8)
    log("Play ...")
    try:
        soap(control_url, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
    except Exception as e:
        log(f"Play got no response ({type(e).__name__}); TV likely auto-plays from SetURI")


def transport_state(control_url):
    try:
        resp = soap(control_url, "GetTransportInfo", "<InstanceID>0</InstanceID>")
        m = re.search(r"<CurrentTransportState>(.*?)</CurrentTransportState>", resp)
        return m.group(1) if m else "?"
    except Exception as e:
        return f"err:{e}"


def discover_control_url(tv, port):
    from ..control.discovery import _avtransport_control_url
    base = f"http://{tv}:{port}/dmr"
    with urllib.request.urlopen(base, timeout=5) as r:
        desc = r.read().decode("utf-8", "replace")
    ctrl = _avtransport_control_url(desc, base)
    if not ctrl:
        raise SystemExit("Could not find AVTransport controlURL in the TV's description")
    return ctrl


def _dlna_control_for(tv, given=""):
    """The AVTransport control url of the renderer at tv: the one discovery read off its description
    when the device was listed, else the one an SSDP search turns up for that host now, else the
    description at the port and path Samsung's Tizen sets serve it on. '' when nothing answers. A
    url handed in is taken only when it names that same host."""
    if given and urllib.parse.urlparse(given).hostname == tv:
        return given
    from ..control.discovery import discover_dlna_renderers
    try:
        for d in discover_dlna_renderers(timeout=2.5):
            if d.get("host") == tv and d.get("control_url"):
                return d["control_url"]
    except Exception as e:
        log(f"dlna: discovery failed ({type(e).__name__})")
    try:
        return discover_control_url(tv, DMR_PORT)
    except (Exception, SystemExit) as e:
        log(f"dlna: no device description at {tv}:{DMR_PORT}/dmr ({type(e).__name__})")
    return ""


class DlnaDriver:
    """Hardware transport adapter for DLNA / UPnP AVTransport renderers."""
    def __init__(self, tv, control_url=""):
        self.tv = tv
        self.control_url = control_url or _dlna_control_for(tv, "")
        if not self.control_url:
            raise RuntimeError(f"dlna: {tv} serves no device description discovery can reach")

    def play(self, session: MediaSession):
        set_and_play(self.control_url, session.local_url, session.title, meta=session.meta)
        log(f"dlna: pushed ({'on-demand' if session.is_vod else 'live'}). Ctrl+C stops playback.")

    def monitor(self, session: MediaSession):
        played, gone, retries = False, 0, 0
        policy = getattr(session, "watch_policy", None)
        if policy is not None:
            active_states = policy.active_states
            patience = max(1, int(round(policy.dropout_patience_seconds / 2.0)))
        else:
            active_states = ("PLAYING", "TRANSITIONING") + (("PAUSED_PLAYBACK",) if session.is_vod else ())
            patience = 8 if session.is_vod else 3
        try:
            while True:
                time.sleep(2)
                st = transport_state(self.control_url)
                if st in active_states:
                    played, gone, retries = True, 0, 0
                elif played:
                    gone += 1
                    if gone >= patience:
                        if st in ("STOPPED", "NO_MEDIA", "NO_MEDIA_PRESENT"):
                            el = time.monotonic() - _PUSH["since"] if _PUSH["since"] else 0.0
                            log("TV stopped externally; shutting down proxy"
                                + (f" (it took {_PUSH['sent'] // 1024}KB in {el:.0f}s; the source had delivered "
                                   f"{_PUSH['media']:.0f}s of media; {_PUSH['queued'] // 1024}KB were waiting)"
                                   if _PUSH["since"] else ""))
                            break
                        if retries >= DLNA_MAX_RETRIES:
                            log(f"DLNA: renderer unreachable after {DLNA_MAX_RETRIES} retries; shutting down")
                            break
                        retries += 1
                        gone = 0
                        log(f"DLNA: renderer unreachable, state {st[:60]} (re-push retry {retries}/{DLNA_MAX_RETRIES})")
                        try:
                            self.play(session)
                        except Exception:
                            pass
        except KeyboardInterrupt:
            try:
                soap(self.control_url, "Stop", "<InstanceID>0</InstanceID>")
            except Exception:
                pass
