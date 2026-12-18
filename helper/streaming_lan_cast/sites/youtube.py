"""Site plugin and shared yt-dlp inspector for YouTube (youtube.com, youtu.be)."""

from collections import OrderedDict
import copy
import json
import logging
import re
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..config import NO_WINDOW
from ..core.source import Source
from ..utils import _ytdlp_cmd, _ytdlp_env, log
from .base import SitePlugin

_YT_INSPECT_TTL = 60.0
_YT_INSPECT_MAX = 32
_yt_cache: OrderedDict[str, Tuple[float, Dict[str, Any]]] = OrderedDict()
_yt_lock = threading.Lock()
_YT_ID_RE = re.compile(r"(?:[?&]v=|youtu\.be/|/(?:live|shorts|embed)/)([A-Za-z0-9_-]{11})(?:[/?&#]|$)")


def extract_youtube_id(url: str) -> str:
    """Extract the 11-character YouTube video ID from a watch/shorts/live/youtu.be URL, or ''."""
    m = _YT_ID_RE.search(url or "")
    return m.group(1) if m else ""


def _youtube_cache_key(url: str) -> str:
    vid = extract_youtube_id(url)
    return f"yt:{vid}" if vid else (url or "").split("#", 1)[0].strip()


def clear_youtube_cache() -> None:
    """Clear the cached yt-dlp YouTube inspection results (used by tests)."""
    with _yt_lock:
        _yt_cache.clear()


def _probe_hls_master_audio(hls_url: str, headers: Optional[Dict[str, str]] = None, default: str = "muxed") -> str:
    """Inspect an HLS master playlist for #EXT-X-MEDIA:TYPE=AUDIO to tell separate vs muxed audio."""
    if not hls_url:
        return default
    try:
        from ..media.probe import fetch_playlist
        txt = fetch_playlist(hls_url, headers or {"User-Agent": "Mozilla/5.0"}, timeout=4)
        if not txt:
            return default
        if re.search(r"#EXT-X-MEDIA:[^\n]*TYPE=AUDIO", txt, re.I):
            return "separate"
        return "muxed"
    except Exception:
        return default


def inspect_youtube(url: str, bypass_cache: bool = False) -> Optional[Dict[str, Any]]:
    """Run `yt-dlp -J` once (cached ~60s per video ID) and categorize YouTube state & formats.

    Returns a dict with:
      yt_state: 'vod' | 'ended_live' | 'live' | 'upcoming'
      title, author, duration, hls_master, hls_audio, has_direct,
      muxed_mp4, mp4_videos, avc_videos, webm_videos, all_videos,
      mp4a_audios, opus_audios, all_audios, urls_by_itag, info
    or None if yt-dlp is unavailable or fails.
    """
    key = _youtube_cache_key(url)
    now = time.monotonic()
    if not bypass_cache and key:
        with _yt_lock:
            hit = _yt_cache.get(key)
            if hit and (now - hit[0]) < _YT_INSPECT_TTL:
                _yt_cache.move_to_end(key)
                return copy.deepcopy(hit[1])

    cmd = _ytdlp_cmd()
    if not cmd:
        return None
    try:
        out = subprocess.run(
            cmd + ["-J", "--no-warnings", "--no-playlist", "--", url],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=45,
            env=_ytdlp_env(),
            creationflags=NO_WINDOW,
        )
        info = json.loads(out.stdout or "")
    except Exception as e:
        log(f"youtube: yt-dlp inspect failed: {type(e).__name__}: {str(e)[:80]}")
        return None
    if not isinstance(info, dict):
        return None

    formats = info.get("formats") or []
    live_status = info.get("live_status")
    is_live = bool(info.get("is_live"))
    is_upcoming = bool(info.get("is_upcoming")) or live_status == "is_upcoming"
    if is_upcoming:
        yt_state = "upcoming"
    elif is_live or live_status == "is_live":
        yt_state = "live"
    elif live_status in ("was_live", "post_live"):
        yt_state = "ended_live"
    else:
        yt_state = "vod"

    hls_master = ""
    for f in formats:
        m_url = f.get("manifest_url") or ""
        if m_url and "m3u8" in m_url:
            hls_master = m_url
            break
    if not hls_master:
        m_top = info.get("manifest_url") or ""
        if m_top and "m3u8" in m_top:
            hls_master = m_top

    hls_audio = ""
    if hls_master:
        m3u8_fmts = [
            f for f in formats
            if "m3u8" in (f.get("protocol") or "").lower() or "m3u8" in (f.get("manifest_url") or "").lower()
        ]
        if any(f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none") for f in m3u8_fmts) or any(
            f.get("vcodec") not in (None, "none") and f.get("acodec") in (None, "none") for f in m3u8_fmts
        ):
            hls_audio = "separate"
        elif any(f.get("vcodec") not in (None, "none") and f.get("acodec") not in (None, "none") for f in m3u8_fmts):
            hls_audio = "muxed"

    muxed_mp4: List[Dict[str, Any]] = []
    mp4_videos: List[Dict[str, Any]] = []
    avc_videos: List[Dict[str, Any]] = []
    webm_videos: List[Dict[str, Any]] = []
    all_videos: List[Dict[str, Any]] = []
    mp4a_audios: List[Dict[str, Any]] = []
    opus_audios: List[Dict[str, Any]] = []
    all_audios: List[Dict[str, Any]] = []
    urls_by_itag: Dict[str, str] = {}
    protos: Dict[str, int] = {}

    for f in formats:
        proto = f.get("protocol") or "?"
        protos[proto] = protos.get(proto, 0) + 1
        u = f.get("url") or ""
        if not (u and proto == "https"):
            continue
        fid = f.get("format_id")
        if fid:
            urls_by_itag[str(fid)] = u
        vc = f.get("vcodec") or ""
        ac = f.get("acodec") or ""
        v_none = vc in ("", "none")
        a_none = ac in ("", "none")
        if not v_none and not a_none:
            if (f.get("ext") or "").lower() == "mp4" or vc.startswith("avc"):
                muxed_mp4.append(f)
        elif not v_none and a_none and (f.get("height") or 0) > 0:
            all_videos.append(f)
            if vc.startswith(("av01", "avc")):
                mp4_videos.append(f)
                if vc.startswith("avc"):
                    avc_videos.append(f)
            elif vc.startswith(("vp9", "vp09", "vp8")):
                webm_videos.append(f)
        elif v_none and not a_none:
            all_audios.append(f)
            if ac.startswith("mp4a"):
                mp4a_audios.append(f)
            else:
                opus_audios.append(f)

    has_direct = bool(mp4_videos and (mp4a_audios or opus_audios))
    try:
        duration = float(info.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0

    log(
        f"youtube: yt-dlp yt_state={yt_state} live_status={live_status} is_live={is_live} "
        f"duration={info.get('duration')} formats={protos} hls_master={'yes' if hls_master else 'no'}"
    )

    result: Dict[str, Any] = {
        "yt_state": yt_state,
        "title": (info.get("title") or "").strip(),
        "author": (info.get("uploader") or info.get("channel") or "").strip(),
        "duration": duration,
        "hls_master": hls_master,
        "hls_audio": hls_audio,
        "has_direct": has_direct,
        "muxed_mp4": muxed_mp4,
        "mp4_videos": mp4_videos,
        "avc_videos": avc_videos,
        "webm_videos": webm_videos,
        "all_videos": all_videos,
        "mp4a_audios": mp4a_audios,
        "opus_audios": opus_audios,
        "all_audios": all_audios,
        "urls_by_itag": urls_by_itag,
        "info": info,
    }
    if key:
        with _yt_lock:
            _yt_cache[key] = (time.monotonic(), copy.deepcopy(result))
            _yt_cache.move_to_end(key)
            while len(_yt_cache) > _YT_INSPECT_MAX:
                _yt_cache.popitem(last=False)
    return result


class YouTubePlugin(SitePlugin):
    id: str = "youtube"
    domains: List[str] = ["youtube.com", "youtu.be"]

    @property
    def default_site_allow(self) -> List[str]:
        return ["player", "reads-ahead", "downloads"]

    def resolve_source(
        self,
        url: str,
        headers: Dict[str, str],
        caps: Any,
        quality: str = "best",
        extra: Optional[Dict[str, Any]] = None,
    ) -> Optional[List[Source]]:
        from ..resolvers.youtube import YouTubeResolver
        return YouTubeResolver.resolve(url, hmap=headers, caps=caps, quality=quality, extra=extra)

    def extract_metadata(self, page_url: str) -> Dict[str, Any]:
        """Extracts YouTube thumbnail, title, and author for Cast/receiver display."""
        meta: Dict[str, Any] = {}
        vid = extract_youtube_id(page_url or "")
        if vid:
            meta["img"] = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        try:
            from ..control.qualities import stream_meta
            sm = stream_meta(page_url)
            if sm.get("title"):
                meta["title"] = sm["title"]
            if sm.get("author"):
                meta["sub"] = sm["author"]
        except Exception:
            pass
        return meta

    def refresh_stream_urls(self, page_url: str, format_ids: List[str]) -> Dict[str, str]:
        """Fetch newly issued upstream DASH/HLS URLs for YouTube format IDs."""
        insp = inspect_youtube(page_url, bypass_cache=True)
        if not insp:
            return {}
        urls = insp.get("urls_by_itag") or {}
        return {str(fid): urls[str(fid)] for fid in format_ids if str(fid) in urls}
