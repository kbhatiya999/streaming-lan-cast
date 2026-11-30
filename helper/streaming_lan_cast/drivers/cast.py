"""Hardware transport adapter for Google Cast devices (pychromecast / CAF Receiver)."""

import json
import logging
import os
import re
import time
import urllib.parse
from uuid import UUID

from ..config import PROXY_CTL_FILE, _PROXY_STATS, _SEG_SERVED
from ..core.session import MediaSession
from ..core.session_record import OutcomeClassifier, write_session
from ..utils import (
    _empty_cast_state,
    _safe_unlink,
    _tcp_open,
    clear_cast_state,
    lan_ip,
    load_cast_state,
    log,
    save_cast_state,
)

def _cast_connect(host, port, uuid, model, name, timeout=15):
    """Connect to a Cast device by host (no rediscovery needed) and wait for it to be ready."""
    import pychromecast
    from uuid import UUID
    u = None
    if uuid:
        try:
            u = UUID(uuid)
        except (ValueError, AttributeError, TypeError):
            u = None
    cc = pychromecast.get_chromecast_from_host(
        (host, int(port or 8009), u, model or None, name or None), timeout=timeout)
    cc.wait(timeout=timeout)
    return cc


# The Cast receiver app id: our branded receiver by default, overridable via SLC_CAST_APP_ID (e.g.
# CC1AD845 for Google's Default Media Receiver). Quitting it returns the device to its home screen,
# BUT calling quit on a device that's already idle spuriously RELAUNCHES it (showing the receiver
# splash), so every quit below is guarded by checking this is still the running app.
_CAST_RECEIVER_APP = os.environ.get("SLC_CAST_APP_ID", "C4B6F8FF")


def cast_quit(host, port, uuid, model, name):
    """Stop playback on a cast device (back to home). Only quits if OUR media receiver is still
    the running app. Quitting an already-idle device just relaunches its splash screen."""
    try:
        cc = _cast_connect(host, port, uuid, model, name, timeout=8)
        if getattr(cc, "app_id", None) == _CAST_RECEIVER_APP:
            cc.quit_app()
            time.sleep(0.5)
        cc.disconnect()
    except Exception as e:
        log(f"cast quit failed: {type(e).__name__}: {str(e)[:80]}")





def _cast_card(page_url, title, thumb=""):
    from ..servers.hls_proxy import _cf_get
    from ..control.server import stream_meta
    sub, img = "", thumb if thumb.startswith(("http://", "https://")) else ""
    try:
        host = urllib.parse.urlsplit(page_url or "").netloc.lower()
    except ValueError:
        host = ""
    m = re.match(r"https?://(?:www\.)?kick\.com/([A-Za-z0-9_.-]+)/?$", page_url or "")
    if m:
        try:
            st, body = _cf_get(f"https://kick.com/api/v2/channels/{m.group(1)}")
            j = json.loads(body) if st == 200 else {}
            ls, user = j.get("livestream") or {}, j.get("user") or {}
            title = ls.get("session_title") or title
            cat = ((ls.get("categories") or [{}])[0] or {}).get("name") or ""
            sub = " · ".join(x for x in (user.get("username") or m.group(1), cat) if x)
            img = user.get("profile_pic") or img
        except Exception:
            pass
    elif "youtube.com" in host or "youtu.be" in host:
        vid = re.search(r"(?:v=|youtu\.be/|/live/|/shorts/)([A-Za-z0-9_-]{11})", page_url or "")
        if vid:
            img = f"https://i.ytimg.com/vi/{vid.group(1)}/hqdefault.jpg"
        try:
            meta = stream_meta(page_url)
            title, sub = meta.get("title") or title, meta.get("author") or ""
        except Exception:
            pass
    else:
        sub = host.replace("www.", "")
    card = {"metadataType": 0, "title": (title or "")[:120]}
    if sub:
        card["subtitle"] = sub[:120]
    if img:
        from ..utils.vpn import vpn_only
        if vpn_only():
            # the TV would fetch the picture from the internet itself, outside the VPN
            log("cast: card picture left out (vpn_only: the TV isn't on the VPN)", logging.DEBUG)
        else:
            card["images"] = [{"url": img}]
    return card




class CastDriver:
    """Hardware transport adapter for Google Cast devices (pychromecast / CAF Receiver)."""
    def __init__(self, tv, port=8009, uuid="", model="", name=""):
        self.tv = tv
        self.port = port or 8009
        self.uuid = uuid or ""
        self.model = model or ""
        self.name = name or tv
        self.cc = None
        self.mc = None
        self.slc = None

    def connect(self, timeout=15):
        if not _tcp_open(self.tv, self.port):
            raise RuntimeError(f"cast: {self.tv}:{self.port} not reachable. Is the TV on (not in standby)?")
        self.cc = _cast_connect(self.tv, self.port, self.uuid, self.model, self.name, timeout=timeout)
        from pychromecast.controllers import BaseController

        class _SlcChannel(BaseController):
            """Private receiver channel: sends play/stop, receives {type:'status'} pushes."""
            def __init__(self):
                super().__init__("urn:x-cast:slc")
                self.last = {}
                self.last_at = 0.0

            def receive_message(self, _message, data):
                if isinstance(data, dict) and data.get("type") == "status":
                    self.last = data
                    self.last_at = time.time()
                    return True
                if isinstance(data, dict) and data.get("type") == "tjump":
                    log(f"cast: playhead jumped back {data.get('from')}s -> {data.get('to')}s")
                    return True
                return False

        self.slc = _SlcChannel()
        try:
            self.cc.register_handler(self.slc)
        except AttributeError:
            self.cc.socket_client.register_handler(self.slc)
        self.mc = self.cc.media_controller

    def launch_app(self):
        # The first launch right after a Stop is often dropped (the device is still tearing the old
        # receiver down; it reports standby), so a launch that hasn't taken is asked for again.
        for attempt in (1, 2):
            if getattr(self.cc, "app_id", None) == _CAST_RECEIVER_APP:
                break
            log(f"cast: launching receiver app (attempt {attempt}; running now: "
                f"{getattr(self.cc, 'app_id', None)}, standby={getattr(getattr(self.cc, 'status', None), 'is_stand_by', None)})")
            try:
                self.cc.start_app(_CAST_RECEIVER_APP)
            except Exception as e:
                log(f"cast: start_app slow ({type(e).__name__}); waiting for receiver to foreground")
            for _ in range(20 if attempt == 1 else 40):
                if getattr(self.cc, "app_id", None) == _CAST_RECEIVER_APP:
                    break
                time.sleep(0.5)
            if getattr(self.cc, "app_id", None) != _CAST_RECEIVER_APP and attempt == 1:
                log("cast: receiver app didn't come up in 10s; asking again", logging.WARNING)
        if getattr(self.cc, "app_id", None) != _CAST_RECEIVER_APP:
            raise RuntimeError("cast: receiver app did not launch")
        if not self._media_channel_up():
            log("cast: the receiver is up but has not announced its media channel; sending the load anyway")

    def _media_channel_up(self, timeout=20.0):
        """Wait for the receiver in the foreground to announce its media channel. The library sends
        a load through that channel, and when the device has not listed it yet the library launches
        the default media receiver in our receiver's place instead, which ends the cast at once. A
        device that is slow to bring the receiver up lists the app before its channels."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                up = self.mc.is_active
                if up() if callable(up) else up:
                    return True
            except Exception:
                pass
            time.sleep(0.25)
        return False

    def play(self, session: MediaSession, args=None):
        self.launch_app()
        page_url = getattr(args, "url", "") or ""
        source_url = getattr(args, "media_url", "") or page_url
        title = session.title or "Streaming LAN Cast"

        card = None
        if args and getattr(args, "meta", False):
            card = _cast_card(page_url or source_url, title, getattr(args, "thumb", ""))
            if card:
                log(f"cast: card: {card.get('title', '')[:60]!r}"
                    + (f" / {card['subtitle'][:40]}" if card.get("subtitle") else "")
                    + (" with image" if card.get("images") else ""))

        stream_type = "BUFFERED" if session.is_vod else "LIVE"
        guard_load = not getattr(args, "others", False) if args else True
        url = session.local_url
        if guard_load and "guard=1" not in url:
            url += ("&" if "?" in url else "?") + "guard=1"

        open_kw = {}
        sa = getattr(args, "start_at", -1) if args else -1
        if sa >= 0 and stream_type == "BUFFERED":
            open_kw["current_time"] = max(0.0, float(sa))
            if hasattr(session, "clock") and session.clock is not None:
                session.clock.seek(float(sa))
            log(f"cast: opening at t={int(sa)}s")

        kw = dict(open_kw)
        if card:
            kw.setdefault("metadata", card)
            kw["title"] = card["title"]
        else:
            kw["title"] = "Streaming LAN Cast"

        log(f"cast: LOAD -> {url} ({session.mime_type}, {stream_type}) to {self.name}")
        self.mc.play_media(url, session.mime_type, stream_type=stream_type, **kw)
        try:
            self.mc.block_until_active(timeout=10)
        except Exception:
            pass
        log("cast: LOAD sent (native Shaka player, tolerant config)")

    def monitor(self, session: MediaSession, args=None):
        POLL = 1.5
        played = False
        lost_at = 0.0
        lost_log_at = 0.0
        relaunches = 0
        RECONNECT_FOR = 90
        last_stalls = 0
        stall_times = []
        link_told = False
        MAX_RELAUNCHES = 2
        ended_idle_since = 0.0
        tele = 0
        last_stalls = 0
        last_err = None
        load_attempts = 1
        last_load_at = time.monotonic()
        last_progress_at = last_load_at
        deepest_buf = -1.0
        gave_up = False
        mid_reloads = 0
        MAX_MID_RELOADS = 3
        playing_since = 0.0
        err_changed_at = 0.0
        seen_t = (0.0, "")
        seen_bk = 0.0
        _safe_unlink(PROXY_CTL_FILE)
        _ctl_seen = 0.0
        MAX_LOAD_ATTEMPTS = 3
        LOAD_RETRY_AFTER = 35
        LOAD_STUCK_AFTER = 15

        page_url = getattr(args, "url", "") or ""
        source_url = getattr(args, "media_url", "") or page_url
        title = session.title or "Streaming LAN Cast"
        guard_load = not getattr(args, "others", False) if args else True
        card = None
        if args and getattr(args, "meta", False):
            card = _cast_card(page_url or source_url, title, getattr(args, "thumb", ""))

        def _play(url, ct, **kw):
            if card:
                kw.setdefault("metadata", card)
                kw["title"] = card["title"]
            else:
                kw["title"] = "Streaming LAN Cast"
            if guard_load and "guard=1" not in url:
                url += ("&" if "?" in url else "?") + "guard=1"
            self.mc.play_media(url, ct, **kw)

        extra = session.extra or {}
        yt_ff = extra.get("yt_ff")
        yt_dl = extra.get("yt_dl")
        yt_dir = extra.get("yt_dir")
        yt_fname = extra.get("yt_fname", "full.mp4")
        yt_vod_reloaded = (yt_ff is None) or (yt_ff.poll() is not None)
        yt_switch_at = 0.0
        yt_pos_at_switch = 0.0
        yt_file_failed = False
        tc_dur = extra.get("tc_dur")

        stream_type = "BUFFERED" if session.is_vod else "LIVE"
        st_checked = False
        hls_url = session.local_url
        sw_sep = "&" if "?" in hls_url else "?"
        hls_url_sw = hls_url + sw_sep + "sw=1"
        cur_src = "live"

        classifier = OutcomeClassifier(is_blind=False, load_time=last_load_at)
        last_session_update = 0.0

        try:
            while True:
                time.sleep(POLL)
                try:
                    connected = bool(self.cc.socket_client and self.cc.socket_client.is_connected)
                except Exception:
                    connected = True
                if not connected:
                    now = time.monotonic()
                    if lost_at == 0.0:
                        lost_at = lost_log_at = now
                        log("cast: control connection to the TV dropped; waiting for it to come back")
                    elif now - lost_at > RECONNECT_FOR:
                        log(f"cast: control connection lost for {RECONNECT_FOR}s; shutting down")
                        break
                    elif now - lost_log_at > 20:
                        lost_log_at = now
                        log(f"cast: still waiting for the TV ({int(now - lost_at)}s)")
                    continue
    
                came_back = lost_at != 0.0
                if came_back:
                    log(f"cast: control connection back after {int(time.monotonic() - lost_at)}s")
                    lost_at = 0.0
                    for _ in range(10):
                        if getattr(self.cc, "app_id", None) is not None:
                            break
                        time.sleep(0.5)
    
                app = getattr(self.cc, "app_id", None)
                if app != _CAST_RECEIVER_APP:
                    if came_back and relaunches < MAX_RELAUNCHES and played:
                        relaunches += 1
                        log(f"cast: TV came back without receiver; launching again ({relaunches}/{MAX_RELAUNCHES})")
                        try:
                            self.launch_app()
                        except Exception as e:
                            log(f"cast: launch_app failed: {e}")
                            break
                        pos = 0.0
                        try:
                            self.mc.update_status()
                            pos = float(self.mc.status.current_time or 0)
                        except Exception:
                            pass
                        try:
                            if pos > 0:
                                _play(hls_url_sw, session.mime_type, title=title, stream_type=stream_type,
                                      current_time=max(0.0, pos - 2))
                            else:
                                _play(hls_url_sw, session.mime_type, title=title, stream_type=stream_type)
                            last_load_at = time.monotonic()
                        except Exception as e:
                            log(f"cast: reload after relaunch failed: {e}")
                        continue
                    log(f"cast: receiver no longer active on the TV (app={app}); shutting down")
                    break
    
                st = self.slc.last.get("state") if self.slc and self.slc.last else None
                if not st:
                    try:
                        pst = getattr(getattr(self.mc, "status", None), "player_state", None)
                        if pst:
                            st = pst.lower()
                    except Exception:
                        pass
                cur_t = 0.0
                if self.slc and self.slc.last:
                    try:
                        cur_t = float(self.slc.last.get("t") or 0.0)
                    except (TypeError, ValueError):
                        cur_t = 0.0
                if cur_t <= 0.0:
                    try:
                        cur_t = float(getattr(getattr(self.mc, "status", None), "current_time", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        cur_t = 0.0
                if cur_t > 0.0 and hasattr(session, "clock") and session.clock is not None:
                    session.clock.report(cur_t)
                cur_stalls = int((self.slc.last.get("stalls") if self.slc and self.slc.last else 0) or 0)
                if cur_stalls > last_stalls:
                    log(f"cast: receiver stall (#{cur_stalls}, state {st})")
                    last_stalls = cur_stalls
                    stall_times.append(time.monotonic())
                    del stall_times[:-20]

                if not link_told and not getattr(args, "hold_quality", False):
                    from ..utils.network import _LINK
                    _now = time.monotonic()
                    with _LINK["lock"]:
                        _recent = [s for s in _LINK["samples"] if _now - s[0] < 120]
                    if len(_recent) >= 4 and sum(1 for _t in stall_times if _now - _t < 120) >= 3:
                        _ratios = sorted(s[3] / s[2] for s in _recent)
                        if _ratios[len(_ratios) // 2] < 1.05:
                            _mbps = sorted(8 * s[1] / s[2] / 1e6 for s in _recent)[len(_recent) // 2]
                            _need = sorted(8 * s[1] / s[3] / 1e6 for s in _recent)[len(_recent) // 2]
                            link_told = True
                            log(f"cast: the TV takes {_mbps:.1f} Mb/s and this quality needs {_need:.1f}; asking for a lower one")
                            try:
                                from ..config import PROXY_LINK_FILE
                                with open(PROXY_LINK_FILE, "w", encoding="utf-8") as _lf:
                                    json.dump({"mbps": round(_mbps, 1), "need": round(_need, 1),
                                               "ts": time.time(), "pid": os.getpid()}, _lf)
                            except OSError:
                                pass
                raw_err = (self.slc.last.get("err") if self.slc and self.slc.last else "") or (last_err or "")
                cur_err = raw_err if (raw_err and not raw_err.startswith("loading:")) else ""
                bytes_s = _PROXY_STATS.get("bytes_served", 0)
                old_res = classifier.current_result
                res, evid, metrics = classifier.update(
                    state=st or "",
                    t=cur_t,
                    stalls=cur_stalls,
                    bytes_served=bytes_s,
                    error=cur_err,
                )
                now_t = time.monotonic()
                if (res != old_res) or (now_t - last_session_update >= 3.0):
                    last_session_update = now_t
                    write_session(result=res, evidence=evid, metrics=metrics)
                if st == "playing" and not played:
                    played = True
                    log(f"cast: playing (receiver rx={self.slc.last.get('ver')})")
                if st == "playing":
                    if playing_since == 0.0:
                        playing_since = time.monotonic()
                    elif mid_reloads and (time.monotonic() - playing_since) > 300:
                        mid_reloads = 0
                else:
                    playing_since = 0.0
    
                if played and st in ("playing", "buffering", "paused"):
                    try:
                        t = float(self.slc.last.get("t") or 0)
                    except (TypeError, ValueError):
                        t = 0.0
                    if t > 0:
                        seen_t = (t, cur_src)
    
                # Full-seek hand-off: local file landed or remux finished
                if not yt_vod_reloaded and tc_dur is None and yt_dir:
                    file_ready = (not yt_file_failed and yt_dl is not None and yt_dl.poll() == 0
                                  and os.path.exists(os.path.join(yt_dir, yt_fname)))
                    hls_done = yt_ff is not None and yt_ff.poll() == 0
                    if file_ready or hls_done:
                        yt_vod_reloaded = True
                        pos = 0.0
                        try:
                            self.mc.update_status()
                            time.sleep(0.3)
                            pos = float(self.mc.status.current_time or 0)
                        except Exception:
                            pass
                        ip = lan_ip(self.tv)
                        port = getattr(args, "port", 8088) if args else 8088
                        nurl = f"http://{ip}:{port}/{yt_fname}?vod=1" if file_ready else hls_url
                        nct = (("video/webm" if yt_fname.endswith(".webm") else "video/mp4")
                               if file_ready else "application/x-mpegurl")
                        try:
                            _play(nurl, nct, title=title, stream_type="BUFFERED",
                                  current_time=max(0.0, pos - 1))
                            last_load_at = time.monotonic()
                            log(f"cast: {'full file landed' if file_ready else 'remux finished'} -> "
                                f"reloading seekable at t={int(pos)}s")
                            if file_ready:
                                yt_switch_at = time.monotonic()
                                yt_pos_at_switch = pos
                        except Exception as e:
                            log(f"cast: seekable reload failed: {type(e).__name__}: {str(e)[:60]}")
    
                if yt_switch_at and not yt_file_failed:
                    e = self.slc.last.get("err") if self.slc and self.slc.last else None
                    dt = time.monotonic() - yt_switch_at
                    bad = (e and e.startswith("shaka/") and dt > 4) or (st == "idle" and dt > 12)
                    if bad:
                        yt_file_failed = True
                        yt_dl = None
                        yt_vod_reloaded = False
                        yt_switch_at = 0.0
                        try:
                            _play(hls_url, "application/x-mpegurl", title=title,
                                  stream_type="BUFFERED", current_time=max(0.0, yt_pos_at_switch - 1))
                            last_load_at = time.monotonic()
                            log(f"cast: downloaded file failed ({e or st}); back to stream remux")
                        except Exception as ex:
                            log(f"cast: fallback reload failed: {ex}")
                    elif dt > 25:
                        yt_switch_at = 0.0
                        if yt_ff is not None and yt_ff.poll() is None:
                            yt_ff.terminate()
                        log("cast: seekable file confirmed")
    
                err = self.slc.last.get("err") if self.slc and self.slc.last else None
                if err and err != last_err:
                    log(f"cast: receiver err -> {err}")
                    last_err = err
                    err_changed_at = time.monotonic()
    
                if not played:
                    buf_now = 0.0
                    if self.slc and self.slc.last and self.slc.last.get("cov"):
                        try:
                            buf_now = float(self.slc.last.get("buf") or 0)
                        except (TypeError, ValueError):
                            buf_now = 0.0
                    if buf_now > deepest_buf:
                        deepest_buf = buf_now
                        last_progress_at = time.monotonic()
                    if _SEG_SERVED["at"] > last_progress_at:
                        last_progress_at = _SEG_SERVED["at"]
    
                    now = time.monotonic()
                    is_real_error = err and (err.startswith("shaka/") or "403" in err)
                    if (load_attempts < MAX_LOAD_ATTEMPTS and (now - last_load_at) > LOAD_RETRY_AFTER
                            and ((now - last_progress_at) > LOAD_STUCK_AFTER or is_real_error)):
                        load_attempts += 1
                        log(f"cast: load not starting ({err or 'waiting on buffer'}); "
                            f"auto-retry {load_attempts}/{MAX_LOAD_ATTEMPTS}")
                        try:
                            _play(session.local_url, session.mime_type, title=title, stream_type=stream_type)
                            last_load_at = last_progress_at = time.monotonic()
                            deepest_buf = -1.0
                        except Exception as e:
                            log(f"cast: auto-retry LOAD send failed: {e}")
                    elif load_attempts >= MAX_LOAD_ATTEMPTS and not gave_up:
                        gave_up = True
                        log(f"cast: still failing after {MAX_LOAD_ATTEMPTS} loads; source may be down or slow")
    
                # Mid-play error recovery
                if (played and st == "idle" and err and err.startswith("shaka/")
                        and err_changed_at and (time.monotonic() - err_changed_at) < 30
                        and mid_reloads < MAX_MID_RELOADS):
                    mid_reloads += 1
                    pos = 0.0
                    if session.is_vod:
                        try:
                            self.mc.update_status()
                            pos = float(self.mc.status.current_time or 0)
                        except Exception:
                            pass
                    log(f"cast: stream errored mid-play ({err.split(' ')[0]}); reloading ({mid_reloads}/{MAX_MID_RELOADS})"
                        + (f" at t={int(pos)}s" if pos else ""))
                    try:
                        if pos > 0:
                            _play(hls_url_sw, session.mime_type, title=title, stream_type=stream_type,
                                  current_time=max(0.0, pos - 2))
                        else:
                            _play(hls_url_sw, session.mime_type, title=title, stream_type=stream_type)
                        last_load_at = time.monotonic()
                    except Exception as e:
                        log(f"cast: mid-play reload failed: {e}")
                    err_changed_at = 0.0
    
                # Popup ctl file requests
                try:
                    cmt = os.path.getmtime(PROXY_CTL_FILE)
                except OSError:
                    cmt = 0.0
                if cmt and cmt != _ctl_seen:
                    _ctl_seen = cmt
                    try:
                        with open(PROXY_CTL_FILE, encoding="utf-8") as cf:
                            creq = json.load(cf)
                    except Exception:
                        creq = {}
                    if creq.get("go") == "seek":
                        try:
                            t = max(0.0, float(creq.get("t") or 0))
                        except (TypeError, ValueError):
                            t = 0.0
                        log(f"cast: moving to t={int(t)}s within this cast")
                        try:
                            _play(hls_url_sw, session.mime_type, title=title, stream_type="BUFFERED",
                                  current_time=t)
                            last_load_at = time.monotonic()
                        except Exception as e:
                            log(f"cast: move failed: {e}")
                    elif creq.get("go") == "live":
                        log("cast: back to live edge")
                        try:
                            _play(hls_url_sw, session.mime_type, title=title, stream_type="LIVE")
                            last_load_at = time.monotonic()
                        except Exception as e:
                            log(f"cast: live load failed: {e}")
    
                if self.slc and self.slc.last:
                    stalls = int(self.slc.last.get("stalls") or 0)
                    if stalls > last_stalls:
                        log(f"cast: receiver stall (#{stalls}, state {st})")
                        if last_stalls == 0:
                            # the receiver's whole report once, at the first stall: which fields explain it varies
                            _rep = {k: (v[:120] if isinstance(v, str) else v) for k, v in self.slc.last.items()
                                    if k not in ("type", "cmds")}
                            log(f"cast: receiver report at first stall: {_rep}", logging.WARNING)
                        last_stalls = stalls
                    if not st_checked:
                        try:
                            _rst = getattr(self.mc.status, "stream_type", None)
                        except Exception:
                            _rst = None
                        # UNKNOWN is what a receiver reports with no media loaded (e.g. after an error), not a
                        # verdict on the stream type; wait for a real one.
                        if _rst and _rst != "UNKNOWN":
                            st_checked = True
                            _dur = getattr(self.mc.status, "duration", None)
                            if _rst != stream_type:
                                log(f"cast: receiver reports stream_type={_rst} (duration={_dur}) but we loaded "
                                    f"{stream_type}; a recording treated as live (or the reverse) won't start right",
                                    logging.WARNING)
                            else:
                                log(f"cast: receiver stream_type={_rst} duration={_dur}")
                    tele += 1
                    if tele >= 7:
                        tele = 0
                        log(f"cast: telemetry rx={self.slc.last.get('ver')} state={st} buf={self.slc.last.get('buf')}s "
                            f"t={self.slc.last.get('t')} stalls={stalls} err={self.slc.last.get('err')}")
        finally:
            res, evid, metrics = classifier.finalize(
                user_stopped=bool(not getattr(self.cc, "app_id", None) or getattr(self.cc, "app_id", None) != _CAST_RECEIVER_APP),
                stopped_after_playing=classifier.was_playing,
            )
            write_session(result=res, evidence=evid, metrics=metrics)

    def stop(self):
        try:
            if getattr(self.cc, "app_id", None) == _CAST_RECEIVER_APP:
                try:
                    if self.slc:
                        self.slc.send_message({"type": "stop"})
                except Exception:
                    pass
                self.cc.quit_app()
        except Exception:
            pass
        try:
            if self.cc:
                self.cc.disconnect()
        except Exception:
            pass



