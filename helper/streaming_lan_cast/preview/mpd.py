"""DASH MPD XML parser for static VOD and dynamic live browser preview planning."""

import re
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

from ..core.engine import _quality_rank
from ..media.probe import parse_iso8601_duration


def _tag_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _child(elem: ET.Element, name: str) -> Optional[ET.Element]:
    for c in elem:
        if _tag_name(c.tag) == name:
            return c
    return None


def _children(elem: ET.Element, name: str) -> List[ET.Element]:
    return [c for c in elem if _tag_name(c.tag) == name]


def _resolve_base(parent_url: str, elem: ET.Element) -> str:
    b = _child(elem, "BaseURL")
    if b is not None and (b.text or "").strip():
        return urllib.parse.urljoin(parent_url, b.text.strip())
    return parent_url


def _expand_dash_template(tmpl: str, rep_id: str, bw: int, num: int = 0, time_val: int = 0) -> str:
    if not tmpl:
        return ""
    out = tmpl.replace("$$", "\x00DOLLAR\x00")
    out = out.replace("$RepresentationID$", str(rep_id))
    out = out.replace("$Bandwidth$", str(bw))

    def _fmt(match: re.Pattern, val: int) -> str:
        spec = match.group(1) or ""
        if spec.startswith("%") and spec.endswith("d"):
            width = spec[1:-1]
            try:
                return f"{val:0{int(width)}d}"
            except ValueError:
                pass
        return str(val)

    out = re.sub(r"\$Number(%0\d+d)?\$", lambda m: _fmt(m, num), out)
    out = re.sub(r"\$Time(%0\d+d)?\$", lambda m: _fmt(m, time_val), out)
    return out.replace("\x00DOLLAR\x00", "$")


def _parse_byte_range(raw: str) -> Optional[Tuple[int, int]]:
    if not raw or "-" not in raw:
        return None
    a, b = raw.strip().split("-", 1)
    if a.isdigit() and b.isdigit():
        return int(a), int(b)
    return None


def _has_drm(mpd_text: str, root: ET.Element) -> bool:
    low = mpd_text.lower()
    if "<contentprotection" in low or "cenc:default_kid" in low:
        return True
    for el in root.iter():
        if _tag_name(el.tag).lower() == "contentprotection":
            return True
    return False


def _rep_score(rep: Dict[str, Any], want_h: int, supported_codecs: Optional[List[str]]) -> Tuple[int, int, int, int]:
    codecs = (rep.get("codecs") or "").lower()
    mime = (rep.get("mime") or "").lower()
    codec_ok = 1
    if supported_codecs and codecs:
        codec_ok = 1 if any(codecs in s.lower() or s.lower() in codecs for s in supported_codecs) else 0
    is_mp4 = 1 if ("mp4" in mime or not mime) else 0
    h = int(rep.get("height") or 0)
    if want_h > 0:
        h_fit = 2 if h == want_h else (1 if 0 < h <= want_h else 0)
        h_dist = -abs(h - want_h) if h else -99999
    else:
        h_fit = 1
        h_dist = h
    return (codec_ok, is_mp4, h_fit, h_dist, int(rep.get("bandwidth") or 0))


def _collect_segments(
    rep_base: str,
    rep_id: str,
    bandwidth: int,
    period_dur_s: float,
    seg_nodes: List[ET.Element],
) -> Optional[Dict[str, Any]]:
    """Build segment addressing for a Representation from inherited SegmentTemplate/SegmentList/SegmentBase."""
    seg_tmpl = None
    seg_list = None
    seg_base = None
    for node in seg_nodes:
        t = _child(node, "SegmentTemplate")
        if t is not None:
            seg_tmpl = t
        sl = _child(node, "SegmentList")
        if sl is not None:
            seg_list = sl
        sb = _child(node, "SegmentBase")
        if sb is not None:
            seg_base = sb

    if seg_tmpl is not None:
        timescale = max(1, int(float(seg_tmpl.get("timescale") or 1)))
        start_num = int(float(seg_tmpl.get("startNumber") or 1))
        pto = int(float(seg_tmpl.get("presentationTimeOffset") or 0))
        init_tmpl = seg_tmpl.get("initialization") or ""
        media_tmpl = seg_tmpl.get("media") or ""
        init_url = urllib.parse.urljoin(rep_base, _expand_dash_template(init_tmpl, rep_id, bandwidth, num=start_num)) if init_tmpl else ""
        timeline = _child(seg_tmpl, "SegmentTimeline")
        segs: List[Dict[str, Any]] = []
        if timeline is not None:
            cur_t = 0
            cur_num = start_num
            for s_el in _children(timeline, "S"):
                if s_el.get("t") is not None:
                    cur_t = int(float(s_el.get("t")))
                dur_ticks = int(float(s_el.get("d") or 0))
                rep_cnt = int(float(s_el.get("r") or 0))
                if dur_ticks <= 0:
                    continue
                if rep_cnt < 0:
                    # Unknown open repeat; bound to period duration if available
                    if period_dur_s > 0:
                        rem_ticks = max(0, int(round(period_dur_s * timescale)) - (cur_t - pto))
                        rep_cnt = max(0, int(rem_ticks // dur_ticks) - 1)
                    else:
                        rep_cnt = 0
                for _ in range(rep_cnt + 1):
                    seg_u = urllib.parse.urljoin(
                        rep_base,
                        _expand_dash_template(media_tmpl, rep_id, bandwidth, num=cur_num, time_val=cur_t),
                    )
                    segs.append({
                        "url": seg_u,
                        "start_s": max(0.0, (cur_t - pto) / timescale),
                        "duration_s": dur_ticks / timescale,
                        "range": None,
                    })
                    cur_t += dur_ticks
                    cur_num += 1
        else:
            dur_ticks = int(float(seg_tmpl.get("duration") or 0))
            if dur_ticks > 0 and period_dur_s > 0:
                seg_dur_s = dur_ticks / timescale
                count = max(1, int((period_dur_s * timescale + dur_ticks - 1) // dur_ticks))
                for idx in range(count):
                    num = start_num + idx
                    start_s = idx * seg_dur_s
                    actual_dur = min(seg_dur_s, max(0.001, period_dur_s - start_s))
                    seg_u = urllib.parse.urljoin(
                        rep_base,
                        _expand_dash_template(media_tmpl, rep_id, bandwidth, num=num, time_val=idx * dur_ticks),
                    )
                    segs.append({
                        "url": seg_u,
                        "start_s": start_s,
                        "duration_s": actual_dur,
                        "range": None,
                    })
        if segs:
            return {
                "kind": "template",
                "init_url": init_url,
                "init_range": None,
                "timestamp_offset": 0.0,
                "segments": segs,
            }

    if seg_list is not None:
        timescale = max(1, int(float(seg_list.get("timescale") or 1)))
        dur_ticks = int(float(seg_list.get("duration") or 0))
        init_el = _child(seg_list, "Initialization")
        init_url = ""
        init_range = None
        if init_el is not None:
            init_url = urllib.parse.urljoin(rep_base, init_el.get("sourceURL") or "")
            init_range = _parse_byte_range(init_el.get("range") or "")
        segs = []
        acc = 0.0
        seg_dur_s = dur_ticks / timescale if dur_ticks > 0 else 0.0
        for su in _children(seg_list, "SegmentURL"):
            media_attr = su.get("media") or ""
            m_url = urllib.parse.urljoin(rep_base, media_attr) if media_attr else rep_base
            m_range = _parse_byte_range(su.get("mediaRange") or "")
            d_s = seg_dur_s if seg_dur_s > 0 else max(0.1, period_dur_s / max(1, len(_children(seg_list, "SegmentURL"))))
            segs.append({
                "url": m_url,
                "start_s": acc,
                "duration_s": d_s,
                "range": m_range,
            })
            acc += d_s
        if segs:
            return {
                "kind": "list",
                "init_url": init_url,
                "init_range": init_range,
                "timestamp_offset": 0.0,
                "segments": segs,
            }

    if seg_base is not None:
        init_el = _child(seg_base, "Initialization")
        init_range = _parse_byte_range(init_el.get("range") or "") if init_el is not None else None
        index_range = _parse_byte_range(seg_base.get("indexRange") or "")
        return {
            "kind": "base",
            "media_url": rep_base,
            "init_range": init_range,
            "index_range": index_range,
        }

    return {"kind": "file", "media_url": rep_base}


def parse_mpd_manifest(
    mpd_text: str,
    mpd_url: str,
    quality: str = "best",
    supported_codecs: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Parse a DASH MPD XML string into DRM/live status and selected video/audio track specs."""
    try:
        root = ET.fromstring(mpd_text)
    except ET.ParseError as exc:
        return {"ok": False, "error": f"Invalid MPD XML: {exc}"}

    if _has_drm(mpd_text, root):
        return {"ok": False, "drm": True, "error": "DRM-protected DASH manifest"}

    mpd_type = (root.get("type") or "static").strip().lower()
    if mpd_type == "dynamic":
        return {"ok": True, "is_live": True, "duration": 0.0, "tracks": []}

    total_dur = parse_iso8601_duration(root.get("mediaPresentationDuration") or "")
    mpd_base = _resolve_base(mpd_url, root)
    periods = _children(root, "Period")
    if not periods:
        return {"ok": False, "error": "MPD has no Period"}

    period = periods[0]
    p_base = _resolve_base(mpd_base, period)
    p_dur = parse_iso8601_duration(period.get("duration") or "") or total_dur

    video_reps: List[Dict[str, Any]] = []
    audio_reps: List[Dict[str, Any]] = []

    for aset in _children(period, "AdaptationSet"):
        a_base = _resolve_base(p_base, aset)
        a_ct = (aset.get("contentType") or "").lower()
        a_mime = (aset.get("mimeType") or "").lower()
        a_codecs = aset.get("codecs") or ""
        reps = _children(aset, "Representation")
        for rep in reps:
            r_base = _resolve_base(a_base, rep)
            r_mime = (rep.get("mimeType") or a_mime).lower()
            r_codecs = rep.get("codecs") or a_codecs
            r_id = rep.get("id") or "0"
            bw = int(float(rep.get("bandwidth") or 0))
            h = int(float(rep.get("height") or aset.get("height") or 0))
            ct = a_ct or ("audio" if r_mime.startswith("audio/") else ("video" if r_mime.startswith("video/") else ("video" if h > 0 else "")))
            if not ct and r_codecs:
                ct = "audio" if r_codecs.startswith(("mp4a", "opus", "ac-3", "ec-3")) and h == 0 else "video"
            seg_info = _collect_segments(r_base, r_id, bw, p_dur, [period, aset, rep])
            if not seg_info:
                continue
            entry = {
                "id": ct or "video",
                "rep_id": r_id,
                "mime": r_mime or ("audio/mp4" if ct == "audio" else "video/mp4"),
                "codecs": r_codecs,
                "height": h,
                "bandwidth": bw,
                "spec": seg_info,
            }
            if ct == "audio":
                audio_reps.append(entry)
            else:
                video_reps.append(entry)

    want_h = 0
    if quality and quality not in ("best", "auto"):
        want_h = _quality_rank(quality)[0]
        if want_h < 0:
            want_h = 0

    chosen_tracks: List[Dict[str, Any]] = []
    if video_reps:
        video_reps.sort(key=lambda r: _rep_score(r, want_h, supported_codecs), reverse=True)
        chosen_tracks.append(video_reps[0])
    if audio_reps:
        audio_reps.sort(key=lambda r: _rep_score(r, 0, supported_codecs), reverse=True)
        chosen_tracks.append(audio_reps[0])

    if not chosen_tracks:
        return {"ok": False, "error": "No playable representations in MPD"}

    if total_dur <= 0:
        for tr in chosen_tracks:
            segs = tr["spec"].get("segments") or []
            if segs:
                total_dur = max(total_dur, sum(float(s.get("duration_s") or 0) for s in segs))

    return {
        "ok": True,
        "is_live": False,
        "duration": total_dur,
        "tracks": chosen_tracks,
    }
