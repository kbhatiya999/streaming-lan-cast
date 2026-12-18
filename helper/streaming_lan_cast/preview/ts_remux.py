"""On-demand MPEG-TS segment -> fMP4 transmuxing with PTS-continuous tfdt rebasing for MSE."""

import subprocess
from typing import Dict, Optional, Tuple

from ..config import NO_WINDOW
from .isobmff import read_init_tracks, rewrite_moof_tfdt, split_init_and_fragments

_TS_PACKET = 188
_PTS_MOD = 1 << 33


def ts_earliest_pts(ts_bytes: bytes, max_packets: int = 256) -> Optional[int]:
    """Return the earliest 90 kHz PES PTS found in the leading packets of an MPEG-TS segment."""
    if not ts_bytes:
        return None
    n = len(ts_bytes)
    sync = -1
    for o in range(min(n, 1024)):
        if ts_bytes[o] == 0x47 and (o + 2 * _TS_PACKET >= n or (ts_bytes[o + _TS_PACKET] == 0x47 and ts_bytes[o + 2 * _TS_PACKET] == 0x47)):
            sync = o
            break
    if sync < 0:
        return None

    earliest: Optional[int] = None
    seen_types = set()
    pkts = 0
    pos = sync
    while pos + _TS_PACKET <= n and pkts < max_packets:
        pkts += 1
        if ts_bytes[pos] != 0x47:
            break
        b1 = ts_bytes[pos + 1]
        b2 = ts_bytes[pos + 2]
        b3 = ts_bytes[pos + 3]
        pusi = (b1 & 0x40) != 0
        pid = ((b1 & 0x1F) << 8) | b2
        afc = (b3 >> 4) & 0x03
        if pusi and pid >= 0x0020 and pid != 0x1FFF and afc in (1, 3):
            pay = pos + 4
            if afc == 3:
                af_len = ts_bytes[pay]
                pay += 1 + af_len
            pkt_end = pos + _TS_PACKET
            if pay + 14 <= pkt_end and ts_bytes[pay:pay + 3] == b"\x00\x00\x01":
                sid = ts_bytes[pay + 3]
                is_av = (0xE0 <= sid <= 0xEF) or (0xC0 <= sid <= 0xDF) or sid == 0xBD
                if is_av and (ts_bytes[pay + 7] & 0x80):
                    p0, p1, p2, p3, p4 = ts_bytes[pay + 9:pay + 14]
                    pts = (
                        ((p0 >> 1) & 0x07) << 30
                        | (p1 << 22)
                        | ((p2 >> 1) & 0x7F) << 15
                        | (p3 << 7)
                        | ((p4 >> 1) & 0x7F)
                    )
                    if earliest is None or pts < earliest:
                        earliest = pts
                    seen_types.add("v" if 0xE0 <= sid <= 0xEF else "a")
                    if len(seen_types) >= 2 and pkts >= 24:
                        break
        pos += _TS_PACKET
    return earliest


def pts_delta_seconds(pts_k: int, base_pts: int) -> float:
    """Elapsed seconds from base_pts to pts_k on a 33-bit 90 kHz MPEG-TS clock."""
    diff = int(pts_k) - int(base_pts)
    if diff < -(1 << 32):
        diff += _PTS_MOD
    return diff / 90000.0


def transmux_ts_segment(
    ts_bytes: bytes,
    seg_start_s: float,
    ffmpeg_bin: str,
    expected_tracks: Optional[Dict[int, Tuple[str, int]]] = None,
) -> Tuple[bytes, bytes]:
    """Transmux one MPEG-TS segment into (init_bytes, rebased_moof_mdat_bytes)."""
    if not ts_bytes or not ffmpeg_bin:
        return b"", b""

    audio_attempts = (
        ["-c:a", "copy", "-bsf:a", "aac_adtstoasc"],
        ["-c:a", "copy"],
        ["-c:a", "aac", "-b:a", "160k"],
    )
    mp4_bytes = b""
    for a_args in audio_attempts:
        cmd = [
            ffmpeg_bin,
            "-nostdin",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-map",
            "0:v:0?",
            "-map",
            "0:a:0?",
            "-c:v",
            "copy",
            *a_args,
            "-use_editlist",
            "0",
            "-f",
            "mp4",
            "-movflags",
            "frag_keyframe+empty_moov+default_base_moof+skip_trailer",
            "pipe:1",
        ]
        try:
            proc = subprocess.run(
                cmd,
                input=ts_bytes,
                capture_output=True,
                timeout=30,
                creationflags=NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout:
                mp4_bytes = proc.stdout
                break
        except Exception:
            continue

    if not mp4_bytes:
        return b"", b""

    init_bytes, frag_bytes = split_init_and_fragments(mp4_bytes)
    if not init_bytes or not frag_bytes:
        return b"", b""

    seg_tracks = read_init_tracks(init_bytes)
    remap: Dict[int, int] = {}
    if expected_tracks and seg_tracks:
        exp_by_type = {htype: (tid, ts) for tid, (htype, ts) in expected_tracks.items()}
        for tid, (htype, _) in seg_tracks.items():
            if htype in exp_by_type and exp_by_type[htype][0] != tid:
                remap[tid] = exp_by_type[htype][0]

    add_ticks: Dict[int, int] = {}
    start_s = max(0.0, float(seg_start_s or 0.0))
    for tid, (htype, timescale) in seg_tracks.items():
        ts_scale = timescale
        if expected_tracks and htype:
            for exp_tid, (exp_htype, exp_ts) in expected_tracks.items():
                if exp_htype == htype:
                    ts_scale = exp_ts
                    break
        add_ticks[tid] = int(round(start_s * ts_scale))

    rebased_frag = rewrite_moof_tfdt(frag_bytes, add_ticks, remap_track_ids=remap or None)
    return init_bytes, rebased_frag
