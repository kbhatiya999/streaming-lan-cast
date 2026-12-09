"""YouTube resolver for Live, Post-Live, and Adaptive DASH VOD."""

import json
import logging
import os
import re
import subprocess
from typing import Dict, List, Optional

from ..config import NO_WINDOW
from ..core.codecs import audio_family, codec_family
from ..core.session import DeviceCaps
from ..core.source import Auth, Rendition, Source, Timeline
from ..media.renditions import COMPAT_FIRST, choose
from ..utils import _ytdlp_cmd, log
from .base import BaseResolver


def _resolve_youtube(page_url, caps=None, request="best", codecs="avc"):
    """yt-dlp resolve for a YouTube URL. Returns {'kind':'vod', 'video':url, 'audio':url, 'ua':ua,
    'height':h, ...} for a recorded video (streamlink only exposes 360p for those; yt-dlp reaches the
    DASH ladder), {'kind':'live'} for a live stream (kept on streamlink, which gives its 1080p HLS), or
    None when yt-dlp is unavailable / extraction fails. The video format is picked by
    media/renditions.choose against the device (caps) for request ('best', '720p', 'itag:137').
    codecs="avc" restricts the formats to H.264 (what the remux muxes into MPEG-TS); codecs="any" allows
    the mp4 codecs (AV1 preferred, then H.264) for a path that plays the DASH file as-is."""
    cmd = _ytdlp_cmd()
    if not cmd:
        return None
    try:
        out = subprocess.run(cmd + ["-J", "--no-warnings", "--no-playlist", "--", page_url],
                             stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45, creationflags=NO_WINDOW)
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
    _fmts = info.get("formats") or []
    _protos = {}
    for f in _fmts:
        _protos[f.get("protocol") or "?"] = _protos.get(f.get("protocol") or "?", 0) + 1
    log(f"youtube: yt-dlp live_status={info.get('live_status')} is_live={info.get('is_live')} "
        f"duration={info.get('duration')} formats={_protos} hls_master={'yes' if hls_master else 'no'}")
    if hls_master and (info.get("is_live") or info.get("live_status") == "is_live"):
        return {"kind": "live", "hls_url": hls_master, "title": info.get("title")}
    _has_direct = any(f.get("url") and f.get("protocol") == "https" for f in _fmts)
    if hls_master and info.get("live_status") in ("was_live", "post_live") and not _has_direct:
        # An ended live usually has the full DASH ladder and is cast like any video (as upstream did);
        # only one still without it (just ended, being processed) falls back to its HLS recording.
        return {"kind": "was_live", "hls_url": hls_master, "title": info.get("title"), "duration": info.get("duration")}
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

    vids = [f for f in fmts if _direct(f) and _vok(f)
            and f.get("acodec") in (None, "none") and (f.get("height") or 0) > 0]
    if not vids:
        return None
    by_id = {f"itag:{f.get('format_id')}": f for f in vids}
    src = Source(protocol="dash", url=page_url, renditions=[_yt_rendition(f) for f in vids])
    # as-is DASH: AV1 compresses best and the H.264 companion below covers a decoder that rejects it
    choice = choose(src, caps, request, prefer=("av1", "avc", "vp9") if codecs == "any" else COMPAT_FIRST)
    log(f"youtube: video {choice.describe()} of {len(vids)} {codecs} formats for {request}"
        + (" [FORCED]" if choice.forced else ""), logging.WARNING if choice.forced else logging.INFO)
    if not choice.rendition:
        return None
    v = by_id[choice.rendition.id]
    v_avc = None
    if codecs == "any":
        # the as-is DASH path needs mp4 audio too (opus rides WebM); the remux re-encodes to AAC anyway
        auds = [f for f in auds if (f.get("acodec") or "").startswith("mp4a")] or auds
        # companion H.264 rendition for the manifest: the player keeps a variant every TV decodes and
        # picks the best its hardware can actually play (an AV1 profile a decoder rejects would
        # otherwise leave no playable variant at all)
        avcs = [f for f in vids if (f.get("vcodec") or "").startswith("avc")]
        if avcs and not (v.get("vcodec") or "").startswith("avc"):
            # the best H.264 the device plays, no taller than the chosen video
            comp = choose(Source(renditions=[_yt_rendition(f) for f in avcs]), caps, f"{v.get('height')}p")
            v_avc = by_id.get(comp.rendition.id) if comp.rendition else None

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


def _yt_rendition(f):
    """A yt-dlp video-only format as a Rendition; id 'itag:NNN' is what the popup's quality menu sends."""
    return Rendition(url=f.get("url") or "", height=int(f.get("height") or 0), fps=float(f.get("fps") or 0),
                     bandwidth=int((f.get("tbr") or 0) * 1000), vcodec=codec_family(f.get("vcodec") or ""),
                     container=f.get("ext") or "", hdr=(f.get("dynamic_range") or "SDR") != "SDR",
                     id=f"itag:{f.get('format_id')}")


class YouTubeResolver(BaseResolver):
    """Resolves YouTube streams across all 3 lifecycle states (Live, Post-Live, Normal VOD)."""

    @property
    def name(self) -> str:
        return "youtube"

    def can_resolve(self, url: str, hmap: Optional[Dict[str, str]] = None) -> bool:
        clean = (url or "").lower()
        return "youtube.com" in clean or "youtu.be" in clean

    def resolve(
        self,
        url: str,
        hmap: Optional[Dict[str, str]] = None,
        caps: Optional[DeviceCaps] = None,
        quality: Optional[str] = None,
        extra: Optional[Dict] = None,
    ) -> List[Source]:
        from ..core.engine import _resolve_hls_url

        headers = dict(hmap or {})
        qsel = quality or "best"

        # Select codec preference based on receiver capabilities
        can_dash = caps.can_dash if caps else False
        codec_pref = "any" if can_dash else "avc"

        # 1. Resolve via yt-dlp (the format is chosen against the device by media/renditions)
        yt = _resolve_youtube(url, caps, qsel, codecs=codec_pref)
        if yt and yt.get("kind") == "vod":
            _v, _a, _va = yt.get("v") or {}, yt.get("a") or {}, yt.get("v_avc") or {}
            log(f"youtube: picked video itag={_v.get('format_id')} {_v.get('height')}p{_v.get('fps') or ''} "
                f"{_v.get('vcodec')} | audio itag={_a.get('format_id')} {_a.get('acodec')} | "
                f"h264 companion={'itag=' + str(_va.get('format_id')) + ' ' + str(_va.get('height')) + 'p' if _va else 'none'}")

        auth = Auth(headers=headers)

        def _hls(u, kind, resolver, title, low_latency=False, duration=0.0, refresh=None, audio="muxed", extras=None):
            ex = {"didl": "vod-or-clean", "page_url": url}
            if extras:
                ex.update(extras)
            return Source(protocol="hls", url=u, renditions=[Rendition(url=u, container="ts", id="source", audio=audio)],
                          timeline=Timeline(kind=kind, duration=duration, low_latency=low_latency),
                          auth=auth, resolver=resolver, title=title, refresh=refresh, extras=ex)

        # 2. YouTube Ended Live (Recorded broadcast VOD)
        if yt and yt.get("kind") == "was_live":
            hls_url = yt.get("hls_url")
            if hls_url:
                log("youtube: path = proxied HLS (recording of an ended live, no DASH ladder yet)")
                return [_hls(hls_url, "vod", "youtube-was-live", yt.get("title") or f"YouTube Ended Live: {url}",
                             duration=float(yt.get("duration") or 0.0), low_latency=False, audio="muxed")]

        # 3. YouTube Live Stream
        if yt and yt.get("kind") == "live":
            official_hls = yt.get("hls_url")

            # Streamlink gives the low-latency live profile that plays reliably on Cast (one muxed TS playlist)
            streamlink_resolved = _resolve_hls_url(url, qsel, headers, caps)

            def _refresh_live():
                res = self.resolve(url, hmap=headers, caps=caps, quality=quality, extra=extra)
                return res[0] if res else None

            # AirScreen can't pair the official master's separate audio; keep the warning
            _prof = getattr(caps, "profile", None) if caps else None
            demuxed_warn = (_prof is not None and not getattr(_prof, "hls_separate_audio", True))

            if streamlink_resolved:
                log("youtube: path = proxied HLS (live) from streamlink: one muxed TS playlist")
                primary_src = _hls(streamlink_resolved, "live", "youtube-live", yt.get("title") or f"YouTube Live: {url}",
                                   low_latency=True, audio="muxed", refresh=_refresh_live)
                if official_hls and official_hls != streamlink_resolved:
                    if demuxed_warn:
                        log(f"youtube: profile '{_prof.name}' can't play separate TS audio/video tracks "
                            f"(hls_separate_audio=False), and this HLS has them; expect a stall at t=0", logging.WARNING)
                    primary_src.alternates.append(
                        _hls(official_hls, "live", "youtube-live-official", f"YouTube Live (Official Master): {url}",
                             low_latency=False, audio="separate", refresh=_refresh_live))
                return [primary_src]
            elif official_hls:
                log("youtube: streamlink could not resolve the live stream; using the official master "
                    "(separate audio renditions)", logging.WARNING)
                if demuxed_warn:
                    log(f"youtube: profile '{_prof.name}' can't play separate TS audio/video tracks "
                        f"(hls_separate_audio=False), and this HLS has them; expect a stall at t=0", logging.WARNING)
                return [_hls(official_hls, "live", "youtube-live-official", f"YouTube Live (Official Master): {url}",
                             low_latency=False, audio="separate", refresh=_refresh_live)]

        # 4. YouTube Normal VOD (Adaptive DASH)
        if yt and yt.get("kind") == "vod":
            a = yt.get("a") or {}
            a_url = yt.get("audio") or a.get("url")

            def _rendition(f):
                fid = f.get("format_id")
                return Rendition(url=f.get("url") or "", height=int(f.get("height") or 0),
                                 fps=float(f.get("fps") or 0), bandwidth=int((f.get("tbr") or 0) * 1000),
                                 vcodec=codec_family(f.get("vcodec") or ""), acodec=audio_family(a.get("acodec") or ""),
                                 container=f.get("ext") or "", audio="separate", audio_url=a_url,
                                 id=f"itag:{fid}" if fid else "")

            v = dict(yt.get("v") or {})
            v.setdefault("url", yt.get("video"))
            renditions = [_rendition(v)]
            if yt.get("v_avc"):
                renditions.append(_rendition(yt["v_avc"]))   # the H.264 companion every TV decodes

            def _refresh_vod():
                res = self.resolve(url, hmap=headers, caps=caps, quality=quality, extra=extra)
                return res[0] if res else None

            def _downloader(dest_path: str):
                cmd = _ytdlp_cmd()
                if not cmd:
                    return None
                fmt = yt.get("fmt") or "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
                dl_cmd = cmd + [
                    "-f", fmt,
                    "--no-part",
                    "--no-warnings",
                    "--concurrent-fragments", "8",
                    "-o", dest_path,
                    "--", url
                ]
                return subprocess.Popen(dl_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)

            ex = {"didl": "vod-or-clean", "page_url": url, "yt": yt}
            return [Source(protocol="dash", url=url, renditions=renditions,
                           timeline=Timeline(kind="vod", duration=float(yt.get("duration") or 0.0)),
                           auth=auth, resolver="youtube-vod", title=yt.get("title") or f"YouTube: {url}",
                           refresh=_refresh_vod, downloader=_downloader, extras=ex)]

        # 5. Fallback if yt-dlp unavailable or failed: Streamlink resolution
        sl_resolved = _resolve_hls_url(url, qsel, headers, caps)
        if sl_resolved:
            log("youtube: streamlink fallback")
            return [_hls(sl_resolved, "live", "youtube-streamlink-fallback", f"YouTube (Streamlink): {url}", low_latency=True)]

        log(f"youtube: unable to resolve stream for {url}", logging.WARNING)
        return []
