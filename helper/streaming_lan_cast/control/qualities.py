"""Media quality, metadata probing, and recording resolution for the control daemon."""

from collections import OrderedDict
import json
import re
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..config import (
    NO_WINDOW,
)
from ..core.engine import (
    _quality_rank,
    _safe_quality,
    _yt_codec_family,
)
from ..servers import (
    _resolve_sniffed_master,
)
from ..servers.hls_proxy import (
    _fetch_playlist,
    _kick_live,
    _kick_recording,
    _mpd_video_heights,
    _recording_among,
)
from ..utils import (
    _streamlink_cmd,
    _ytdlp_cmd,
    log,
)

_meta_cache = OrderedDict()
_META_CACHE_MAX = 64
_meta_lock = threading.Lock()


def _youtube_meta(url: str) -> Optional[Dict[str, Any]]:
    """{title, author, qualities, matrix} for a YouTube VOD via yt-dlp.
    Returns None for live streams or on failure so caller can fall back."""
    cmd = _ytdlp_cmd()
    if not cmd:
        return None
    try:
        out = subprocess.run(
            cmd + ["-J", "--no-warnings", "--no-playlist", "--", url],
            capture_output=True,
            text=True,
            timeout=45,
            creationflags=NO_WINDOW,
        )
        info = json.loads(out.stdout or "")
    except Exception:
        return None

    if not isinstance(info, dict) or info.get("is_live"):
        return None

    tree: Dict[int, Dict[int, List[Dict[str, Any]]]] = {}
    for f in info.get("formats") or []:
        if f.get("vcodec") in (None, "none") or f.get("acodec") not in (None, "none"):
            continue
        if not (f.get("url") and f.get("protocol") == "https" and f.get("height")):
            continue
        rng = "HDR" if "HDR" in (f.get("dynamic_range") or "").upper() else "SDR"
        tree.setdefault(f["height"], {}).setdefault(int(f.get("fps") or 0), []).append({
            "codec": _yt_codec_family(f.get("vcodec")),
            "range": rng,
            "itag": f["format_id"],
            "tbr": round((f.get("tbr") or 0) / 1000, 1),
        })

    cr = {"AV1": 2, "H.264": 1, "VP9": 0}
    matrix = []
    for h in sorted(tree, reverse=True):
        fpss = [
            {
                "fps": fp,
                "opts": sorted(
                    tree[h][fp],
                    key=lambda o: (-cr.get(o["codec"], 0), o["range"] != "SDR", -o["tbr"]),
                ),
            }
            for fp in sorted(tree[h], reverse=True)
        ]
        matrix.append({"res": h, "fps": fpss})

    return {
        "title": (info.get("title") or "").strip(),
        "author": (info.get("uploader") or "").strip(),
        "qualities": [f"{r['res']}p" for r in matrix],
        "matrix": matrix,
    }


def stream_meta(url: str) -> Dict[str, Any]:
    """Return {title, author, qualities[]} for a stream page URL (cached 90s)."""
    now = time.time()
    with _meta_lock:
        c = _meta_cache.get(url)
        if c and now - c[0] < 90:
            return c[1]

    if "youtube.com" in url or "youtu.be" in url:
        ym = _youtube_meta(url)
        if ym is not None:
            with _meta_lock:
                _meta_cache[url] = (now, ym)
                _meta_cache.move_to_end(url)
                while len(_meta_cache) > _META_CACHE_MAX:
                    _meta_cache.popitem(last=False)
            return ym

    meta: Dict[str, Any] = {"title": "", "author": "", "qualities": []}
    try:
        out = subprocess.run(
            _streamlink_cmd("--json", "--", url),
            capture_output=True,
            text=True,
            creationflags=NO_WINDOW,
            timeout=25,
        )
        data = json.loads(out.stdout or "{}")
        md = data.get("metadata") or {}
        meta["title"] = (md.get("title") or "").strip()
        meta["author"] = (md.get("author") or "").strip()
        streams = data.get("streams") or {}
        qs = [
            q
            for q in streams
            if q not in ("best", "worst", "best-unfiltered", "worst-unfiltered")
        ]
        qs.sort(key=_quality_rank, reverse=True)
        meta["qualities"] = qs
    except Exception:
        pass

    with _meta_lock:
        _meta_cache[url] = (now, meta)
        _meta_cache.move_to_end(url)
        while len(_meta_cache) > _META_CACHE_MAX:
            _meta_cache.popitem(last=False)
    return meta


def fetch_stream_title(url: str) -> str:
    """Return display string for the stream (title - author) or empty."""
    m = stream_meta(url)
    title, author = m.get("title", ""), m.get("author", "")
    if title and author and author.lower() not in title.lower():
        return f"{title} - {author}"
    return title or author


def resolve_qualities(
    qurl: str = "",
    raw_h: str = "",
    raw_urls: str = "",
    raw_lad: str = "",
    ldiag: str = "",
) -> Dict[str, Any]:
    """Resolve quality options for sniffed URLs or page URL."""
    if raw_h or raw_urls or raw_lad:
        try:
            hmap = json.loads(raw_h) if raw_h else {}
        except Exception:
            hmap = {}
        if not isinstance(hmap, dict):
            hmap = {}

        try:
            urls = json.loads(raw_urls) if raw_urls else []
        except Exception:
            urls = []
        urls = [u for u in urls if isinstance(u, str)] if isinstance(urls, list) else []
        if not urls and qurl:
            urls = [qurl]

        log("qualities: names=" + ", ".join(u.split("?")[0].rsplit("/", 1)[-1][:44] for u in urls[:24]))

        try:
            ladder = {int(k): v for k, v in (json.loads(raw_lad) or {}).items()} if raw_lad else {}
        except Exception:
            ladder = {}

        by_h: Dict[int, str] = {}
        vs: List[Dict[str, Any]] = []

        if not ladder:
            probed: Dict[str, str] = {}
            _first = urls[0] if urls else ""
            if _first and not _first.split("?")[0].lower().endswith((".m3u8", ".m3u")):
                probed[_first] = _fetch_playlist(_first, hmap)
            if probed.get(_first) and "<MPD" in probed[_first]:
                for hgt in _mpd_video_heights(probed[_first]):
                    by_h[hgt] = f"{hgt}p"
            else:
                _mu, vs, _t = _resolve_sniffed_master(urls, hmap)
                for v in vs:
                    mm = re.match(r"(\d+)", v.get("quality", ""))
                    if mm:
                        by_h[int(mm.group(1))] = v["quality"]
                if not by_h:
                    for _u in urls:
                        _t2 = probed[_u] if _u in probed else _fetch_playlist(_u, hmap)
                        if _t2 and "<MPD" in _t2:
                            for hgt in _mpd_video_heights(_t2):
                                by_h[hgt] = f"{hgt}p"
                            break

        for hgt in ladder:
            by_h.setdefault(hgt, f"{hgt}p")

        quals = [by_h[hgt] for hgt in sorted(by_h, reverse=True)] or [v["quality"] for v in vs]
        log(
            f"qualities: sniffed n={len(urls)} hdrs={list(hmap)} -> {len(vs)}"
            + (f" +page{sorted(ladder, reverse=True)}" if ladder else "")
            + f" [ldiag={ldiag[:130]}]"
        )
        return {"ok": True, "qualities": quals, "matrix": []}

    m = stream_meta(qurl) if qurl else {"qualities": []}
    return {"ok": True, "qualities": m.get("qualities", []), "matrix": m.get("matrix", [])}


def resolve_recording(
    urls_raw: str = "",
    page: str = "",
    quality: str = "best",
    raw_h: str = "",
    rec_cache: Optional[Dict[str, Tuple[str, float]]] = None,
) -> Dict[str, Any]:
    """Find the recording playlist among sniffed URLs or query Kick API."""
    if rec_cache is None:
        rec_cache = {}

    try:
        urls = json.loads(urls_raw or "[]")
    except Exception:
        urls = []
    urls = [u for u in urls if isinstance(u, str) and u.startswith(("http://", "https://"))][:6]

    clean_quality = _safe_quality(quality)

    if not urls:
        rec = _kick_recording(page, clean_quality) if "kick.com" in page else ""
        return {"ok": True, "rec": rec, "live": _kick_live(page)}

    try:
        hmap = json.loads(raw_h or "{}")
    except Exception:
        hmap = {}
    if not isinstance(hmap, dict):
        hmap = {}

    key = clean_quality + "\n" + "\n".join(sorted(urls))
    hit = rec_cache.get(key)
    if hit and time.time() - hit[1] < 300:
        return {"ok": True, "rec": hit[0], "live": _kick_live(page)}

    rec = _recording_among(urls, lambda u: _fetch_playlist(u, hmap), clean_quality)
    if not rec and "kick.com" in page:
        rec = _kick_recording(page, clean_quality)

    rec_cache[key] = (rec, time.time())
    while len(rec_cache) > 24:
        rec_cache.pop(next(iter(rec_cache)))

    log(f"recording: {'resolved' if rec else 'none'} among {len(urls)} sniffed playlist(s)")
    return {"ok": True, "rec": rec, "live": _kick_live(page)}
