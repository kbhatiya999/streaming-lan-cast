"""Hardware transport driver for DLNA / UPnP AVTransport renderers."""

import html
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from ..config import (
    _PROXY_STATS,
    _PUSH,
    AVT,
    DLNA_LIVE_CF,
    DLNA_MAX_RETRIES,
    DLNA_VOD_CF,
    DMR_PORT,
    MIME,
)
from ..core.session import MediaSession
from ..core.session_record import OutcomeClassifier, write_session
from ..utils import log


def _parse_time_str(s: str) -> float:
    try:
        parts = s.strip().split(":")
        if len(parts) == 3:
            return float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
        elif len(parts) == 2:
            return float(parts[0]) * 60 + float(parts[1])
        return float(s)
    except Exception:
        return 0.0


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
    # the renderer may show a remembered title for a URL it has seen before (4XVR does), so record
    # exactly what we sent
    log(f"dlna: SetAVTransportURI {url} title={title!r}", logging.DEBUG)
    soap(control_url, "SetAVTransportURI",
         f"<InstanceID>0</InstanceID><CurrentURI>{html.escape(url)}</CurrentURI>"
         f"<CurrentURIMetaData>{html.escape(meta or didl(url, title))}</CurrentURIMetaData>")
    time.sleep(0.8)
    log("Play ...")
    try:
        soap(control_url, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
    except Exception as e:
        log(f"Play got no response ({type(e).__name__}); TV likely auto-plays from SetURI")


def set_next(control_url, url, title, meta=None):
    """Set the Next track URI on the DLNA renderer (SetNextAVTransportURI)."""
    log(f"dlna: SetNextAVTransportURI {url} title={title!r}", logging.DEBUG)
    try:
        soap(control_url, "SetNextAVTransportURI",
             f"<InstanceID>0</InstanceID><NextURI>{html.escape(url)}</NextURI>"
             f"<NextURIMetaData>{html.escape(meta or didl(url, title))}</NextURIMetaData>")
        return True
    except Exception as e:
        log(f"dlna: SetNextAVTransportURI failed ({type(e).__name__}): {e}", logging.DEBUG)
        return False


def next_track(control_url):
    """Skip to next track on DLNA renderer via UPnP Next action."""
    log("dlna: Next track ...", logging.DEBUG)
    try:
        soap(control_url, "Next", "<InstanceID>0</InstanceID>")
        return True
    except Exception as e:
        log(f"dlna: Next action failed ({type(e).__name__}): {e}", logging.DEBUG)
        return False


def prev_track(control_url):
    """Skip to previous track on DLNA renderer via UPnP Previous action."""
    log("dlna: Previous track ...", logging.DEBUG)
    try:
        soap(control_url, "Previous", "<InstanceID>0</InstanceID>")
        return True
    except Exception as e:
        log(f"dlna: Previous action failed ({type(e).__name__}): {e}", logging.DEBUG)
        return False


def transport_state(control_url):
    try:
        resp = soap(control_url, "GetTransportInfo", "<InstanceID>0</InstanceID>")
        m = re.search(r"<CurrentTransportState>(.*?)</CurrentTransportState>", resp)
        return m.group(1) if m else "?"
    except Exception as e:
        return f"err:{e}"


def position_info(control_url):
    """(RelTime, TrackDuration) as the renderer reports them, or None."""
    try:
        resp = soap(control_url, "GetPositionInfo", "<InstanceID>0</InstanceID>")
        rel = re.search(r"<RelTime>(.*?)</RelTime>", resp)
        dur = re.search(r"<TrackDuration>(.*?)</TrackDuration>", resp)
        return (rel.group(1) if rel else "?", dur.group(1) if dur else "?")
    except Exception:
        return None


def track_position_info(control_url):
    """(RelTime, TrackDuration, TrackURI, TrackNum) as the renderer reports them, or None."""
    try:
        resp = soap(control_url, "GetPositionInfo", "<InstanceID>0</InstanceID>")
        rel = re.search(r"<RelTime>(.*?)</RelTime>", resp)
        dur = re.search(r"<TrackDuration>(.*?)</TrackDuration>", resp)
        uri = re.search(r"<TrackURI>(.*?)</TrackURI>", resp)
        trk = re.search(r"<Track>(.*?)</Track>", resp)
        return {
            "rel": rel.group(1) if rel else "?",
            "dur": dur.group(1) if dur else "?",
            "uri": uri.group(1) if uri else "",
            "track": int(trk.group(1)) if trk and trk.group(1).isdigit() else 1,
        }
    except Exception:
        return None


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


def _relocated_control_url(tv, old):
    """A renderer that restarted listens on a new port (4XVR picks one per launch), so a remembered
    control url stops answering. Its SSDP announcement names the new host:port; the control path stays
    the same, so it is moved there. Works even when the new description page doesn't answer. '' if the
    renderer doesn't answer a search."""
    from ..control.discovery import _candidate_source_ips, _ssdp_search
    locs = set()
    for ip in (_candidate_source_ips() or [""]):
        try:
            locs |= _ssdp_search(ip, 2.0)
        except Exception:
            pass
    old_p = urllib.parse.urlsplit(old)
    for loc in sorted(locs):
        p = urllib.parse.urlsplit(loc)
        if p.hostname == tv and p.netloc != old_p.netloc:
            return urllib.parse.urlunsplit((old_p.scheme, p.netloc, old_p.path, old_p.query, ""))
    return ""


class DlnaDriver:
    """Hardware transport adapter for DLNA / UPnP AVTransport renderers."""
    def __init__(self, tv, control_url=""):
        self.tv = tv
        self.control_url = control_url or _dlna_control_for(tv, "")
        if not self.control_url:
            raise RuntimeError(f"dlna: {tv} serves no device description discovery can reach")
        self.current_track = 0
        self.playlist_items = []

    def _track_target(self, session: MediaSession, track_idx: int, item: dict):
        is_hls = getattr(session, "mime_type", "") == "application/vnd.apple.mpegurl" or session.local_url.endswith(".m3u8")
        ext = "live.m3u8" if is_hls else "video.mp4"
        u = f"{self.base_url}/track/{track_idx}/{ext}" if hasattr(self, "base_url") else (item.get("media_url") or item.get("url", ""))
        t = item.get("title", f"Video {track_idx + 1}")
        m = item.get("meta") or (didl_hls(u, t) if is_hls else didl_vod(u, t, "video/mp4"))
        return u, t, m

    def play(self, session: MediaSession, args=None):
        raw_items = getattr(session, "playlist_items", None)
        mode = "playlist"
        if not isinstance(raw_items, list) and args is not None:
            raw_items = getattr(args, "playlist_items", None)
        from ..config import PLAYLIST_FILE
        if os.path.exists(PLAYLIST_FILE):
            try:
                with open(PLAYLIST_FILE, "r", encoding="utf-8") as f:
                    pl_data = json.load(f)
                if not raw_items:
                    raw_items = pl_data.get("items", [])
                mode = pl_data.get("mode", "append")
            except Exception:
                pass
        self.mode = getattr(args, "queue_mode", mode) if args else mode
        self.playlist_items = raw_items if isinstance(raw_items, list) else []
        self.current_track = 0
        p_split = urllib.parse.urlsplit(session.local_url)
        self.base_url = f"{p_split.scheme}://{p_split.netloc}"
        try:
            set_and_play(self.control_url, session.local_url, session.title, meta=session.meta)
            if self.mode != "append" and len(self.playlist_items) > 1:
                u1, t1, m1 = self._track_target(session, 1, self.playlist_items[1])
                set_next(self.control_url, u1, t1, meta=m1)
        except (urllib.error.URLError, ConnectionError) as e:
            # a renderer app that restarted moved to a new port: find it again and retry once
            new = _relocated_control_url(self.tv, self.control_url)
            if not new:
                raise
            log(f"dlna: {self.control_url} refused ({type(e).__name__}); the renderer moved to "
                f"{urllib.parse.urlsplit(new).netloc}, retrying there", logging.WARNING)
            self.control_url = new
            set_and_play(self.control_url, session.local_url, session.title, meta=session.meta)
            if self.mode != "append" and len(self.playlist_items) > 1:
                u1, t1, m1 = self._track_target(session, 1, self.playlist_items[1])
                set_next(self.control_url, u1, t1, meta=m1)
        log(f"dlna: pushed ({'on-demand' if session.is_vod else 'live'}). Ctrl+C stops playback.")
        if args and getattr(args, "start_at", -1) > 0 and session.is_vod:
            sa = float(args.start_at)
            log(f"dlna: scheduling resume seek to {int(sa)}s")
            def _async_resume_seek():
                time.sleep(1.2)
                # A start point past the video's end (a resume point kept for a page whose cast is now a
                # short clip) would land nowhere: check the length the renderer or the strategy knows.
                dur = float(getattr(session, "duration", 0) or 0)
                if dur <= 0:
                    for _ in range(4):
                        pi = position_info(self.control_url)
                        dur = _parse_time_str(pi[1]) if (pi and pi[1]) else 0.0
                        if dur > 0:
                            break
                        time.sleep(1.0)
                if dur > 0 and sa > dur - 30:
                    log(f"dlna: not seeking to {int(sa)}s: the video is only {int(dur)}s long", logging.WARNING)
                    return
                pos = max(0, int(round(sa)))
                hours = pos // 3600
                mins = (pos % 3600) // 60
                secs = pos % 60
                rel_time = f"{hours:02d}:{mins:02d}:{secs:02d}"
                try:
                    soap(
                        self.control_url,
                        "Seek",
                        f"<InstanceID>0</InstanceID><Unit>REL_TIME</Unit><Target>{rel_time}</Target>",
                    )
                    if hasattr(session, "clock") and session.clock is not None:
                        session.clock.seek(sa)
                    log(f"dlna: resume seek to {rel_time} sent")
                except Exception as e:
                    log(f"dlna: resume seek error: {e}")
            threading.Thread(target=_async_resume_seek, daemon=True).start()

    def monitor(self, session: MediaSession):
        played, gone, retries, last = False, 0, 0, None
        pos_at, last_pos, frozen = time.monotonic(), None, 0
        last_pos_log = 0.0
        cur_t = 0.0
        classifier = OutcomeClassifier(is_blind=(session.strategy == "direct-url"))
        last_session_update = 0.0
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
                if st != last:
                    # The renderer's own view of playback: TRANSITIONING that never becomes PLAYING,
                    # or PLAYING -> STOPPED with no Stop sent, places a failure on the TV side.
                    log(f"dlna: renderer state {last or '-'} -> {str(st)[:60]}")
                    last = st
                    if getattr(session, "clock", None) is not None:
                        session.clock.set_playing(st == "PLAYING")   # paused/buffering: the pacer's clock holds
                if st == "PLAYING" and time.monotonic() - pos_at >= 10:
                    pos_at = time.monotonic()
                    pi = position_info(self.control_url)
                    if pi:
                        cur_t = _parse_time_str(pi[0]) + float((getattr(session, "extra", None) or {}).get("t_offset", 0.0) or 0.0)
                        dur_r = _parse_time_str(pi[1]) if pi[1] else 0.0
                        if dur_r > 0:
                            classifier.duration = dur_r + float((getattr(session, "extra", None) or {}).get("t_offset", 0.0) or 0.0)
                        if hasattr(session, "clock") and session.clock is not None:
                            session.clock.report(cur_t, playing=True, duration=dur_r or None)
                        frozen = frozen + 1 if pi[0] == last_pos else 0
                        last_pos = pi[0]
                        if frozen == 0 or time.monotonic() - last_pos_log >= 30:
                            last_pos_log = time.monotonic()
                            log(f"dlna: position {pi[0]} / {pi[1]}"
                                + (f" (unchanged for {frozen * 10}s while PLAYING)" if frozen else ""),
                                logging.WARNING if frozen >= 3 else logging.INFO)
                bytes_s = _PROXY_STATS.get("bytes_served", 0)
                err_str = f"renderer state: {st}" if (st in ("ERROR", "STOPPED") and not played) else ""
                old_res = classifier.current_result
                res, evid, metrics = classifier.update(
                    state="playing" if st == "PLAYING" else ("buffering" if st == "TRANSITIONING" else (st.lower() if st else "")),
                    t=cur_t,
                    bytes_served=bytes_s,
                    error=err_str,
                )
                now_t = time.monotonic()
                if (res != old_res) or (now_t - last_session_update >= 4.0):
                    last_session_update = now_t
                    write_session(result=res, evidence=evid, metrics=metrics)
                if st in active_states:
                    played, gone, retries = True, 0, 0
                    if self.mode != "append" and self.playlist_items and len(self.playlist_items) > self.current_track + 1:
                        tpi = track_position_info(self.control_url)
                        if tpi and tpi.get("uri"):
                            cur_uri = tpi["uri"]
                            nxt_idx = self.current_track + 1
                            nxt_it = self.playlist_items[nxt_idx]
                            nxt_remote = nxt_it.get("media_url") or nxt_it.get("url", "")
                            if f"/track/{nxt_idx}" in cur_uri or (nxt_remote and (nxt_remote in cur_uri or cur_uri.rstrip("/").split("/")[-1] == nxt_remote.rstrip("/").split("/")[-1])):
                                self.current_track = nxt_idx
                                log(f"dlna: renderer transitioned to Track #{self.current_track + 1} '{nxt_it.get('title')}'")
                                write_session(current_track=self.current_track, current_title=nxt_it.get("title"))
                                if len(self.playlist_items) > self.current_track + 1:
                                    aft = self.playlist_items[self.current_track + 1]
                                    aft_u, aft_t, m_aft = self._track_target(session, self.current_track + 1, aft)
                                    set_next(self.control_url, aft_u, aft_t, meta=m_aft)
                elif played:
                    gone += 1
                    if gone >= patience:
                        if st in ("STOPPED", "NO_MEDIA", "NO_MEDIA_PRESENT"):
                            if self.mode != "append" and self.playlist_items and len(self.playlist_items) > self.current_track + 1:
                                self.current_track += 1
                                nxt = self.playlist_items[self.current_track]
                                log(f"dlna: Track completed; auto-advancing to Track #{self.current_track + 1} '{nxt.get('title')}'")
                                nxt_u, nxt_t, m_nxt = self._track_target(session, self.current_track, nxt)
                                set_and_play(self.control_url, nxt_u, nxt_t, meta=m_nxt)
                                write_session(current_track=self.current_track, current_title=nxt_t)
                                if len(self.playlist_items) > self.current_track + 1:
                                    aft = self.playlist_items[self.current_track + 1]
                                    aft_u, aft_t, m_aft = self._track_target(session, self.current_track + 1, aft)
                                    set_next(self.control_url, aft_u, aft_t, meta=m_aft)
                                played = False
                                gone = 0
                                continue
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
        finally:
            res, evid, metrics = classifier.finalize(
                user_stopped=bool(last in ("STOPPED", "NO_MEDIA", "NO_MEDIA_PRESENT")),
                stopped_after_playing=classifier.was_playing,
            )
            write_session(result=res, evidence=evid, metrics=metrics)
