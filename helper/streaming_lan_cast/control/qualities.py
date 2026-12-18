"""Media quality, metadata probing, and recording resolution for the control daemon."""

from collections import OrderedDict
import json
import logging
import re
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse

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
_url_check_cache: OrderedDict[Tuple[str, str], Tuple[float, bool]] = OrderedDict()
_ytdlp_fmt_cache: OrderedDict[str, Tuple[float, List[Rendition]]] = OrderedDict()


def _url_group_key(u: str) -> Tuple[str, str, str]:
    try:
        sp = urllib.parse.urlsplit(u)
        segs = [s for s in sp.path.split("/") if s]
        prefix = f"/{segs[0]}" if segs else "/"
        return (sp.scheme.lower(), sp.netloc.lower(), prefix.lower())
    except Exception:
        return ("", "", u)


def _check_media_url(url: str, hmap: Dict[str, str]) -> bool:
    """Fast Range: bytes=0-0 check via FetchClient; rejects HTML/login redirects and 4xx/5xx."""
    ref = ""
    for k, v in (hmap or {}).items():
        if k.lower() == "referer":
            ref = str(v or "")
            break
    key = (url, ref)
    now = time.time()
    with _meta_lock:
        hit = _url_check_cache.get(key)
        if hit and now - hit[0] < 120:
            _url_check_cache.move_to_end(key)
            return hit[1]

    ok = False
    try:
        from ..servers.fetch import FetchClient, NullPacer
        hdrs = dict(hmap or {})
        hdrs.setdefault("User-Agent", "Mozilla/5.0")
        client = FetchClient(pacer=NullPacer(max_bytes=65536), default_headers=hdrs)
        r = client.fetch(url, timeout=4.5, range_header="bytes=0-0")
        try:
            ct = (r.headers.get("Content-Type") or "").lower()
            ok = r.status_code in (200, 206) and "text/html" not in ct and "application/xhtml" not in ct
        finally:
            r.close()
    except Exception:
        ok = False

    with _meta_lock:
        _url_check_cache[key] = (now, ok)
        _url_check_cache.move_to_end(key)
        while len(_url_check_cache) > 128:
            _url_check_cache.popitem(last=False)
    return ok


def _ytdlp_formats(page_url: str, hmap: Dict[str, str]) -> List[Rendition]:
    """Extract combined video+audio formats for a generic watch page using yt-dlp -J."""
    cmd = _ytdlp_cmd()
    if not cmd or not page_url or not page_url.startswith(("http://", "https://")):
        return []
    now = time.time()
    with _meta_lock:
        hit = _ytdlp_fmt_cache.get(page_url)
        if hit and now - hit[0] < 120:
            _ytdlp_fmt_cache.move_to_end(page_url)
            return list(hit[1])

    ua = ""
    for k, v in (hmap or {}).items():
        if k.lower() == "user-agent" and v:
            ua = str(v)
            break
    run_cmd = cmd + ["-J", "--no-warnings", "--no-playlist"]
    if ua:
        run_cmd += ["--user-agent", ua]
    run_cmd += ["--", page_url]

    rends: List[Rendition] = []
    try:
        out = subprocess.run(
            run_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=18,
            creationflags=NO_WINDOW,
        )
        if out.returncode == 0 and out.stdout.strip():
            info = json.loads(out.stdout)
            fmts = info.get("formats") or []
            seen_h: Dict[int, Tuple[int, Rendition]] = {}
            for f in fmts:
                u = (f.get("url") or "").strip()
                if not u.startswith(("http://", "https://")):
                    continue
                vcodec = (f.get("vcodec") or "").lower()
                acodec = (f.get("acodec") or "").lower()
                # Skip video-only / audio-only elementary tracks for direct generic playback
                if vcodec == "none" or acodec == "none":
                    continue
                h = int(f.get("height") or 0)
                if h < 144:
                    continue
                ext = (f.get("ext") or "").lower()
                proto = (f.get("protocol") or "").lower()
                score = (2 if ext == "mp4" else 1) * 10 + (1 if proto in ("https", "http") else 0)
                prev = seen_h.get(h)
                if prev is None or score > prev[0]:
                    seen_h[h] = (
                        score,
                        Rendition(
                            url=u,
                            height=h,
                            container=ext or "mp4",
                            vcodec="" if vcodec in ("", "unknown") else vcodec,
                            id=f"{h}p",
                        ),
                    )
            rends = [pair[1] for _, pair in sorted(seen_h.items(), key=lambda kv: kv[0], reverse=True)]
        elif out.returncode != 0:
            err = (out.stderr or "").strip().replace("\n", " ")[:180]
            log(f"qualities: yt-dlp exit={out.returncode} for {page_url[:60]}: {err}", logging.DEBUG)
    except Exception as e:
        log(f"qualities: yt-dlp failed for {page_url[:60]}: {e}", logging.DEBUG)

    with _meta_lock:
        _ytdlp_fmt_cache[page_url] = (now, rends)
        _ytdlp_fmt_cache.move_to_end(page_url)
        while len(_ytdlp_fmt_cache) > 48:
            _ytdlp_fmt_cache.popitem(last=False)
    return list(rends)


def _youtube_meta(url: str) -> Optional[Dict[str, Any]]:
    """{title, author, qualities, matrix, yt_state} for a YouTube video via shared inspect_youtube().
    Returns None for active live streams (so caller hands off to streamlink) or on failure."""
    from ..sites.youtube import inspect_youtube
    from ..resolvers.youtube import _yt_rendition

    insp = inspect_youtube(url)
    if not insp:
        return None

    yt_state = insp["yt_state"]
    if yt_state == "upcoming":
        return {
            "title": insp["title"],
            "author": insp["author"],
            "qualities": [],
            "matrix": [],
            "yt_state": "upcoming",
            "upcoming": True,
        }
    if yt_state == "live":
        return None

    if yt_state == "ended_live" and not insp["has_direct"]:
        fmts = (insp.get("info") or {}).get("formats") or []
        seen_q = set()
        hls_quals: List[str] = []
        for f in fmts:
            proto = (f.get("protocol") or "").lower()
            if "m3u8" not in proto and "m3u8" not in (f.get("manifest_url") or "").lower():
                continue
            if f.get("vcodec") in (None, "none"):
                continue
            h = int(f.get("height") or 0)
            if h <= 0:
                continue
            fps = float(f.get("fps") or 0)
            ql = f"{h}p{int(round(fps))}" if fps > 30 else f"{h}p"
            if ql not in seen_q:
                seen_q.add(ql)
                hls_quals.append(ql)
        if not hls_quals and insp.get("hls_master"):
            pl_txt = _fetch_playlist(insp["hls_master"], {"User-Agent": "Mozilla/5.0"}, timeout=4)
            if pl_txt and "#EXT-X-STREAM-INF" in pl_txt:
                from ..servers.manifest.variants import parse_master_variants
                for v in parse_master_variants(insp["hls_master"], pl_txt):
                    ql = v.get("quality") or ""
                    if ql and ql not in seen_q:
                        seen_q.add(ql)
                        hls_quals.append(ql)
        hls_quals.sort(key=_quality_rank, reverse=True)
        return {
            "title": insp["title"],
            "author": insp["author"],
            "qualities": hls_quals,
            "matrix": [],
            "yt_state": "ended_live",
        }

    # Only list MP4-contained DASH formats (AV1/H.264) that DashMpd and RemuxHls actually serve;
    # exclude incompatible VP9/WebM formats. Fall back to muxed_mp4 only if no video-only MP4 exists.
    vid_candidates = insp["mp4_videos"] or insp["muxed_mp4"]
    tree: Dict[int, Dict[int, List[Dict[str, Any]]]] = {}
    for f in vid_candidates:
        r = _yt_rendition(f)
        if not r.height:
            continue
        tree.setdefault(r.height, {}).setdefault(int(round(r.fps)), []).append({
            "codec": codec_label(r.vcodec),
            "vcodec": r.vcodec,
            "range": "HDR" if r.hdr else "SDR",
            "itag": f["format_id"],
            "tbr": round(r.bandwidth / 1_000_000, 1),
        })

    cr = {"AV1": 2, "H.264": 1, "HEVC": 1, "VP9": 0}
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
        "title": insp["title"],
        "author": insp["author"],
        "qualities": [f"{r['res']}p" for r in matrix],
        "matrix": matrix,
        "yt_state": yt_state,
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
            if not ym.get("upcoming"):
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
            stdin=subprocess.DEVNULL,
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
    can_dash = getattr(caps, "can_dash", True) if caps is not None else True
    out = []
    for row in matrix:
        fpss = []
        for fp in row["fps"]:
            opts = []
            for o in fp["opts"]:
                vc = o.get("vcodec", "")
                ok, why = playable(Rendition(height=row["res"], vcodec=vc), caps)
                if ok and not can_dash and vc == "av1":
                    ok = False
                    why = "AV1 can't remux into MPEG-TS (use H.264 on this device)"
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
    page_url: str = "",
    validate: bool = False,
    ladder_download: bool = False,
    has_video: bool = False,
) -> Dict[str, Any]:
    """Resolve quality options for sniffed URLs or page URL. With caps (the target device), every option
    says whether that device can play it; unplayable ones stay listed so they can still be forced."""
    if raw_h or raw_urls or raw_lad or page_url:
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

        filter_ref = page_url or qurl
        from ..media.candidates import filter_candidate_urls
        urls = filter_candidate_urls(urls, page_url=filter_ref)

        log("qualities: names=" + ", ".join(u.split("?")[0].rsplit("/", 1)[-1][:44] for u in urls[:24]))

        try:
            ladder = {int(k): v for k, v in (json.loads(raw_lad) or {}).items()} if raw_lad else {}
        except Exception:
            ladder = {}
        if ladder:
            allowed_lad = set(filter_candidate_urls(list(ladder.values()), page_url=filter_ref))
            ladder = {h: u for h, u in ladder.items() if u in allowed_lad}

        had_invalid = False
        dead_groups = set()
        if validate and ladder:
            # Verify one highest-height sample per host+prefix group so auth-walled download links or
            # 403 canonical URLs do not masquerade as playable rungs.
            groups: Dict[Tuple[str, str, str], Tuple[int, str]] = {}
            for lh, lu in sorted(ladder.items(), reverse=True):
                gk = _url_group_key(lu)
                if gk not in groups:
                    groups[gk] = (lh, lu)
            valid_groups = set()
            for gk, (_lh, sample_u) in list(groups.items())[:3]:
                if _check_media_url(sample_u, hmap):
                    valid_groups.add(gk)
                else:
                    dead_groups.add(gk)
                    had_invalid = True
            ladder = {lh: lu for lh, lu in ladder.items() if _url_group_key(lu) in valid_groups}
            if dead_groups:
                urls = [u for u in urls if _url_group_key(u) not in dead_groups]
                log(f"qualities: discarded {len(dead_groups)} unplayable ladder group(s)", logging.INFO)

        if ladder:
            # the page's own player lists one stream per height
            src = Source(renditions=[Rendition(url=u, height=h, id=f"{h}p") for h, u in sorted(ladder.items(), reverse=True)])
            n_found = len(src.renditions)
        else:
            if validate and urls:
                # Filter out non-manifest file URLs that return HTML or 4xx before falling into probe()'s filename guesser
                kept_urls = []
                checked_groups: Dict[Tuple[str, str, str], bool] = {}
                for u in urls:
                    pl = urllib.parse.urlsplit(u).path.lower()
                    if pl.endswith((".m3u8", ".m3u", ".mpd")):
                        kept_urls.append(u)
                        continue
                    gk = _url_group_key(u)
                    if gk not in checked_groups:
                        if len(checked_groups) < 3:
                            ok = _check_media_url(u, hmap)
                            checked_groups[gk] = ok
                            if not ok:
                                had_invalid = True
                        else:
                            checked_groups[gk] = True
                    if checked_groups[gk]:
                        kept_urls.append(u)
                urls = kept_urls

            # The same probe the cast uses (one fetcher, master discovery, DASH heights); media playlists
            # aren't fetched, since only the ladder matters here and a signed one may be single-use.
            src = probe(urls, hmap, probe_media=False) if urls else Source()
            has_heights = any(r.height for r in src.renditions)
            n_found = len(src.renditions) if src.is_master or src.protocol == "dash" or (src.protocol == "file" and has_heights) else 0
            if not n_found and urls:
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

            if validate and (had_invalid or not n_found):
                resolve_page = page_url if page_url.startswith(("http://", "https://")) else (
                    qurl if qurl.startswith(("http://", "https://")) and not re.search(r"\.(?:mp4|m3u8|webm|mpd)(?:\?|$)", qurl, re.I) else ""
                )
                if resolve_page and (had_invalid or has_video or urls or ladder_download):
                    yt_rends = _ytdlp_formats(resolve_page, hmap)
                    if yt_rends:
                        # Prefer direct progressive MP4 formats when available (seekable + exact duration)
                        has_prog = any(r.container == "mp4" and ".m3u8" not in (r.url or "").lower() for r in yt_rends)
                        if not n_found or (has_prog and src.protocol == "hls"):
                            src = Source(protocol="file", renditions=yt_rends)
                            n_found = len(yt_rends)
                            log(f"qualities: yt-dlp resolved {n_found} rendition(s) for {resolve_page[:60]}", logging.INFO)

        rungs = ladder_for(src, caps)
        url_by_q: Dict[str, str] = {}
        resolved_ladder: Dict[str, str] = {}
        for r in src.renditions:
            if r.height and r.url and r.url.startswith(("http://", "https://")):
                url_by_q.setdefault(r.quality, r.url)
                resolved_ladder.setdefault(str(r.height), r.url)
        for e in rungs:
            ru = url_by_q.get(e["quality"])
            if ru:
                e["url"] = ru

        quals = [e["quality"] for e in rungs]
        quals.sort(key=_quality_rank, reverse=True)
        log(
            f"qualities: sniffed n={len(urls)} hdrs={list(hmap)} -> {n_found}"
            + (f" +page{sorted(ladder, reverse=True)}" if ladder else "")
            + f" [ldiag={ldiag[:130]}]"
        )
        if caps is not None and rungs:
            log("qualities: " + ", ".join(e["quality"] + ("" if e["playable"] else f" (no: {e['why']})") for e in rungs))
        out_q = {"ok": True, "qualities": quals, "matrix": [], "renditions": rungs, "ladder": resolved_ladder}
        if not getattr(src, "castable", True) and getattr(src, "reason", "") == "drm":
            out_q["drm"] = True
        return out_q

    m = stream_meta(qurl) if qurl else {"qualities": []}
    matrix = m.get("matrix", [])
    out = {
        "ok": True,
        "qualities": m.get("qualities", []),
        "matrix": _annotate_matrix(matrix, caps) if caps is not None else matrix,
    }
    if m.get("yt_state"):
        out["yt_state"] = m["yt_state"]
    if m.get("upcoming"):
        out["upcoming"] = True
    return out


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
    from ..sites import SiteRegistry
    site_plugin = SiteRegistry.resolve(page)

    if not urls:
        lookup = site_plugin.resolve_live_or_recording(page, clean_quality)
        return {"ok": True, "rec": lookup.get("rec") or "", "live": lookup.get("live")}

    try:
        hmap = json.loads(raw_h or "{}")
    except Exception:
        hmap = {}
    if not isinstance(hmap, dict):
        hmap = {}

    key = clean_quality + "\n" + "\n".join(sorted(urls))
    hit = rec_cache.get(key)
    if hit and time.time() - hit[1] < 300:
        lookup = site_plugin.resolve_live_or_recording(page, clean_quality)
        return {"ok": True, "rec": hit[0], "live": lookup.get("live")}

    rec = _recording_among(urls, lambda u: _fetch_playlist(u, hmap), clean_quality)
    if not rec:
        rec = site_plugin.resolve_live_or_recording(page, clean_quality).get("rec") or ""

    rec_cache[key] = (rec, time.time())
    while len(rec_cache) > 24:
        rec_cache.pop(next(iter(rec_cache)))

    log(f"recording: {'resolved' if rec else 'none'} among {len(urls)} sniffed playlist(s)")
    lookup = site_plugin.resolve_live_or_recording(page, clean_quality)
    return {"ok": True, "rec": rec, "live": lookup.get("live")}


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
