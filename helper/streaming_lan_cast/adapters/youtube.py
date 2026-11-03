"""YouTube Adapter: resolves VOD on-demand DASH, parallel downloads, ffmpeg HLS remuxing, and live master HLS."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time

from ..config import NO_WINDOW
from ..core.session import MediaSession
from ..drivers.dlna import didl_vod
from ..servers import (
    ThreadingHTTPServer,
    _build_mpd,
    _dash_url_refresher,
    _make_dash_server,
    _make_dir_server,
    _probe_dash_ranges,
    make_hls_proxy,
)
from ..utils import (
    _ffmpeg_bin,
    _PDEATHSIG,
    _ytdlp_cmd,
    log,
)
from .base import BaseSourceAdapter


def _resolve_youtube(page_url, max_h=2160, itag=None, codecs="avc"):
    """yt-dlp resolve for a YouTube URL. Returns {'kind':'vod', 'video':url, 'audio':url, 'ua':ua,
    'height':h, ...} for a recorded video (streamlink only exposes 360p for those; yt-dlp reaches the
    DASH ladder), {'kind':'live'} for a live stream (kept on streamlink, which gives its 1080p HLS), or
    None when yt-dlp is unavailable / extraction fails. With itag, that exact video format is used (the
    quality menu picks one); otherwise the best direct-URL (non-SABR) format up to max_h is chosen.
    codecs="avc" restricts the pick to H.264 (what the remux muxes into MPEG-TS); codecs="any" ranks
    every codec (av1 > h264 > vp9) for a path that plays the DASH file as-is."""
    cmd = _ytdlp_cmd()
    if not cmd:
        return None
    try:
        out = subprocess.run(cmd + ["-J", "--no-warnings", "--no-playlist", "--", page_url],
                             capture_output=True, text=True, timeout=45, creationflags=NO_WINDOW)
        info = json.loads(out.stdout or "")
    except Exception as e:
        log(f"cast: yt-dlp resolve failed: {type(e).__name__}: {str(e)[:80]}")
        return None
    if not isinstance(info, dict):
        return None
    # YouTube live broadcast or recording with HLS manifest: extract official HLS master playlist URL
    hls_master = None
    for f in info.get("formats") or []:
        m_url = f.get("manifest_url")
        if m_url and "m3u8" in m_url:
            hls_master = m_url
            break
    if hls_master and (info.get("is_live") or info.get("live_status") in ("is_live", "was_live", "post_live")):
        return {"kind": "live", "hls_url": hls_master, "title": info.get("title")}
    fmts = info.get("formats") or []

    def _direct(f):
        return f.get("url") and f.get("protocol") == "https"

    auds = [f for f in fmts if _direct(f) and f.get("acodec") not in (None, "none")
            and f.get("vcodec") in (None, "none")]
    if not auds:
        return None

    def _vok(f):
        # codecs="avc": H.264 only (what remuxes into MPEG-TS and decodes on every Cast target).
        # codecs="any": the mp4-contained codecs (AV1/H.264) the as-is DASH path can index and play;
        # VP9 rides WebM, whose index this path doesn't parse.
        vc = f.get("vcodec") or ""
        return vc.startswith("avc") if codecs == "avc" else vc.startswith(("av01", "avc"))

    if itag:
        vids = [f for f in fmts if str(f.get("format_id")) == str(itag) and _direct(f)
                and _vok(f) and f.get("acodec") in (None, "none")]
        if not vids:
            return None
        v = vids[0]
    else:
        vids = [f for f in fmts if _direct(f) and _vok(f)
                and f.get("acodec") in (None, "none") and 0 < (f.get("height") or 0) <= max_h]
        if not vids:
            return None

        def _vrank(f):
            vc = f.get("vcodec") or ""
            codec_pref = 2 if vc.startswith("av01") else (1 if vc.startswith("avc") else 0)   # av1 > h264 > vp9
            sdr = 1 if (f.get("dynamic_range") or "SDR") == "SDR" else 0   # prefer SDR (lighter to render than HDR)
            return (f.get("height") or 0, f.get("fps") or 0, sdr, codec_pref, f.get("tbr") or 0)

        v = max(vids, key=_vrank)
    v_avc = None
    if codecs == "any":
        # the as-is DASH path needs mp4 audio too (opus rides WebM); the remux re-encodes to AAC anyway
        auds = [f for f in auds if (f.get("acodec") or "").startswith("mp4a")] or auds
        # companion H.264 rendition for the manifest: the player keeps a variant every TV decodes and
        # picks the best its hardware can actually play (an AV1 profile a decoder rejects would
        # otherwise leave no playable variant at all)
        avcs = [f for f in fmts if _direct(f) and (f.get("vcodec") or "").startswith("avc")
                and f.get("acodec") in (None, "none") and 0 < (f.get("height") or 0) <= max_h]
        if avcs and not (v.get("vcodec") or "").startswith("avc"):
            def _arank(f):
                sdr = 1 if (f.get("dynamic_range") or "SDR") == "SDR" else 0
                return (f.get("height") or 0, f.get("fps") or 0, sdr, f.get("tbr") or 0)

            v_avc = max(avcs, key=_arank)

    # Prefer the original soundtrack. A video with dubbed tracks lists all of them; yt-dlp gives the
    # original the highest language_preference and puts "original" in its format_note, so dubs rank lower.
    def _audio_rank(f):
        note = (f.get("format_note") or "").lower()
        return (f.get("language_preference") or 0, 1 if "original" in note else 0, f.get("tbr") or 0)

    a = max(auds, key=_audio_rank)
    ua = (v.get("http_headers") or {}).get("User-Agent") or "Mozilla/5.0"
    return {"kind": "vod", "video": v["url"], "audio": a["url"], "ua": ua, "height": v.get("height"),
            # the picked format dicts and runtime feed the on-demand DASH manifest
            "v": v, "a": a, "v_avc": v_avc, "duration": info.get("duration"),
            # exact format pair for the parallel yt-dlp download of the complete file (chunked, so it
            # runs at line rate where a plain streamed fetch of the same URL is throttled to about
            # playback speed). The file keeps the same H.264 pick as the stream: TV receivers decode
            # H.264 universally, while an AV1 or VP9 file can render black or crash the receiver app.
            "fmt": (f"{v.get('format_id')}+{a.get('format_id')}"
                    if v.get("format_id") and a.get("format_id") else "")}


def _start_youtube_remux(yt, tmpdir):
    """Remux the YouTube H.264 video + audio into a growing MPEG-TS HLS playlist in tmpdir: video is
    copied (no re-encode, so ~free) and audio -> AAC for broad HLS compatibility. Returns the ffmpeg
    Popen, or None if ffmpeg isn't installed. The child is killed with the helper (PDEATHSIG)."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    ua = yt["ua"]
    cmd = [ff, "-nostdin", "-loglevel", "error", "-y",
           "-user_agent", ua, "-i", yt["video"],
           "-user_agent", ua, "-i", yt["audio"],
           "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
           "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event",
           "-hls_flags", "independent_segments",
           "-hls_segment_filename", os.path.join(tmpdir, "seg%05d.ts"),
           os.path.join(tmpdir, "index.m3u8")]
    fflog = open(os.path.join(tmpdir, "ffmpeg.log"), "w")
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fflog, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
    fflog.close()
    return proc


class YouTubeAdapter(BaseSourceAdapter):
    """Specialized source adapter for YouTube (VOD DASH, local HLS remuxing, parallel downloads, and live streams)."""

    def can_handle(self, args, target: str, hmap: dict) -> bool:
        page_url = args.url or ""
        return any(h in page_url for h in ("youtube.com", "youtu.be")) and not args.media_url

    def prepare(self, args, ip: str, caps, tv: str, hmap: dict, cleanups: list):
        from ..core.engine import _resolve_hls_url

        page_url = args.url or ""
        qsel = getattr(args, "quality", "best") or "best"
        im = re.match(r"itag:(\w+)$", qsel)
        qm = re.match(r"(\d+)p?", qsel)
        maxh = int(qm.group(1)) if qm else int(os.environ.get("SLC_YT_MAXH", "2160") or 2160)

        # 1. Resolve stream via yt-dlp
        codec_pref = "any" if caps.can_dash else "avc"
        yt = _resolve_youtube(page_url, itag=im.group(1), codecs=codec_pref) if im else None
        if not (yt and yt.get("kind") in ("vod", "live")):
            yt = _resolve_youtube(page_url, maxh, codecs=codec_pref)

        # 2. YouTube Live / was_live Master HLS Reverse Proxy
        if yt and yt.get("kind") == "live" and yt.get("hls_url") and caps.can_hls:
            hls_source = yt["hls_url"]
            marks = ["ll=1", "ts=1"]
            local_url = f"http://{ip}:{args.port}/live.m3u8"
            if marks and not caps.needs_clean_url:
                local_url += "?" + "&".join(marks)
            mime = "application/x-mpegurl"
            title = args.title or (yt.get("title") if yt else None) or page_url
            meta = didl_vod(local_url, title, mime) if caps.needs_clean_url else None
            handler = make_hls_proxy(hls_source, hmap, tv=tv,
                                     quality="" if qsel == "best" else qsel)
            httpd = ThreadingHTTPServer((ip, args.port), handler)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            log(f"media: youtube live HLS reverse proxy server at {local_url}")
            return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=False,
                                meta=meta, httpd=httpd, cleanups=cleanups)

        # 3. On-demand DASH negotiation (if device supports DASH, e.g. Google Cast)
        if yt and yt.get("kind") == "vod" and caps.can_dash and not os.environ.get("SLC_YT_REMUX") and float(yt.get("duration") or 0) > 0:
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
            if vlist and ar:
                yt["a"]["_ranges"] = ar
                yt_dash = (_build_mpd(yt["duration"], vlist, yt["a"]), ups, yt["ua"])
                yt_refresh = _dash_url_refresher(page_url, {k: v for k, v in fids.items() if v}, ups)
                hs = "+".join(f"{int(vf.get('height') or 0)}p" for vf in vlist)
                log(f"media: youtube VOD -> on-demand DASH ({hs}, full timeline)")
                local_url = f"http://{ip}:{args.port}/manifest.mpd?vod=1"
                mime = "application/dash+xml"
                title = args.title or (yt.get("title") if yt else None) or page_url
                handler = _make_dash_server(*yt_dash, tv=tv, refresh=yt_refresh)
                httpd = ThreadingHTTPServer((ip, args.port), handler)
                threading.Thread(target=httpd.serve_forever, daemon=True).start()
                return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=True,
                                    duration=float(yt.get("duration") or 0) if yt else 0.0,
                                    meta=None, httpd=httpd, cleanups=cleanups)
            else:
                log("media: DASH index probe failed; falling back to local HLS remux")

        # 4. Local HLS Remux negotiation (for DLNA or when DASH is unavailable)
        if yt and yt.get("kind") == "vod":
            rf = tempfile.mkdtemp(prefix="slc-yt-")
            proc = _start_youtube_remux(yt, rf)
            if proc:
                log(f"media: youtube VOD -> ffmpeg HLS remux ({yt.get('height')}p)")
                ready = False
                for _ in range(60):  # up to 30s
                    if os.path.exists(os.path.join(rf, "index.m3u8")) and \
                       any(fn.startswith("seg") for fn in os.listdir(rf)):
                        ready = True
                        break
                    if proc.poll() is not None:
                        break
                    time.sleep(0.5)
                if ready:
                    yt_fname = "full.mp4"
                    ytcmd = _ytdlp_cmd()
                    dlf = yt.get("fmt")
                    yt_dl = None
                    if ytcmd and dlf:
                        try:
                            dlcmd = ytcmd + ["-f", dlf, "--no-playlist",
                                             "--merge-output-format", "mp4",
                                             "-o", os.path.join(rf, yt_fname)]
                            ffb = _ffmpeg_bin()
                            if ffb:
                                dlcmd += ["--ffmpeg-location", ffb]
                            dllog = open(os.path.join(rf, "yt-dlp.log"), "w")
                            yt_dl = subprocess.Popen(dlcmd + ["--", page_url], stdin=subprocess.DEVNULL,
                                                     stdout=dllog, stderr=subprocess.STDOUT,
                                                     creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
                            dllog.close()
                            log(f"media: downloading the full video in parallel ({yt.get('height')}p file; free seek once it lands)")
                        except Exception as e:
                            yt_dl = None
                            log(f"media: parallel download not started: {type(e).__name__}")

                    def _cleanup_yt(p=proc, d=rf, dl=yt_dl):
                        for pr in (p, dl):
                            if pr:
                                try:
                                    pr.terminate()
                                    pr.wait(timeout=2)
                                except Exception:
                                    try:
                                        pr.kill()
                                    except Exception:
                                        pass
                        shutil.rmtree(d, ignore_errors=True)
                    cleanups.append(_cleanup_yt)

                    local_url = f"http://{ip}:{args.port}/index.m3u8" + ("" if caps.needs_clean_url else "?vod=1")
                    mime = "application/x-mpegurl"
                    title = args.title or (f"{yt.get('height')}p: {page_url}" if yt else page_url)
                    meta = didl_vod(local_url, title, mime)
                    handler = _make_dir_server(rf, tv=tv)
                    httpd = ThreadingHTTPServer((ip, args.port), handler)
                    threading.Thread(target=httpd.serve_forever, daemon=True).start()
                    log(f"media: on-demand YouTube HLS server at {local_url}" + (f" ({yt.get('height')}p)" if yt else ""))
                    extra = {"yt_ff": proc, "yt_dl": yt_dl, "yt_dir": rf, "yt_fname": yt_fname}
                    return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=True,
                                        duration=float(yt.get("duration") or 0) if yt else 0.0,
                                        meta=meta, httpd=httpd, cleanups=cleanups, extra=extra)
                else:
                    log("media: youtube remux produced no output (ffmpeg failed); falling back")
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    shutil.rmtree(rf, ignore_errors=True)

        # 4. Streamlink fallback for live or unhandled YouTube streams
        resolved = _resolve_hls_url(page_url, qsel, hmap)
        if resolved and caps.can_hls:
            marks = ["ll=1", "ts=1"]
            local_url = f"http://{ip}:{args.port}/live.m3u8"
            if marks and not caps.needs_clean_url:
                local_url += "?" + "&".join(marks)
            mime = "application/x-mpegurl"
            title = args.title or page_url
            handler = make_hls_proxy(resolved, hmap, tv=tv, quality="" if qsel == "best" else qsel)
            httpd = ThreadingHTTPServer((ip, args.port), handler)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            log(f"media: youtube streamlink fallback HLS proxy server at {local_url}")
            return MediaSession(local_url=local_url, mime_type=mime, title=title, is_vod=False,
                                meta=None, httpd=httpd, cleanups=cleanups)

        return None
