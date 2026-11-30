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
)
from ..media.probe import fetch_playlist as _fetch_playlist, infer_quality_from_url, infer_all_qualities_from_url, probe
from ..core.codecs import codec_label
from ..core.source import Rendition, Source
from ..media.renditions import ladder as ladder_for
from ..media.renditions import playable
from ..servers.hls_proxy import (
    _kick_live,
    _kick_recording,
    _recording_among,
)
from ..utils import (
    _streamlink_cmd,
    streamlink_has_plugin,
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

    # the same Renditions the cast chooses from (resolvers/youtube._yt_rendition)
    from ..resolvers.youtube import _yt_rendition
    tree: Dict[int, Dict[int, List[Dict[str, Any]]]] = {}
    for f in info.get("formats") or []:
        if f.get("vcodec") in (None, "none") or f.get("acodec") not in (None, "none"):
            continue
        if not (f.get("url") and f.get("protocol") == "https" and f.get("height")):
            continue
        r = _yt_rendition(f)
        tree.setdefault(r.height, {}).setdefault(int(round(r.fps)), []).append({
            "codec": codec_label(r.vcodec),
            "vcodec": r.vcodec,
            "range": "HDR" if r.hdr else "SDR",
            "itag": f["format_id"],
            "tbr": round(r.bandwidth / 1_000_000, 1),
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
        if not streamlink_has_plugin(url):
            raise LookupError("no streamlink plugin")   # it would visit the page itself; skip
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


def _annotate_matrix(matrix: List[Dict[str, Any]], caps) -> List[Dict[str, Any]]:
    """The YouTube matrix with each option marked playable (or why not) for this device. The cached matrix
    is device-independent, so this builds a copy."""
    out = []
    for row in matrix:
        fpss = []
        for fp in row["fps"]:
            opts = []
            for o in fp["opts"]:
                ok, why = playable(Rendition(height=row["res"], vcodec=o.get("vcodec", "")), caps)
                opts.append(dict(o, playable=ok, why=why))
            fpss.append(dict(fp, opts=opts))
        out.append(dict(row, fps=fpss))
    return out


def resolve_qualities(
    qurl: str = "",
    raw_h: str = "",
    raw_urls: str = "",
    raw_lad: str = "",
    ldiag: str = "",
    caps=None,
) -> Dict[str, Any]:
    """Resolve quality options for sniffed URLs or page URL. With caps (the target device), every option
    says whether that device can play it; unplayable ones stay listed so they can still be forced."""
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

        if ladder:
            # the page's own player lists one stream per height
            src = Source(renditions=[Rendition(url=u, height=h, id=f"{h}p") for h, u in ladder.items()])
            n_found = len(src.renditions)
        else:
            # The same probe the cast uses (one fetcher, master discovery, DASH heights); media playlists
            # aren't fetched, since only the ladder matters here and a signed one may be single-use.
            src = probe(urls, hmap, probe_media=False)
            has_heights = any(r.height for r in src.renditions)
            n_found = len(src.renditions) if src.is_master or src.protocol == "dash" or (src.protocol == "file" and has_heights) else 0
            if not n_found:
                inferred = []
                seen_h = set()
                for u in urls:
                    for mh in infer_all_qualities_from_url(u):
                        if mh not in seen_h:
                            seen_h.add(mh)
                            rung_u = re.sub(r'/format/\d+', f'/format/{mh}', u) if '/format/' in u else u
                            inferred.append(Rendition(url=rung_u, height=mh, id=f"{mh}p"))
                    ih = infer_quality_from_url(u)
                    if ih and ih not in seen_h:
                        seen_h.add(ih)
                        inferred.append(Rendition(url=u, height=ih, id=f"{ih}p"))
                if inferred:
                    inferred.sort(key=lambda r: r.height, reverse=True)
                    src = Source(protocol="file", renditions=inferred)
                    n_found = len(inferred)
                else:
                    src = Source()
        rungs = ladder_for(src, caps)
        quals = [e["quality"] for e in rungs]
        quals.sort(key=_quality_rank, reverse=True)
        log(
            f"qualities: sniffed n={len(urls)} hdrs={list(hmap)} -> {n_found}"
            + (f" +page{sorted(ladder, reverse=True)}" if ladder else "")
            + f" [ldiag={ldiag[:130]}]"
        )
        if caps is not None and rungs:
            log("qualities: " + ", ".join(e["quality"] + ("" if e["playable"] else f" (no: {e['why']})") for e in rungs))
        return {"ok": True, "qualities": quals, "matrix": [], "renditions": rungs}

    m = stream_meta(qurl) if qurl else {"qualities": []}
    matrix = m.get("matrix", [])
    return {"ok": True, "qualities": m.get("qualities", []),
            "matrix": _annotate_matrix(matrix, caps) if caps is not None else matrix}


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


def describe_stream(media: str, hmap: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Describe one detected stream: duration, file size, protocol, castable, and quality resolution."""
    from ..media.probe import probe, infer_quality_from_url
    hmap = hmap or {}
    src = probe([media], hmap, probe_media=True, guess=False)
    tl = getattr(src, "timeline", None)
    dur = float(getattr(tl, "duration", 0) or 0)
    file_size = 0
    res = ""

    ih = infer_quality_from_url(media)
    if not ih and getattr(src, "renditions", None):
        for r in src.renditions:
            if getattr(r, "height", 0):
                ih = max(ih or 0, r.height)
    if ih:
        if ih >= 3840: res = "8K"
        elif ih >= 3000: res = "6K"
        elif ih >= 2500: res = "5K"
        elif ih >= 2000: res = "4K"
        elif ih >= 1400: res = "2K"
        elif ih >= 1000: res = "1080p"
        elif ih >= 700: res = "720p"
        elif ih >= 450: res = "480p"
        else: res = f"{ih}p"

    if src.protocol == "file":
        try:
            from ..media.probe import playlist_fetcher
            fh = dict(hmap or {})
            fh.setdefault("User-Agent", "Mozilla/5.0")
            resp = playlist_fetcher().fetch(media, headers=fh, timeout=5, range_header="bytes=0-8191")
            try:
                cr = resp.headers.get("Content-Range") or ""
                m_sz = re.search(r"/(\d+)", cr)
                if m_sz:
                    file_size = int(m_sz.group(1))
                else:
                    cl = resp.headers.get("Content-Length")
                    if cl and resp.status_code == 200:
                        file_size = int(cl)
                if dur <= 0:
                    chunk = resp.read(8192)
                    pos = chunk.find(b"mvhd")
                    if pos >= 4 and len(chunk) >= pos + 24:
                        version = chunk[pos + 4]
                        if version == 0 and len(chunk) >= pos + 24:
                            ts = int.from_bytes(chunk[pos + 16:pos + 20], "big")
                            mvhd_dur = int.from_bytes(chunk[pos + 20:pos + 24], "big")
                            if ts > 0 and mvhd_dur > 0:
                                dur = round(mvhd_dur / ts, 1)
                        elif version == 1 and len(chunk) >= pos + 36:
                            ts = int.from_bytes(chunk[pos + 24:pos + 28], "big")
                            mvhd_dur = int.from_bytes(chunk[pos + 28:pos + 36], "big")
                            if ts > 0 and mvhd_dur > 0:
                                dur = round(mvhd_dur / ts, 1)
            finally:
                resp.close()
        except Exception:
            pass

    return {
        "ok": True,
        "protocol": src.protocol,
        "castable": bool(src.castable),
        "kind": getattr(tl, "kind", "") or "",
        "duration": dur,
        "size": file_size,
        "res": res,
    }
