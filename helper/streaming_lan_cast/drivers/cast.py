"""Hardware transport adapter for Google Cast devices (pychromecast / CAF Receiver)."""

import json
import logging
import os
import re
import time
import urllib.parse
from uuid import UUID

from ..config import PLAYLIST_FILE, PROXY_CTL_FILE, _PROXY_STATS, _SEG_SERVED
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
    from ..sites import SiteRegistry
    site_plugin = SiteRegistry.resolve(page_url or "")
    smeta = site_plugin.extract_metadata(page_url or "")
    if smeta.get("title"):
        title = smeta["title"]
    sub = smeta.get("sub") or host.replace("www.", "")
    if smeta.get("img"):
        img = smeta["img"]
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




def _receiver_url(url: str, stream_type: str, guard: bool) -> str:
    """Tag a LOAD url with what the receiver reads from it.

    The receiver ignores the LOAD's streamType and picks BUFFERED only when the url carries vod=1;
    without it a recording shows as live, with no total length."""
    tags = []
    if stream_type == "BUFFERED" and "vod=1" not in url:
        tags.append("vod=1")
    if guard and "guard=1" not in url:
        tags.append("guard=1")
    if not tags:
        return url
    return url + ("&" if "?" in url else "?") + "&".join(tags)


def _strip_rx_tags(url: str) -> str:
    """Strip receiver-only query parameters (vod, guard, sw) for contentId matching."""
    if not url or "?" not in url:
        return url
    p = urllib.parse.urlsplit(url)
    pairs = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
        if k not in ("vod", "guard", "sw")
    ]
    q = urllib.parse.urlencode(pairs)
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, q, p.fragment))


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
        self.current_track = 0
        self.playlist_items = []
        self.mode = "playlist"
        self.base_url = ""
        self._cast_queued_until = 0

    def _reload_playlist_items(self, session: MediaSession = None, args=None):
        """Load playlist items and mode from session, args, or shared PLAYLIST_FILE."""
        raw_items = getattr(session, "playlist_items", None) if session else None
        mode = getattr(args, "queue_mode", "") if args else ""
        if not isinstance(raw_items, list) and args is not None:
            raw_items = getattr(args, "playlist_items", None)
        if os.path.exists(PLAYLIST_FILE):
            try:
                with open(PLAYLIST_FILE, "r", encoding="utf-8") as f:
                    pl_data = json.load(f)
                file_items = pl_data.get("items", [])
                if isinstance(file_items, list) and file_items:
                    raw_items = file_items
                if not mode:
                    mode = pl_data.get("mode", "")
            except Exception:
                pass
        if isinstance(raw_items, list):
            self.playlist_items = raw_items
        if mode:
            self.mode = mode
        elif not self.mode:
            self.mode = "playlist"

    def _track_target(self, session: MediaSession, idx: int, item: dict):
        """Resolve local proxy track URL or direct URL, MIME type, title, page URL, and duration."""
        strat = (getattr(session, "strategy", "") or "").lower()
        local_url = getattr(session, "local_url", "") or ""
        mime = getattr(session, "mime_type", "") or "video/mp4"
        is_hls = (mime == "application/vnd.apple.mpegurl") or local_url.split("?")[0].lower().endswith(".m3u8")
        if self.base_url and strat in ("file-proxy", "proxied-hls", "stitched-mp4"):
            ext = "live.m3u8" if is_hls else ("webm" if mime == "video/webm" else "video.mp4")
            u = f"{self.base_url}/track/{idx}/{ext}"
            ct = mime
        else:
            u = (item.get("media") or item.get("media_url") or item.get("url") or "").strip()
            ct = "application/x-mpegurl" if ".m3u8" in u.lower() else ("video/webm" if ".webm" in u.lower() else "video/mp4")
        t = item.get("title") or f"Track {idx + 1}"
        page_u = item.get("url") or u
        dur = float(item.get("duration", 0.0) or 0.0)
        return u, ct, t, page_u, dur

    def _is_sequential_playlist(self, session: MediaSession) -> bool:
        """Return True when playlist_items represent separate sequential Cast queue tracks."""
        strat_l = (getattr(session, "strategy", "") or "").lower()
        return bool(self.playlist_items) and (self.mode != "append" or strat_l not in ("proxied-hls", "stitched-mp4"))

    def _track_index_from_cid(self, cid: str, session: MediaSession):
        """Map a Cast status content_id back to a playlist track index, or None."""
        if not cid or not isinstance(cid, str):
            return None
        m = re.search(r"/track/(\d+)(?:/|\?|$)", cid)
        if m:
            idx = int(m.group(1))
            return idx if 0 <= idx < len(self.playlist_items) else None
        clean_cid = _strip_rx_tags(cid)
        base_local = getattr(session, "local_url", "") or ""
        if base_local and clean_cid == _strip_rx_tags(base_local) and self.playlist_items:
            return 0
        for i, item in enumerate(self.playlist_items):
            t_url = self._track_target(session, i, item)[0]
            if t_url and _strip_rx_tags(t_url) == clean_cid:
                return i
        return None

    def _build_queue_item(self, session: MediaSession, args, idx: int):
        """Build a Cast QueueItem payload for playlist item idx."""
        if not (0 <= idx < len(self.playlist_items)):
            return None
        item = self.playlist_items[idx]
        t_url, t_mime, t_title, t_page, _dur = self._track_target(session, idx, item)
        if not t_url:
            return None
        stream_type = "BUFFERED" if (getattr(session, "is_vod", False) or t_mime == "video/mp4") else "LIVE"
        guard_load = not getattr(args, "others", False) if args else True
        tagged = _receiver_url(t_url, stream_type, guard_load)
        thumb = item.get("thumb", "") if isinstance(item, dict) else ""
        card = None
        if args and getattr(args, "meta", False):
            card = _cast_card(t_page or t_url, t_title, thumb)
        if not card:
            card = {"metadataType": 0, "title": (t_title or f"Track {idx + 1}")[:120]}
        return {
            "media": {
                "contentId": tagged,
                "contentUrl": tagged,
                "streamType": stream_type,
                "contentType": t_mime,
                "metadata": card,
            },
            "autoplay": True,
            "startTime": 0,
            "preloadTime": 5,
        }

    def _enqueue_cast_items(self, session: MediaSession, args=None) -> bool:
        """Push unqueued sequential playlist items via TYPE_QUEUE_INSERT for TV controls."""
        if not self._is_sequential_playlist(session):
            return False
        if self._cast_queued_until <= 0 or len(self.playlist_items) <= self._cast_queued_until:
            return False
        status = getattr(self.mc, "status", None)
        msid = getattr(status, "media_session_id", None)
        if not isinstance(msid, int) or isinstance(msid, bool):
            return False
        start_idx = self._cast_queued_until
        q_items = []
        for idx in range(start_idx, len(self.playlist_items)):
            qi = self._build_queue_item(session, args, idx)
            if qi:
                q_items.append(qi)
        if not q_items:
            return False
        msg = {
            "type": "QUEUE_INSERT",
            "mediaSessionId": msid,
            "items": q_items,
        }
        try:
            self.mc.send_message(msg, inc_session_id=True)
            self._cast_queued_until = len(self.playlist_items)
            log(f"cast: QUEUE_INSERT -> {len(q_items)} track(s) (tracks {start_idx + 1}..{len(self.playlist_items)}) to {self.name}")
            return True
        except Exception as e:
            log(f"cast: QUEUE_INSERT failed: {e}")
            return False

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
        p_split = urllib.parse.urlsplit(session.local_url or "")
        self.base_url = f"{p_split.scheme}://{p_split.netloc}" if (p_split.scheme and p_split.netloc) else ""
        self._reload_playlist_items(session, args)
        self.current_track = 0
        self._cast_queued_until = 0
        page_url = getattr(args, "url", "") or ""
        source_url = getattr(args, "media_url", "") or page_url
        title = session.title or "Streaming LAN Cast"
        if self._is_sequential_playlist(session):
            title = self.playlist_items[0].get("title") or title

        card = None
        if args and getattr(args, "meta", False):
            card = _cast_card(page_url or source_url, title, getattr(args, "thumb", ""))
            if card:
                log(f"cast: card: {card.get('title', '')[:60]!r}"
                    + (f" / {card['subtitle'][:40]}" if card.get("subtitle") else "")
                    + (" with image" if card.get("images") else ""))

        stream_type = "BUFFERED" if session.is_vod else "LIVE"
        guard_load = not getattr(args, "others", False) if args else True
        url = _receiver_url(session.local_url, stream_type, guard_load)

        open_kw = {}
        sa = getattr(args, "start_at", -1) if args else -1
        if sa >= 0 and stream_type == "BUFFERED":
            open_kw["current_time"] = max(0.0, float(sa))
            if hasattr(session, "clock") and session.clock is not None:
                session.clock.seek(float(sa))
            log(f"cast: opening at t={int(sa)}s")

        kw = dict(open_kw)
        kw["media_info"] = {"contentUrl": url}
        if card:
            kw.setdefault("metadata", card)
            kw["title"] = card["title"]
        else:
            kw["title"] = title or "Streaming LAN Cast"

        log(f"cast: LOAD -> {url} ({session.mime_type}, {stream_type}) to {self.name}")
        self.mc.play_media(url, session.mime_type, stream_type=stream_type, **kw)
        try:
            self.mc.block_until_active(timeout=10)
        except Exception:
            pass
        if self._is_sequential_playlist(session):
            self._cast_queued_until = 1
            if len(self.playlist_items) > 1:
                self._enqueue_cast_items(session, args)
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
                kw["title"] = title or "Streaming LAN Cast"
            url = _receiver_url(url, kw.get("stream_type", stream_type), guard_load)
            kw.setdefault("media_info", {"contentUrl": url})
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
        cur_url = session.local_url
        cur_mime = session.mime_type
        sw_sep = "&" if "?" in cur_url else "?"
        cur_url_sw = cur_url + sw_sep + "sw=1"
        cur_src = "live"

        classifier = OutcomeClassifier(is_blind=False, load_time=last_load_at)
        last_session_update = 0.0
        last_tv_cid = str(getattr(getattr(self.mc, "status", None), "content_id", None) or "")
        finished_since = 0.0
        try:
            pl_mtime = os.path.getmtime(PLAYLIST_FILE)
        except OSError:
            pl_mtime = 0.0

        def _apply_track_state(idx: int, t_url: str, t_mime: str, t_title: str, t_page: str, item: dict, *, playing_now: bool = False):
            nonlocal title, page_url, source_url, card, cur_url, cur_mime, cur_url_sw
            nonlocal played, last_load_at, last_progress_at, deepest_buf, st_checked, last_err, err_changed_at
            nonlocal load_attempts, gave_up, mid_reloads, playing_since, classifier, finished_since
            self.current_track = idx
            title = t_title
            page_url = t_page
            source_url = (item.get("media") or item.get("media_url") or t_page) if isinstance(item, dict) else t_page
            item_thumb = (item.get("thumb", "") if isinstance(item, dict) else "") or (getattr(args, "thumb", "") if idx == 0 else "")
            card = _cast_card(page_url or source_url, title, item_thumb) if (args and getattr(args, "meta", False)) else None
            cur_url = t_url
            cur_mime = t_mime
            sep = "&" if "?" in cur_url else "?"
            cur_url_sw = cur_url + sep + "sw=1"
            played = playing_now
            last_load_at = time.monotonic()
            last_progress_at = last_load_at
            deepest_buf = -1.0
            st_checked = False
            last_err = None
            err_changed_at = 0.0
            load_attempts = 1
            gave_up = False
            mid_reloads = 0
            playing_since = last_load_at if playing_now else 0.0
            finished_since = 0.0
            classifier = OutcomeClassifier(is_blind=False, load_time=last_load_at)

        def _load_track(idx: int, explicit_url: str = "", explicit_title: str = "", explicit_mime: str = ""):
            nonlocal last_tv_cid
            self._reload_playlist_items(session, args)
            item = self.playlist_items[idx] if 0 <= idx < len(self.playlist_items) else {}
            if explicit_url:
                t_url = explicit_url
                t_mime = explicit_mime or ("application/x-mpegurl" if ".m3u8" in t_url.lower() else cur_mime)
                t_title = explicit_title or item.get("title") or f"Track {idx + 1}"
                t_page = item.get("url") or page_url
                t_dur = float(item.get("duration", 0.0) or 0.0)
            elif item:
                t_url, t_mime, t_title, t_page, t_dur = self._track_target(session, idx, item)
            else:
                return False
            if not t_url:
                return False
            try:
                if getattr(self.cc, "app_id", None) != _CAST_RECEIVER_APP:
                    self.launch_app()
            except Exception as e_app:
                log(f"cast: launch_app before track switch failed: {e_app}")
            last_tv_cid = str(getattr(getattr(self.mc, "status", None), "content_id", None) or "")
            status = getattr(self.mc, "status", None)
            msid = getattr(status, "media_session_id", None)
            cmds = getattr(status, "supported_media_commands", 0)
            can_q_jump = (
                not explicit_url
                and 0 <= idx < self._cast_queued_until
                and idx != self.current_track
                and isinstance(msid, int) and not isinstance(msid, bool)
                and isinstance(cmds, int) and bool(cmds & (64 | 128))
            )
            jumped = False
            if can_q_jump:
                delta = idx - self.current_track
                try:
                    self.mc.send_message(
                        {"type": "QUEUE_UPDATE", "mediaSessionId": msid, "jump": delta},
                        inc_session_id=True,
                    )
                    log(f"cast: QUEUE_UPDATE jump={delta:+d} -> track #{idx + 1} '{t_title[:60]}' to {self.name}")
                    jumped = True
                except Exception as e_qj:
                    log(f"cast: QUEUE_UPDATE failed ({e_qj}); falling back to LOAD")
            _apply_track_state(idx, t_url, t_mime, t_title, t_page, item)
            if not jumped:
                t_stream_type = "BUFFERED" if (session.is_vod or t_mime == "video/mp4") else stream_type
                log(f"cast: LOAD track #{idx + 1} '{title[:60]}' -> {t_url} ({t_mime}, {t_stream_type}) to {self.name}")
                _play(t_url, t_mime, title=title, stream_type=t_stream_type)
                self._cast_queued_until = (idx + 1) if self._is_sequential_playlist(session) else 0
                if self._cast_queued_until and len(self.playlist_items) > self._cast_queued_until:
                    self._enqueue_cast_items(session, args)
            write_session(current_track=idx, current_title=t_title, duration=t_dur)
            return True

        try:
            while True:
                # Poll PROXY_CTL_FILE every ~0.375s so Seek/Next/Prev respond promptly without extra Cast polls.
                ctl_fired = False
                for _ in range(4):
                    time.sleep(POLL / 4.0)
                    try:
                        cmt = os.path.getmtime(PROXY_CTL_FILE)
                    except OSError:
                        cmt = 0.0
                    if cmt and cmt != _ctl_seen:
                        ctl_fired = True
                        break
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
                                _play(cur_url_sw, cur_mime, title=title, stream_type=stream_type,
                                      current_time=max(0.0, pos - 2))
                            else:
                                _play(cur_url_sw, cur_mime, title=title, stream_type=stream_type)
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
                try:
                    cur_pl_mt = os.path.getmtime(PLAYLIST_FILE)
                except OSError:
                    cur_pl_mt = 0.0
                if cur_pl_mt and cur_pl_mt != pl_mtime:
                    pl_mtime = cur_pl_mt
                    self._reload_playlist_items(session, args)
                if self._is_sequential_playlist(session):
                    if self._cast_queued_until <= 0 and len(self.playlist_items) > 1:
                        self._cast_queued_until = self.current_track + 1
                    if 0 < self._cast_queued_until < len(self.playlist_items):
                        self._enqueue_cast_items(session, args)

                cid_now = getattr(getattr(self.mc, "status", None), "content_id", None)
                if isinstance(cid_now, str) and cid_now and cid_now != last_tv_cid:
                    last_tv_cid = cid_now
                    tv_idx = self._track_index_from_cid(cid_now, session)
                    if tv_idx is not None and tv_idx != self.current_track and 0 <= tv_idx < len(self.playlist_items):
                        tv_item = self.playlist_items[tv_idx]
                        t_url, t_mime, t_title, t_page, t_dur = self._track_target(session, tv_idx, tv_item)
                        if t_url:
                            log(f"cast: TV switched to track #{tv_idx + 1} '{t_title[:60]}'")
                            _apply_track_state(tv_idx, t_url, t_mime, t_title, t_page, tv_item, playing_now=(st == "playing"))
                            write_session(current_track=tv_idx, current_title=t_title, duration=t_dur)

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
                            _play(cur_url, cur_mime, title=title,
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
                            _play(cur_url, cur_mime, title=title, stream_type=stream_type)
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
                            _play(cur_url_sw, cur_mime, title=title, stream_type=stream_type,
                                  current_time=max(0.0, pos - 2))
                        else:
                            _play(cur_url_sw, cur_mime, title=title, stream_type=stream_type)
                        last_load_at = time.monotonic()
                    except Exception as e:
                        log(f"cast: mid-play reload failed: {e}")
                    err_changed_at = 0.0
    
                # Popup ctl file requests (Seek / Live / Next / Prev / Jump track)
                try:
                    cmt = os.path.getmtime(PROXY_CTL_FILE)
                except OSError:
                    cmt = 0.0
                if (ctl_fired or cmt) and cmt != _ctl_seen:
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
                            _play(cur_url_sw, cur_mime, title=title, stream_type="BUFFERED",
                                  current_time=t)
                            last_load_at = time.monotonic()
                        except Exception as e:
                            log(f"cast: move failed: {e}")
                    elif creq.get("go") == "live":
                        log("cast: back to live edge")
                        try:
                            _play(cur_url_sw, cur_mime, title=title, stream_type="LIVE")
                            last_load_at = time.monotonic()
                        except Exception as e:
                            log(f"cast: live load failed: {e}")
                    elif creq.get("go") == "track":
                        try:
                            t_idx = int(creq.get("index", 0))
                        except (TypeError, ValueError):
                            t_idx = 0
                        try:
                            _load_track(
                                t_idx,
                                explicit_url=str(creq.get("url") or ""),
                                explicit_title=str(creq.get("title") or ""),
                                explicit_mime=str(creq.get("mime") or ""),
                            )
                        except Exception as e:
                            log(f"cast: track switch failed: {e}")
                        continue

                # Auto-advance playlist when Chromecast finishes the current track
                idle_reason = None
                try:
                    idle_reason = getattr(getattr(self.mc, "status", None), "idle_reason", None)
                except Exception:
                    idle_reason = None
                if (played and st == "idle" and str(idle_reason or "").upper() == "FINISHED"
                        and (time.monotonic() - last_load_at) > 3.0):
                    self._reload_playlist_items(session, args)
                    if self._is_sequential_playlist(session) and len(self.playlist_items) > self.current_track + 1:
                        nxt_idx = self.current_track + 1
                        should_advance = True
                        if nxt_idx < self._cast_queued_until:
                            # CAF queue owns the transition; only fall back if it stalls in FINISHED idle.
                            if finished_since == 0.0:
                                finished_since = time.monotonic()
                            should_advance = (time.monotonic() - finished_since) > 4.5
                        if should_advance:
                            log(f"cast: Track #{self.current_track + 1} finished; auto-advancing to Track #{nxt_idx + 1}")
                            try:
                                if _load_track(nxt_idx):
                                    continue
                            except Exception as e_adv:
                                log(f"cast: auto-advance to track #{nxt_idx + 1} failed: {e_adv}")
                else:
                    finished_since = 0.0
    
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



