"""dash-mpd: separate video + audio files (YouTube's formats) described by an MPD we build, with their
index byte ranges, so a Cast receiver plays the full timeline on demand; URLs refresh when they expire."""

import os
import threading

from ..core.session import MediaSession
from ..servers import _build_mpd, _dash_url_refresher, _make_dash_server, _probe_dash_ranges, bind_server_with_fallback, media_path
from ..utils import log
from .base import Strategy


class DashMpd(Strategy):
    id = "dash-mpd"
    label = "DASH manifest (on demand)"
    requests = "player"

    def accepts(self, src, caps):
        if not caps.can_dash:
            return False, "receiver doesn't play DASH"
        if os.environ.get("SLC_YT_REMUX"):
            return False, "SLC_YT_REMUX is set (remux forced)"
        if src is None:
            return True, "MPD over the original video and audio files"
        if src.protocol != "dash" or not src.separate_audio:
            return False, "needs separate video and audio files (a DASH source)"
        if not src.timeline.duration:
            return False, "needs a known duration (a VOD)"
        if any(r.container not in ("", "mp4") for r in src.renditions):
            return False, "this MPD builder indexes MP4 files only (not WebM)"
        return True, "MPD over the original video and audio files"

    def start(self, ctx):
        yt = ctx.extras.get("yt")
        if not yt:
            return None
        ar = _probe_dash_ranges(yt["audio"], yt["ua"])
        vlist, ups = [], {"/audio.mp4": yt["audio"]}
        fids = {"/audio.mp4": yt["a"].get("format_id")}
        for vf in (yt["v"], yt.get("v_avc")):
            if not vf:
                continue
            vr = _probe_dash_ranges(vf["url"], yt["ua"])
            if vr:
                vf["_ranges"] = vr
                ups[f"/video{len(vlist)}.mp4"] = vf["url"]
                fids[f"/video{len(vlist)}.mp4"] = vf.get("format_id")
                vlist.append(vf)
        if not (vlist and ar):
            log("media: DASH index probe failed")
            return None
        yt["a"]["_ranges"] = ar
        handler = _make_dash_server(_build_mpd(yt["duration"], vlist, yt["a"]), ups, yt["ua"], tv=ctx.tv,
                                    refresh=_dash_url_refresher(ctx.extras.get("page_url", ""),
                                                                {k: v for k, v in fids.items() if v}, ups),
                                    pacer=ctx.pacer)
        httpd, port = bind_server_with_fallback(ctx.ip, ctx.args.port, handler)
        ctx.args.port = port
        mpath = media_path(ctx.extras.get("page_url", "") or getattr(ctx.args, "url", ""), ctx.title, "mpd", media_url=ctx.target)
        local_url = f"http://{ctx.ip}:{port}{mpath}?vod=1"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        log(f"media: youtube VOD -> on-demand DASH ({'+'.join(str(int(v.get('height') or 0)) + 'p' for v in vlist)}, full timeline)")
        return MediaSession(local_url=local_url, mime_type="application/dash+xml", title=ctx.title, is_vod=True,
                            duration=float(yt.get("duration") or 0), meta=None, httpd=httpd, cleanups=ctx.cleanups)
