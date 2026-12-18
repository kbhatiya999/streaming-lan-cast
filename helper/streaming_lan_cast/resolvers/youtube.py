"""YouTube resolver for Live, Ended-Live (DVR/VOD), Normal VOD, and Upcoming Premieres."""

import logging
import subprocess
from typing import Dict, List, Optional

from ..config import NO_WINDOW
from ..core.codecs import audio_family, codec_family
from ..core.session import DeviceCaps
from ..core.source import Auth, Rendition, Source, Timeline
from ..media.renditions import COMPAT_FIRST, choose
from ..sites.youtube import _probe_hls_master_audio, inspect_youtube
from ..utils import _ytdlp_cmd, _ytdlp_env, log
from .base import BaseResolver


def _audio_rank(f: dict):
    """Rank audio tracks: original language first, non-DRC preferred, highest bitrate."""
    note = (f.get("format_note") or "").lower()
    fid = str(f.get("format_id") or "")
    return (
        f.get("language_preference") or 0,
        1 if "original" in note else 0,
        0 if "-drc" in fid else 1,
        f.get("tbr") or 0,
    )


def _resolve_youtube(page_url, caps=None, request="best", codecs="avc", bypass_cache=False):
    """yt-dlp resolve for a YouTube URL across all 4 states (vod, ended_live, live, upcoming)."""
    insp = inspect_youtube(page_url, bypass_cache=bypass_cache)
    if not insp:
        return None

    yt_state = insp["yt_state"]
    if yt_state == "upcoming":
        return {"kind": "upcoming", "yt_state": "upcoming", "title": insp["title"]}

    if yt_state == "live":
        return {
            "kind": "live",
            "yt_state": "live",
            "hls_url": insp["hls_master"],
            "hls_audio": insp["hls_audio"],
            "title": insp["title"],
        }

    if yt_state == "ended_live" and not insp["has_direct"]:
        if insp["hls_master"]:
            return {
                "kind": "was_live",
                "yt_state": "ended_live",
                "hls_url": insp["hls_master"],
                "hls_audio": insp["hls_audio"],
                "title": insp["title"],
                "duration": insp["duration"],
            }
        return None

    vids = insp["avc_videos"] if codecs == "avc" else insp["mp4_videos"]
    if not vids:
        return None

    # Always prefer mp4a AAC audio (avoids Opus re-encoding in remux/preview) unless absent
    auds = insp["mp4a_audios"] or insp["all_audios"]
    if not auds:
        return None

    by_id = {f"itag:{f.get('format_id')}": f for f in vids}
    src = Source(protocol="dash", url=page_url, renditions=[_yt_rendition(f) for f in vids])
    choice = choose(src, caps, request, prefer=("av1", "avc", "vp9") if codecs == "any" else COMPAT_FIRST)
    log(
        f"youtube: video {choice.describe()} of {len(vids)} {codecs} formats for {request}"
        + (" [FORCED]" if choice.forced else ""),
        logging.WARNING if choice.forced else logging.INFO,
    )
    if not choice.rendition:
        return None

    v = dict(by_id[choice.rendition.id])
    v_avc = None
    if codecs == "any" and insp["avc_videos"] and not (v.get("vcodec") or "").startswith("avc"):
        avc_by_id = {f"itag:{f.get('format_id')}": f for f in insp["avc_videos"]}
        comp = choose(
            Source(renditions=[_yt_rendition(f) for f in insp["avc_videos"]]),
            caps,
            f"{v.get('height')}p",
        )
        if comp.rendition and comp.rendition.id in avc_by_id:
            v_avc = dict(avc_by_id[comp.rendition.id])

    a = dict(max(auds, key=_audio_rank))
    ua = (v.get("http_headers") or {}).get("User-Agent") or "Mozilla/5.0"
    prog = None
    if insp["muxed_mp4"]:
        prog = dict(max(insp["muxed_mp4"], key=lambda f: (int(f.get("height") or 0), f.get("tbr") or 0)))

    return {
        "kind": "vod",
        "yt_state": yt_state,
        "video": v["url"],
        "audio": a["url"],
        "ua": ua,
        "height": v.get("height"),
        "v": v,
        "a": a,
        "v_avc": v_avc,
        "vids": [dict(f) for f in vids],
        "progressive": prog,
        "duration": insp["duration"],
        "title": insp["title"],
        "fmt": (
            f"{v.get('format_id')}+{a.get('format_id')}"
            if v.get("format_id") and a.get("format_id")
            else ""
        ),
    }


def _yt_rendition(f):
    """A yt-dlp video-only format as a Rendition; id 'itag:NNN' is what the popup's quality menu sends."""
    return Rendition(
        url=f.get("url") or "",
        height=int(f.get("height") or 0),
        fps=float(f.get("fps") or 0),
        bandwidth=int((f.get("tbr") or 0) * 1000),
        vcodec=codec_family(f.get("vcodec") or ""),
        container=f.get("ext") or "",
        hdr=(f.get("dynamic_range") or "SDR") != "SDR",
        id=f"itag:{f.get('format_id')}",
    )


class YouTubeResolver(BaseResolver):
    """Resolves YouTube streams across all 4 states (Live, Ended-Live, VOD, Upcoming)."""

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
        bypass = bool(extra and extra.get("bypass_cache"))

        # 1. Resolve via yt-dlp (the format is chosen against the device by media/renditions)
        if bypass:
            yt = _resolve_youtube(url, caps, qsel, codecs=codec_pref, bypass_cache=True)
        else:
            yt = _resolve_youtube(url, caps, qsel, codecs=codec_pref)

        if yt and yt.get("kind") == "vod":
            _v, _a, _va = yt.get("v") or {}, yt.get("a") or {}, yt.get("v_avc") or {}
            log(
                f"youtube: picked video itag={_v.get('format_id')} {_v.get('height')}p{_v.get('fps') or ''} "
                f"{_v.get('vcodec')} | audio itag={_a.get('format_id')} {_a.get('acodec')} | "
                f"h264 companion={'itag=' + str(_va.get('format_id')) + ' ' + str(_va.get('height')) + 'p' if _va else 'none'}"
            )

        auth = Auth(headers=headers)

        def _hls(u, kind, resolver, title, low_latency=False, duration=0.0, refresh=None, audio="muxed", extras=None):
            ex = {"didl": "vod-or-clean", "page_url": url}
            if extras:
                ex.update(extras)
            return Source(
                protocol="hls",
                url=u,
                renditions=[Rendition(url=u, container="ts", id="source", audio=audio)],
                timeline=Timeline(kind=kind, duration=duration, low_latency=low_latency),
                auth=auth,
                resolver=resolver,
                title=title,
                refresh=refresh,
                extras=ex,
            )

        # 1b. YouTube Upcoming Premiere / Scheduled Stream
        if yt and yt.get("kind") == "upcoming":
            log("youtube: stream is upcoming/scheduled; not castable yet")
            return [
                Source(
                    protocol="hls",
                    url=url,
                    timeline=Timeline(kind="unknown"),
                    auth=auth,
                    resolver="youtube-upcoming",
                    title=yt.get("title") or f"YouTube Upcoming: {url}",
                    castable=False,
                    reason="upcoming",
                    extras={"page_url": url, "yt_state": "upcoming"},
                )
            ]

        # 2. YouTube Ended Live (Recorded broadcast VOD without DASH ladder yet)
        if yt and yt.get("kind") == "was_live":
            hls_url = yt.get("hls_url")
            if hls_url:
                def _refresh_ended_live():
                    ex = dict(extra or {})
                    ex["bypass_cache"] = True
                    res = self.resolve(url, hmap=headers, caps=caps, quality=quality, extra=ex)
                    return res[0] if res else None

                audio_layout = _probe_hls_master_audio(hls_url, headers, default=yt.get("hls_audio") or "separate")
                log(f"youtube: path = proxied HLS (ended_live VOD, audio={audio_layout})")
                return [
                    _hls(
                        hls_url,
                        "vod",
                        "youtube-was-live",
                        yt.get("title") or f"YouTube Ended Live: {url}",
                        duration=float(yt.get("duration") or 0.0),
                        low_latency=False,
                        audio=audio_layout,
                        refresh=_refresh_ended_live,
                        extras={"yt_state": "ended_live"},
                    )
                ]

        # 3. YouTube Live Stream
        if yt and yt.get("kind") == "live":
            official_hls = yt.get("hls_url")
            streamlink_resolved = _resolve_hls_url(url, qsel, headers, caps)

            def _refresh_live():
                ex = dict(extra or {})
                ex["bypass_cache"] = True
                res = self.resolve(url, hmap=headers, caps=caps, quality=quality, extra=ex)
                return res[0] if res else None

            _prof = getattr(caps, "profile", None) if caps else None
            demuxed_warn = _prof is not None and not getattr(_prof, "hls_separate_audio", True)

            if streamlink_resolved:
                log("youtube: path = proxied HLS (live) from streamlink: one muxed TS playlist")
                primary_src = _hls(
                    streamlink_resolved,
                    "live",
                    "youtube-live",
                    yt.get("title") or f"YouTube Live: {url}",
                    low_latency=True,
                    audio="muxed",
                    refresh=_refresh_live,
                    extras={"yt_state": "live"},
                )
                if official_hls and official_hls != streamlink_resolved:
                    alt_audio = yt.get("hls_audio") or "separate"
                    if demuxed_warn and alt_audio == "separate":
                        log(
                            f"youtube: profile '{_prof.name}' can't play separate TS audio/video tracks "
                            f"(hls_separate_audio=False), and this HLS has them; expect a stall at t=0",
                            logging.WARNING,
                        )
                    primary_src.alternates.append(
                        _hls(
                            official_hls,
                            "live",
                            "youtube-live-official",
                            f"YouTube Live (Official Master): {url}",
                            low_latency=False,
                            audio=alt_audio,
                            refresh=_refresh_live,
                            extras={"yt_state": "live"},
                        )
                    )
                return [primary_src]
            elif official_hls:
                alt_audio = _probe_hls_master_audio(official_hls, headers, default=yt.get("hls_audio") or "separate")
                log(
                    f"youtube: streamlink could not resolve the live stream; using the official master "
                    f"(audio={alt_audio})",
                    logging.WARNING,
                )
                if demuxed_warn and alt_audio == "separate":
                    log(
                        f"youtube: profile '{_prof.name}' can't play separate TS audio/video tracks "
                        f"(hls_separate_audio=False), and this HLS has them; expect a stall at t=0",
                        logging.WARNING,
                    )
                return [
                    _hls(
                        official_hls,
                        "live",
                        "youtube-live-official",
                        f"YouTube Live (Official Master): {url}",
                        low_latency=False,
                        audio=alt_audio,
                        refresh=_refresh_live,
                        extras={"yt_state": "live"},
                    )
                ]

        # 4. YouTube Normal VOD / Ended-Live with Direct DASH
        if yt and yt.get("kind") == "vod":
            a = yt.get("a") or {}
            a_url = yt.get("audio") or a.get("url")

            def _rendition(f):
                fid = f.get("format_id")
                return Rendition(
                    url=f.get("url") or "",
                    height=int(f.get("height") or 0),
                    fps=float(f.get("fps") or 0),
                    bandwidth=int((f.get("tbr") or 0) * 1000),
                    vcodec=codec_family(f.get("vcodec") or ""),
                    acodec=audio_family(a.get("acodec") or ""),
                    container=f.get("ext") or "",
                    audio="separate",
                    audio_url=a_url,
                    id=f"itag:{fid}" if fid else "",
                )

            v = dict(yt.get("v") or {})
            v.setdefault("url", yt.get("video"))
            renditions = [_rendition(v)]
            seen_r = {(str(v.get("format_id") or ""), v.get("url") or "")}
            if yt.get("v_avc"):
                va = yt["v_avc"]
                k_va = (str(va.get("format_id") or ""), va.get("url") or "")
                if k_va not in seen_r:
                    seen_r.add(k_va)
                    renditions.append(_rendition(va))
            for cand_f in sorted(
                yt.get("vids") or [],
                key=lambda x: (int(x.get("height") or 0), float(x.get("fps") or 0), float(x.get("tbr") or 0)),
                reverse=True,
            ):
                k_cf = (str(cand_f.get("format_id") or ""), cand_f.get("url") or "")
                if k_cf not in seen_r:
                    seen_r.add(k_cf)
                    renditions.append(_rendition(cand_f))

            def _refresh_vod():
                ex = dict(extra or {})
                ex["bypass_cache"] = True
                res = self.resolve(url, hmap=headers, caps=caps, quality=quality, extra=ex)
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
                    "--", url,
                ]
                return subprocess.Popen(
                    dl_cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=_ytdlp_env(),
                    creationflags=NO_WINDOW,
                )

            ex = {
                "didl": "vod-or-clean",
                "page_url": url,
                "yt_state": yt.get("yt_state") or "vod",
                "yt": yt,
            }
            return [
                Source(
                    protocol="dash",
                    url=url,
                    renditions=renditions,
                    timeline=Timeline(kind="vod", duration=float(yt.get("duration") or 0.0)),
                    auth=auth,
                    resolver="youtube-vod",
                    title=yt.get("title") or f"YouTube: {url}",
                    refresh=_refresh_vod,
                    downloader=_downloader,
                    extras=ex,
                )
            ]

        # 5. Fallback if yt-dlp unavailable or failed (never reached for upcoming): Streamlink resolution
        sl_resolved = _resolve_hls_url(url, qsel, headers, caps)
        if sl_resolved:
            log("youtube: streamlink fallback")
            return [
                _hls(
                    sl_resolved,
                    "live",
                    "youtube-streamlink-fallback",
                    f"YouTube (Streamlink): {url}",
                    low_latency=True,
                    extras={"yt_state": "live"},
                )
            ]

        log(f"youtube: unable to resolve stream for {url}", logging.WARNING)
        return []
