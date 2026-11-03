"""Variant selection, codec resolution, and quality ladder utilities."""

import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple, Union
import urllib.parse
import urllib.request

from ...utils import _redact_url, log

_VCODEC_ORDER = {"h264": 4, "av1": 3, "hevc": 2, "vp9": 1, "vp8": 1}
_MASTER_NAMES = ("index.m3u8", "master.m3u8", "playlist.m3u8")

try:
    _H264_MAXH = int(os.environ.get("SLC_H264_MAXH", "1088") or 1088)
except ValueError:
    _H264_MAXH = 1088


def codec_family(codecs: str) -> str:
    """Coarse video-codec family from an HLS/DASH CODECS string."""
    c = (codecs or "").lower()
    if "avc1" in c or "avc3" in c or "h264" in c:
        return "h264"
    if "hvc1" in c or "hev1" in c or "hevc" in c or "h265" in c:
        return "hevc"
    if "vp09" in c or "vp9" in c:
        return "vp9"
    if "av01" in c:
        return "av1"
    if "vp08" in c or "vp8" in c:
        return "vp8"
    return "other" if any(
        t and not t.startswith("mp4a") and not t.startswith("ec-3") and not t.startswith("ac-3")
        for t in c.split(",")
    ) else ""


def parse_master_variants(url: str, text: str) -> List[Dict[str, Any]]:
    """Parse video variants from an HLS master playlist body."""
    lines = text.splitlines()
    out = []
    for i, ln in enumerate(lines):
        if not ln.startswith("#EXT-X-STREAM-INF"):
            continue
        mres = re.search(r"RESOLUTION=\d+x(\d+)", ln)
        if not mres:
            continue
        mfps = re.search(r"FRAME-RATE=([\d.]+)", ln)
        mbw = re.search(r"BANDWIDTH=(\d+)", ln)
        mcod = re.search(r'CODECS="([^"]+)"', ln)
        uri = next((s.strip() for s in lines[i + 1:] if s.strip() and not s.strip().startswith("#")), "")
        if not uri:
            continue
        height = int(mres.group(1))
        fps = int(round(float(mfps.group(1)))) if mfps else 0
        codecs = mcod.group(1) if mcod else ""
        out.append({
            "quality": f"{height}p" + (str(fps) if fps > 30 else ""),
            "url": urllib.parse.urljoin(url, uri),
            "height": height,
            "bw": int(mbw.group(1)) if mbw else 0,
            "codecs": codecs,
            "vcodec": codec_family(codecs),
            "inf": ln.strip(),
        })

    best = {}
    for v in out:
        cur = best.get(v["quality"])
        key = (_VCODEC_ORDER.get(v["vcodec"], 0), v["bw"])
        if cur is None or key > (_VCODEC_ORDER.get(cur["vcodec"], 0), cur["bw"]):
            best[v["quality"]] = v
    return sorted(best.values(), key=lambda v: (v["height"], v["bw"]), reverse=True)


def master_url_candidates(url: str) -> List[str]:
    """Derive sibling- and parent-directory master playlist URLs for a media playlist URL."""
    sp = urllib.parse.urlsplit(url)
    cq = "&".join(kv for kv in sp.query.split("&") if kv and not kv.split("=", 1)[0].lower().startswith("_hls_"))
    base, _, fname = sp.path.rpartition("/")
    stem = fname[:-5] if fname.endswith(".m3u8") else fname
    parts = stem.split("-")
    stems = [f"{'-'.join(parts[:i])}.m3u8" for i in range(1, len(parts))][:3]
    mc = re.match(r"chunklist_.*_([a-z]+)$", stem)
    if mc:
        stems.insert(0, mc.group(1) + ".m3u8")
    dirs = [(base, stems + list(_MASTER_NAMES))]
    parent = base.rpartition("/")[0]
    if parent and parent != base:
        dirs.append((parent, [fname] + [n for n in _MASTER_NAMES if n != fname]))
    out, seen = [], set()
    for d, names in dirs:
        for nm in names:
            p = f"{d}/{nm}"
            if p == sp.path or p in seen:
                continue
            seen.add(p)
            out.append(urllib.parse.urlunsplit((sp.scheme, sp.netloc, p, cq, "")))
    return out[:8]


def page_hls_ladder(page_url: str, hdr_map: Optional[Dict[str, str]] = None) -> Dict[int, str]:
    """Extract inlined quality ladders from watch-page HTML."""
    if not (page_url or "").startswith(("http://", "https://")):
        return {}
    try:
        h = dict(hdr_map or {})
        h.setdefault("User-Agent", "Mozilla/5.0")
        with urllib.request.urlopen(urllib.request.Request(page_url, headers=h), timeout=6) as r:
            html = r.read(2_000_000).decode("utf-8", "replace")
    except Exception:
        return {}
    if ".m3u8" not in html:
        return {}
    ladder = {}
    for o in re.findall(r'\{(?:[^{}]|"[^"]*")*\}', html):
        if ".m3u8" not in o:
            continue
        qm = re.search(r'"(?:quality|label|res|height)"\s*:\s*"?(\d{3,4})p?"?', o)
        um = re.search(r'"(?:videoUrl|url|src|file|manifest)"\s*:\s*"([^"]*\.m3u8[^"]*)"', o)
        if not (qm and um):
            continue
        hgt = int(qm.group(1))
        if not (100 <= hgt <= 4320):
            continue
        try:
            u = json.loads('"' + um.group(1) + '"')
        except Exception:
            u = um.group(1).replace("\\/", "/")
        ladder[hgt] = u
    return ladder


def prefer_h264_codec(target: Any, quality: Optional[str] = None) -> Any:
    """Normalize stream to broadly decodable H.264 rendition.

    Supports both:
    1. Single URL string: swaps codec=av1 query parameter to codec=h264.
    2. Ladder dictionary {height: url}: picks the matching or highest resolution entry
       and swaps codec parameter.
    """
    if isinstance(target, dict):
        if not target:
            return {}
        # Parse quality height request if provided
        qh = None
        if quality:
            m = re.match(r"(\d+)", str(quality))
            if m:
                qh = int(m.group(1))
        if qh is not None and qh in target:
            picked_h = qh
        else:
            picked_h = max(target.keys())

        raw_url = target.get(picked_h, "")
        clean_url = prefer_h264_codec(raw_url) if isinstance(raw_url, str) else ""
        return {"height": picked_h, "url": clean_url}

    if isinstance(target, str):
        return re.sub(r'([?&][^=&]*codec[^=&]*=)av1(?=&|$)', r'\g<1>h264', target, flags=re.IGNORECASE)

    return target
