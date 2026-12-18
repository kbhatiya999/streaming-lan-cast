"""ISO-BMFF box inspection, sidx parsing, RFC 6381 codec extraction, and tfdt rebasing."""

import logging
import struct
from typing import Any, Dict, List, Optional, Tuple

from ..core.pacer import NullPacer
from ..servers.fetch import FetchClient, FetchError
from ..servers.hls_stitch import _find_box, _iter_boxes
from ..utils import log


def fetch_bytes_range(
    client: FetchClient,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    range_header: Optional[str] = None,
    timeout: float = 15.0,
    max_bytes: Optional[int] = None,
) -> bytes:
    """Fetch a full or byte-ranged body via FetchClient.fetch without leaking open responses."""
    resp = client.fetch(url, headers=headers, timeout=timeout, range_header=range_header)
    try:
        if resp.status_code >= 400:
            raise FetchError(resp.status_code, f"Upstream error {resp.status_code}")
        buf = bytearray()
        for chunk in resp.iter_content(65536):
            if chunk:
                buf += chunk
                if max_bytes is not None and len(buf) > max_bytes:
                    return bytes(buf[:max_bytes])
        return bytes(buf)
    finally:
        resp.close()


def scan_mp4_boxes(buf: bytes) -> Tuple[int, Optional[Tuple[int, int]]]:
    """Scan top-level ISO-BMFF boxes for moov end offset and sidx (start, inclusive_end)."""
    off, moov_end, sidx = 0, 0, None
    n = len(buf)
    while off + 8 <= n:
        size = int.from_bytes(buf[off:off + 4], "big")
        typ = buf[off + 4:off + 8]
        hdr = 8
        if size == 1 and off + 16 <= n:
            size = int.from_bytes(buf[off + 8:off + 16], "big")
            hdr = 16
        elif size == 0:
            break
        if size < hdr:
            break
        if typ == b"moov" and off + size <= n:
            moov_end = off + size
        elif typ == b"sidx":
            sidx = (off, off + size - 1)
            if off + size <= n:
                break
        if off + size > n:
            break
        off += size
    return moov_end, sidx


def parse_sidx(buf: bytes, sidx_offset: int) -> Optional[Dict[str, Any]]:
    """Parse an ISO-BMFF v0 or v1 sidx box at sidx_offset into segment byte-range entries."""
    n = len(buf)
    if sidx_offset < 0 or sidx_offset + 12 > n:
        return None
    size, typ = struct.unpack_from(">I4s", buf, sidx_offset)
    if typ != b"sidx":
        return None
    hdr = 8
    if size == 1:
        if sidx_offset + 16 > n:
            return None
        size = struct.unpack_from(">Q", buf, sidx_offset + 8)[0]
        hdr = 16
    if size < hdr + 16 or sidx_offset + size > n:
        return None

    pos = sidx_offset + hdr
    version = buf[pos]
    pos += 4  # version (1) + flags (3)
    if pos + 8 > sidx_offset + size:
        return None
    reference_id, timescale = struct.unpack_from(">II", buf, pos)
    pos += 8
    if timescale <= 0:
        return None

    if version == 0:
        if pos + 8 > sidx_offset + size:
            return None
        earliest, first_offset = struct.unpack_from(">II", buf, pos)
        pos += 8
    elif version == 1:
        if pos + 16 > sidx_offset + size:
            return None
        earliest, first_offset = struct.unpack_from(">QQ", buf, pos)
        pos += 16
    else:
        return None

    if pos + 4 > sidx_offset + size:
        return None
    _, ref_count = struct.unpack_from(">HH", buf, pos)
    pos += 4

    sidx_end = sidx_offset + size
    cur_offset = sidx_end + first_offset
    cur_ticks = earliest
    segments: List[Dict[str, Any]] = []

    for idx in range(ref_count):
        if pos + 12 > sidx_offset + size:
            break
        w0, sub_dur, _w2 = struct.unpack_from(">III", buf, pos)
        pos += 12
        ref_type = (w0 >> 31) & 1
        ref_size = w0 & 0x7FFFFFFF
        if ref_type != 0 or ref_size <= 0:
            cur_offset += ref_size
            cur_ticks += sub_dur
            continue
        start_s = (cur_ticks - earliest) / timescale
        dur_s = sub_dur / timescale
        segments.append({
            "index": len(segments),
            "offset": cur_offset,
            "end": cur_offset + ref_size - 1,
            "size": ref_size,
            "start_s": start_s,
            "duration_s": dur_s,
        })
        cur_offset += ref_size
        cur_ticks += sub_dur

    if not segments:
        return None
    return {
        "reference_id": reference_id,
        "timescale": timescale,
        "earliest_presentation_time": earliest,
        "first_offset": first_offset,
        "data_offset": sidx_end + first_offset,
        "duration_s": (cur_ticks - earliest) / timescale,
        "segments": segments,
    }


def read_init_tracks(init_bytes: bytes) -> Dict[int, Tuple[str, int]]:
    """Return {track_id: (handler_type, timescale)} from an MP4 init fragment."""
    tracks: Dict[int, Tuple[str, int]] = {}
    for ps, be in _find_box(init_bytes, ["moov", "trak"]):
        hdlr = _find_box(init_bytes, ["mdia", "hdlr"], ps, be)
        tkhd = _find_box(init_bytes, ["tkhd"], ps, be)
        mdhd = _find_box(init_bytes, ["mdia", "mdhd"], ps, be)
        if not hdlr or not tkhd or not mdhd:
            continue
        h_ps = hdlr[0][0]
        if h_ps + 12 > be:
            continue
        htype = init_bytes[h_ps + 8:h_ps + 12].decode("latin-1", "replace")
        t_ps = tkhd[0][0]
        if t_ps + 24 > be:
            continue
        tid = struct.unpack_from(">I", init_bytes, t_ps + 12 if init_bytes[t_ps] == 0 else t_ps + 20)[0]
        m_ps = mdhd[0][0]
        if m_ps + 20 > be:
            continue
        if init_bytes[m_ps] == 0:
            timescale = struct.unpack_from(">I", init_bytes, m_ps + 12)[0]
        else:
            if m_ps + 24 > be:
                continue
            timescale = struct.unpack_from(">I", init_bytes, m_ps + 20)[0]
        if tid > 0 and timescale > 0:
            tracks[tid] = (htype, timescale)
    return tracks


def _parse_esds_aot(esds_payload: bytes) -> int:
    """Extract AudioObjectType from an ISO-BMFF esds FullBox payload, defaulting to 2 (AAC-LC)."""
    data = esds_payload[4:] if len(esds_payload) > 4 else b""
    idx = data.find(b"\x05")
    while idx != -1 and idx + 2 < len(data):
        pos = idx + 1
        while pos < len(data) and (data[pos] & 0x80):
            pos += 1
        if pos + 2 < len(data):
            cfg_b0 = data[pos + 1]
            aot = (cfg_b0 >> 3) & 0x1F
            if aot == 31 and pos + 3 < len(data):
                aot = 32 + (((cfg_b0 & 7) << 3) | ((data[pos + 2] >> 5) & 7))
            if aot > 0:
                return aot
        idx = data.find(b"\x05", idx + 1)
    return 2


def extract_mp4_codecs(init_bytes: bytes) -> Dict[str, str]:
    """Extract RFC 6381 codec strings {'video': ..., 'audio': ...} from moov/stsd."""
    out: Dict[str, str] = {}
    for ps, be in _find_box(init_bytes, ["moov", "trak"]):
        hdlr = _find_box(init_bytes, ["mdia", "hdlr"], ps, be)
        stsd = _find_box(init_bytes, ["mdia", "minf", "stbl", "stsd"], ps, be)
        if not hdlr or not stsd or hdlr[0][0] + 12 > be:
            continue
        htype = init_bytes[hdlr[0][0] + 8:hdlr[0][0] + 12]
        s_ps, s_be = stsd[0]
        if s_ps + 8 > s_be:
            continue
        for entry_typ, e_bs, e_ps, e_be in _iter_boxes(init_bytes, s_ps + 8, s_be):
            if htype == b"vide" and "video" not in out:
                child_off = e_bs + 86
                if entry_typ in ("avc1", "avc3") and child_off <= e_be:
                    avcc = _find_box(init_bytes, ["avcC"], child_off, e_be)
                    if avcc and avcc[0][0] + 4 <= avcc[0][1]:
                        p, c, lvl = init_bytes[avcc[0][0] + 1:avcc[0][0] + 4]
                        out["video"] = f"{entry_typ}.{p:02x}{c:02x}{lvl:02x}"
                    else:
                        out["video"] = f"{entry_typ}.640028"
                elif entry_typ == "av01" and child_off <= e_be:
                    av1c = _find_box(init_bytes, ["av1C"], child_off, e_be)
                    if av1c and av1c[0][0] + 3 <= av1c[0][1]:
                        b1 = init_bytes[av1c[0][0] + 1]
                        b2 = init_bytes[av1c[0][0] + 2]
                        seq_prof = (b1 >> 5) & 0x07
                        seq_lvl = b1 & 0x1F
                        tier = "H" if ((b2 >> 7) & 1) else "M"
                        hi = (b2 >> 6) & 1
                        tw = (b2 >> 5) & 1
                        bd = 12 if (seq_prof == 2 and tw) else (10 if hi else 8)
                        out["video"] = f"av01.{seq_prof}.{seq_lvl:02d}{tier}.{bd:02d}"
                    else:
                        out["video"] = "av01.0.08M.08"
                elif entry_typ in ("hvc1", "hev1") and child_off <= e_be:
                    hvcc = _find_box(init_bytes, ["hvcC"], child_off, e_be)
                    if hvcc and hvcc[0][0] + 13 <= hvcc[0][1]:
                        hp = hvcc[0][0]
                        pf_space = (init_bytes[hp + 1] >> 6) & 3
                        pf_idc = init_bytes[hp + 1] & 0x1F
                        tier_flag = (init_bytes[hp + 1] >> 5) & 1
                        compat = struct.unpack_from(">I", init_bytes, hp + 2)[0]
                        lvl_idc = init_bytes[hp + 12]
                        space_ch = ("", "A", "B", "C")[pf_space]
                        out["video"] = f"{entry_typ}.{space_ch}{pf_idc}.{compat:x}.{'H' if tier_flag else 'L'}{lvl_idc}.B0"
                    else:
                        out["video"] = f"{entry_typ}.1.6.L120.90"
                elif entry_typ in ("vp09", "vp08") and child_off <= e_be:
                    vpcc = _find_box(init_bytes, ["vpcC"], child_off, e_be)
                    if vpcc and vpcc[0][0] + 7 <= vpcc[0][1]:
                        vp = vpcc[0][0]
                        prof = init_bytes[vp + 4]
                        lvl = init_bytes[vp + 5]
                        bd = (init_bytes[vp + 6] >> 4) & 0x0F
                        out["video"] = f"{entry_typ}.{prof:02d}.{lvl:02d}.{bd:02d}"
                    else:
                        out["video"] = f"{entry_typ}.00.41.08"
            elif htype == b"soun" and "audio" not in out:
                if entry_typ == "mp4a":
                    ver = struct.unpack_from(">H", init_bytes, e_ps + 8)[0] if e_ps + 10 <= e_be else 0
                    extra_skip = 16 if ver == 1 else (36 if ver == 2 else 0)
                    child_off = e_bs + 36 + extra_skip
                    esds = _find_box(init_bytes, ["esds"], child_off, e_be) if child_off <= e_be else []
                    if not esds and child_off <= e_be:
                        esds = _find_box(init_bytes, ["wave", "esds"], child_off, e_be)
                    aot = _parse_esds_aot(init_bytes[esds[0][0]:esds[0][1]]) if esds else 2
                    out["audio"] = f"mp4a.40.{aot}"
                elif entry_typ in ("Opus", "opus"):
                    out["audio"] = "opus"
                elif entry_typ in ("ac-3", "ec-3"):
                    out["audio"] = entry_typ
    return out


def probe_isobmff_dash(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    client: Optional[FetchClient] = None,
    max_probe_bytes: int = 4 * 1024 * 1024,
) -> Optional[Dict[str, Any]]:
    """Fetch leading boxes of a single-file ISOBMFF DASH track and parse moov + full sidx."""
    fc = client or FetchClient(NullPacer(max_bytes=0), default_headers=dict(headers or {}))
    chunk = 262144
    try:
        buf = fetch_bytes_range(fc, url, headers=headers, range_header=f"bytes=0-{chunk - 1}", timeout=15, max_bytes=max_probe_bytes)
    except Exception as exc:
        log(f"preview: ISOBMFF probe fetch failed: {type(exc).__name__}: {str(exc)[:60]}")
        return None
    if not buf:
        return None

    while len(buf) < max_probe_bytes:
        off, moov_end, sidx_box = 0, 0, None
        need_end = 0
        n = len(buf)
        hit_media = False
        while off + 8 <= n:
            size = int.from_bytes(buf[off:off + 4], "big")
            typ = buf[off + 4:off + 8]
            hdr = 8
            if size == 1 and off + 16 <= n:
                size = int.from_bytes(buf[off + 8:off + 16], "big")
                hdr = 16
            elif size == 0:
                break
            if size < hdr:
                break
            box_end = off + size
            if typ == b"moov":
                if box_end > n:
                    need_end = box_end
                    break
                moov_end = box_end
            elif typ == b"sidx":
                if box_end > n:
                    need_end = box_end
                    break
                sidx_box = (off, box_end - 1)
                break
            elif typ in (b"mdat", b"moof") and moov_end:
                hit_media = True
                break
            elif box_end > n:
                need_end = min(max_probe_bytes, max(n + chunk, box_end))
                break
            off = box_end

        if moov_end and sidx_box is not None:
            break
        if hit_media:
            break
        target_end = min(max_probe_bytes, max(n + chunk, need_end))
        if target_end <= n:
            break
        try:
            more = fetch_bytes_range(fc, url, headers=headers, range_header=f"bytes={n}-{target_end - 1}", timeout=15, max_bytes=target_end - n)
        except Exception:
            more = b""
        if not more:
            break
        buf += more

    moov_end, sidx_box = scan_mp4_boxes(buf)
    if not moov_end or sidx_box is None:
        return None
    sidx_parsed = parse_sidx(buf, sidx_box[0])
    if not sidx_parsed:
        return None

    init_bytes = buf[:moov_end]
    return {
        "init_range": (0, moov_end - 1),
        "init_bytes": init_bytes,
        "sidx_range": sidx_box,
        "sidx": sidx_parsed,
        "codecs": extract_mp4_codecs(init_bytes),
        "tracks": read_init_tracks(init_bytes),
    }


def split_init_and_fragments(mp4_bytes: bytes) -> Tuple[bytes, bytes]:
    """Split an fMP4 byte stream into leading (ftyp..moov) init bytes and trailing (moof..mdat) fragments."""
    init_end = 0
    frag_start = None
    for typ, bs, _ps, be in _iter_boxes(mp4_bytes, 0, len(mp4_bytes)):
        if typ in ("ftyp", "moov", "free", "skip") and frag_start is None:
            init_end = be
        elif typ in ("moof", "styp", "sidx"):
            frag_start = bs
            break
    if frag_start is None:
        return mp4_bytes[:init_end], b""
    return mp4_bytes[:init_end], mp4_bytes[frag_start:]


def rewrite_moof_tfdt(
    data: bytes,
    add_ticks_by_track: Dict[int, int],
    remap_track_ids: Optional[Dict[int, int]] = None,
) -> bytes:
    """Shift baseMediaDecodeTime in every moof/traf box and optionally remap tfhd track IDs."""
    if not data:
        return data
    buf = bytearray(data)
    for typ, _bs, ps, be in _iter_boxes(buf, 0, len(buf)):
        if typ != "moof":
            continue
        for t_ps, t_be in _find_box(buf, ["traf"], ps, be):
            tfhd_list = _find_box(buf, ["tfhd"], t_ps, t_be)
            if not tfhd_list:
                continue
            tfhd_ps, tfhd_be = tfhd_list[0]
            if tfhd_ps + 8 > tfhd_be:
                continue
            orig_tid = struct.unpack_from(">I", buf, tfhd_ps + 4)[0]
            target_tid = remap_track_ids.get(orig_tid, orig_tid) if remap_track_ids else orig_tid
            if target_tid != orig_tid:
                struct.pack_into(">I", buf, tfhd_ps + 4, target_tid)

            delta = add_ticks_by_track.get(orig_tid)
            if delta is None:
                delta = add_ticks_by_track.get(target_tid, 0)
            if not delta:
                continue

            for dt_ps, dt_be in _find_box(buf, ["tfdt"], t_ps, t_be):
                if dt_ps + 8 > dt_be:
                    continue
                ver = buf[dt_ps]
                if ver == 1 and dt_ps + 12 <= dt_be:
                    cur = struct.unpack_from(">Q", buf, dt_ps + 4)[0]
                    struct.pack_into(">Q", buf, dt_ps + 4, max(0, cur + delta))
                elif ver == 0 and dt_ps + 8 <= dt_be:
                    cur = struct.unpack_from(">I", buf, dt_ps + 4)[0]
                    struct.pack_into(">I", buf, dt_ps + 4, max(0, min(0xFFFFFFFF, cur + delta)))
    return bytes(buf)
