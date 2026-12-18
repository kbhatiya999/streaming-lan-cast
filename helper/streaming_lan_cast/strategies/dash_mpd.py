"""dash-mpd: separate video + audio files (YouTube's formats) described by an MPD we build, with their
index byte ranges, so a Cast receiver plays the full timeline on demand; URLs refresh when they expire."""

import os
import threading

from ..core.session import MediaSession
from ..servers import _build_mpd, _dash_url_refresher, _make_dash_server, _probe_dash_ranges, bind_server_with_fallback, media_path
from ..utils import log
from .base import Strategy


_CODEC_MAP = {
    "avc": "avc1.640028",
    "av1": "av01.0.08M.08",
    "hevc": "hvc1.1.6.L120.90",
}


def _fmt_from_rendition(r):
    """Build a format dict compatible with _build_mpd from a Source Rendition."""
    fid = r.id.split(":", 1)[1] if (r.id or "").startswith("itag:") else (r.id or "")
    h = int(r.height or 0)
    return {
        "url": r.url,
        "format_id": fid,
        "vcodec": _CODEC_MAP.get(r.vcodec, r.vcodec or "avc1.640028"),
        "width": int(round(h * 16 / 9)) if h else 0,
        "height": h,
        "fps": int(round(r.fps or 30)),
        "tbr": (r.bandwidth or 0) / 1000.0 if r.bandwidth else 2500.0,
    }


def _resolve_yt_for_dash(ctx):
    """Build a fresh yt format dict from ctx.extras['yt'] or synthesize from ctx.src.renditions."""
    src = ctx.src
    raw_yt = ctx.extras.get("yt")
    ua = (ctx.hmap or {}).get("User-Agent") or "Mozilla/5.0"

    if raw_yt and raw_yt.get("audio") and raw_yt.get("v"):
        yt = dict(raw_yt)
        yt["v"] = dict(raw_yt["v"])
        yt["a"] = dict(raw_yt.get("a") or {})
        yt["v_avc"] = dict(raw_yt["v_avc"]) if raw_yt.get("v_avc") else None
        yt.setdefault("ua", ua)
        yt["duration"] = float(yt.get("duration") or (src.timeline.duration if src else 0) or 0)
        # Honor an explicit rendition picked by _handoff / orchestrator if different from yt["v"]
        picked = ctx.rendition
        if picked and picked.url and picked.url != yt["v"].get("url"):
            vids = raw_yt.get("vids") or []
            matched = next((dict(f) for f in vids if f.get("url") == picked.url), None)
            yt["v"] = matched or _fmt_from_rendition(picked)
            if (yt["v"].get("vcodec") or "").startswith("avc"):
                yt["v_avc"] = None
            elif not yt["v_avc"]:
                avc_cands = [f for f in vids if (f.get("vcodec") or "").startswith("avc") and (f.get("height") or 0) <= (yt["v"].get("height") or 9999)]
                if avc_cands:
                    yt["v_avc"] = dict(max(avc_cands, key=lambda x: (int(x.get("height") or 0), float(x.get("tbr") or 0))))
        return yt

    if not src or not src.renditions:
        return None
    picked = ctx.rendition or next((r for r in src.renditions if ctx.target and r.url == ctx.target), None) or src.renditions[0]
    if not (picked.url and picked.audio_url):
        return None
    v = _fmt_from_rendition(picked)
    ac = "mp4a.40.2" if picked.acodec in ("", "aac") else picked.acodec
    a = {"url": picked.audio_url, "acodec": ac, "tbr": 128, "asr": 44100}
    v_avc = None
    if picked.vcodec and picked.vcodec != "avc":
        comp = next(
            (r for r in sorted(src.renditions, key=lambda x: x.height, reverse=True)
             if r.vcodec == "avc" and (not picked.height or r.height <= picked.height) and r.url),
            None,
        )
        if comp:
            v_avc = _fmt_from_rendition(comp)
    return {
        "kind": "vod",
        "video": picked.url,
        "audio": picked.audio_url,
        "ua": ua,
        "height": picked.height,
        "v": v,
        "a": a,
        "v_avc": v_avc,
        "duration": float(src.timeline.duration or 0),
    }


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
        if not src.is_vod:
            return False, "needs a VOD source"
        if src.protocol != "dash" or not src.separate_audio:
            return False, "needs separate video and audio files (a DASH source)"
        if not src.timeline.duration:
            return False, "needs a known duration (a VOD)"
        if any(r.container not in ("", "mp4") for r in src.renditions):
            return False, "this MPD builder indexes MP4 files only (not WebM)"
        return True, "MPD over the original video and audio files"

    def start(self, ctx):
        yt = _resolve_yt_for_dash(ctx)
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
