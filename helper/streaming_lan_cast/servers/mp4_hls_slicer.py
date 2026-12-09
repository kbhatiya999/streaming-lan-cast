"""On-demand seekable MP4-to-MPEG-TS virtual HLS slicer for Append Mode.

Makes progressive MP4/MOV/WebM queue items immediately seekable at any offset
(e.g. hours into a multi-video Append Mode playlist) without downloading prior
bytes sequentially from offset 0:

1. Virtual HLS grid (`slice_grid`) emits ~10s MPEG-TS segment URLs up front in <1ms.
2. On first segment access of an item, its MP4 container metadata (`ftyp` + `moov`)
   is fetched once via HTTP Range, cached in RAM, and parsed for video keyframes
   (`stts`/`stss`) and audio/video codecs (`stsd`).
3. A lightweight loopback HTTP Range feed (`Mp4RangeFeed`) serves the cached
   header/trailer instantaneously to `ffmpeg` while fetching `mdat` bytes lazily
   at the sought offset and applying lookahead backpressure (`LOOKAHEAD_SEGS`)
   so paused or scrubbed playback does not waste upstream bandwidth.
4. One rolling `ffmpeg ... -c copy -mpegts_flags +resend_headers+pat_pmt_at_frames
   -f mpegts pipe:1` process streams continuously ahead, and `_TsStreamSplitter`
   cuts segments cleanly on PAT+PMT+IDR keyframe boundaries aligned monotonically
   to the keyframe table (zero cumulative drift, zero corrupt-packet teardown
   warnings).
"""

from collections import OrderedDict
import hashlib
import http.server
import logging
import math
import os
import re
import shutil
import socketserver
import struct
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..config import NO_WINDOW
from ..core.pacer import NullPacer
from ..utils import _PDEATHSIG, _ffmpeg_bin, log
from .fetch import FetchClient
from .hls_stitch import _find_box, _iter_boxes
from .segment_cache import SegmentCache

DEFAULT_SLICE_SEC = 10.0
MIN_TAIL_SLICE_SEC = 1.0
MAX_KEYFRAME_GAP_COPY = 14.5
LOOKAHEAD_SEGS = 4
MAX_CACHED_MOOV_BYTES = 64 * 1024 * 1024
PROBE_HEAD_BYTES = 131072
SEGMENT_WAIT_TIMEOUT_S = 28.0
IDLE_WORKER_TTL_S = 120.0

_COPYABLE_VCODECS = frozenset({"avc1", "avc3", "hvc1", "hev1", "mp4v"})
_COPYABLE_ACODECS = frozenset({"mp4a", ".mp3", "ac-3", "ec-3", ""})
_TS_VIDEO_STREAM_TYPES = frozenset({0x01, 0x02, 0x10, 0x1B, 0x24})


def _ffprobe_bin() -> Optional[str]:
    ff = _ffmpeg_bin()
    if ff:
        cand = os.path.join(os.path.dirname(ff), "ffprobe")
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("ffprobe")


_WHITE_MP4_CACHE: Dict[int, bytes] = {}
_WHITE_LOCK = threading.Lock()


def generate_white_ts_chunk(duration: float = 5.0, ts_offset: float = 0.0) -> bytes:
    """Generate a valid H.264+AAC MPEG-TS white-frame dummy slate for broken queue items."""
    ff = _ffmpeg_bin()
    if not ff:
        return b""
    dur = max(0.5, min(float(duration or 5.0), 15.0))
    for vcodec in ("libx264", "mpeg2video"):
        cmd = [
            ff, "-nostdin", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=white:s=640x360:r=25:d={dur:.3f}",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-t", f"{dur:.3f}",
            "-c:v", vcodec,
        ]
        if vcodec == "libx264":
            cmd += ["-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "25"]
        else:
            cmd += ["-q:v", "8"]
        cmd += ["-c:a", "aac", "-b:a", "96k"]
        if ts_offset and ts_offset > 0:
            cmd += ["-output_ts_offset", f"{float(ts_offset):.3f}"]
        cmd += ["-f", "mpegts", "-muxdelay", "0", "-muxpreload", "0", "pipe:1"]
        try:
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=10, creationflags=NO_WINDOW)
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout
        except Exception:
            continue
    return b""


def generate_white_mp4_bytes(duration: float = 5.0) -> bytes:
    """Generate (and cache) a fast-start white-frame MP4 placeholder for browser <video> fallback."""
    ff = _ffmpeg_bin()
    if not ff:
        return b""
    dur_key = max(1, min(30, int(round(duration or 5.0))))
    with _WHITE_LOCK:
        cached = _WHITE_MP4_CACHE.get(dur_key)
        if cached is not None:
            return cached
    import tempfile
    out_fd, out_path = tempfile.mkstemp(prefix="slc-white-", suffix=".mp4")
    os.close(out_fd)
    try:
        cmd = [
            ff, "-nostdin", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=white:s=640x360:r=25:d={dur_key}",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-t", str(dur_key),
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart",
            out_path,
        ]
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=10, creationflags=NO_WINDOW)
        if proc.returncode == 0 and os.path.exists(out_path):
            with open(out_path, "rb") as f:
                data = f.read()
            if data:
                with _WHITE_LOCK:
                    _WHITE_MP4_CACHE[dur_key] = data
                return data
    except Exception:
        pass
    finally:
        try:
            os.remove(out_path)
        except OSError:
            pass
    return b""


def slice_grid(duration: float, slice_sec: float = DEFAULT_SLICE_SEC) -> List[Tuple[int, float, float, float]]:
    """Return deterministic virtual HLS slice windows [(idx, start_t, end_t, dur), ...]."""
    dur = float(duration or 0.0)
    if dur <= 0.0 or slice_sec <= 0.0:
        return []
    n = max(1, int(math.ceil(dur / slice_sec)))
    if n > 1:
        tail = dur - (n - 1) * slice_sec
        if tail < MIN_TAIL_SLICE_SEC:
            n -= 1
    out: List[Tuple[int, float, float, float]] = []
    for k in range(n):
        s_t = k * slice_sec
        e_t = dur if k == n - 1 else (k + 1) * slice_sec
        out.append((k, s_t, e_t, max(0.001, e_t - s_t)))
    return out


@dataclass
class Mp4Meta:
    """Parsed ISO-BMFF container metadata for seek-aligned slicing."""
    duration: float = 0.0
    keyframes: List[float] = field(default_factory=list)
    video_codec: str = ""
    audio_codec: str = ""
    can_copy_video: bool = True
    can_copy_audio: bool = True


def _stsd_fourcc(moov: bytes, stbl_ps: int, stbl_be: int) -> str:
    stsd_l = _find_box(moov, ["stsd"], stbl_ps, stbl_be)
    if not stsd_l:
        return ""
    ps, be = stsd_l[0]
    if ps + 16 > be:
        return ""
    cnt = struct.unpack_from(">I", moov, ps + 4)[0]
    if cnt < 1:
        return ""
    return moov[ps + 12:ps + 16].decode("latin-1", "replace").strip("\x00").lower()


def _extract_keyframe_times(moov: bytes, stbl_ps: int, stbl_be: int, timescale: int) -> List[float]:
    if timescale <= 0:
        return []
    stts_l = _find_box(moov, ["stts"], stbl_ps, stbl_be)
    if not stts_l:
        return []
    stts_ps, stts_be = stts_l[0]
    if stts_ps + 8 > stts_be:
        return []
    stts_cnt = struct.unpack_from(">I", moov, stts_ps + 4)[0]
    if stts_ps + 8 + stts_cnt * 8 > stts_be:
        stts_cnt = max(0, (stts_be - stts_ps - 8) // 8)
    runs: List[Tuple[int, int]] = []
    total_samples = 0
    for i in range(stts_cnt):
        sc, sd = struct.unpack_from(">II", moov, stts_ps + 8 + i * 8)
        if sc > 0:
            runs.append((sc, sd))
            total_samples += sc
    if total_samples <= 0:
        return []

    stss_l = _find_box(moov, ["stss"], stbl_ps, stbl_be)
    if not stss_l:
        # No stss box means every video sample is a sync frame; sample every ~2s.
        step = max(1, total_samples // max(1, int(sum(sc * sd for sc, sd in runs) / timescale / 2.0)))
        targets = list(range(1, total_samples + 1, step))
    else:
        stss_ps, stss_be = stss_l[0]
        if stss_ps + 8 > stss_be:
            return []
        kf_cnt = struct.unpack_from(">I", moov, stss_ps + 4)[0]
        if stss_ps + 8 + kf_cnt * 4 > stss_be:
            kf_cnt = max(0, (stss_be - stss_ps - 8) // 4)
        targets = [struct.unpack_from(">I", moov, stss_ps + 8 + i * 4)[0] for i in range(kf_cnt)]
        if not targets:
            return []

    # Linear cursor walk over stts runs + sorted 1-based sync sample indices (O(runs + kfs)).
    targets.sort()
    kf_times: List[float] = []
    run_idx = 0
    sample_base = 1
    tick_base = 0
    for target in targets:
        if target < 1 or target > total_samples:
            continue
        while run_idx < len(runs):
            sc, sd = runs[run_idx]
            if target < sample_base + sc:
                t_sec = (tick_base + (target - sample_base) * sd) / float(timescale)
                if not kf_times or t_sec > kf_times[-1]:
                    kf_times.append(t_sec)
                break
            sample_base += sc
            tick_base += sc * sd
            run_idx += 1
    return kf_times


def parse_mp4_moov(moov_bytes: bytes) -> Mp4Meta:
    """Parse duration, codecs, and keyframe timestamps directly from an MP4 moov box."""
    meta = Mp4Meta()
    if not moov_bytes:
        return meta

    # Accept either a bare 'moov' buffer or a buffer containing 'moov' among top-level boxes.
    moov_l = _find_box(moov_bytes, ["moov"])
    if not moov_l:
        return meta
    mps, mbe = moov_l[0]

    mvhd_l = _find_box(moov_bytes, ["mvhd"], mps, mbe)
    if mvhd_l:
        ps, be = mvhd_l[0]
        if ps + 4 <= be:
            ver = moov_bytes[ps]
            if ver == 0 and ps + 20 <= be:
                ts, dur = struct.unpack_from(">II", moov_bytes, ps + 12)
                if ts > 0:
                    meta.duration = dur / float(ts)
            elif ver == 1 and ps + 32 <= be:
                ts, dur = struct.unpack_from(">IQ", moov_bytes, ps + 20)
                if ts > 0:
                    meta.duration = dur / float(ts)

    for tr_ps, tr_be in _find_box(moov_bytes, ["trak"], mps, mbe):
        mdia_l = _find_box(moov_bytes, ["mdia"], tr_ps, tr_be)
        if not mdia_l:
            continue
        md_ps, md_be = mdia_l[0]
        hdlr_l = _find_box(moov_bytes, ["hdlr"], md_ps, md_be)
        if not hdlr_l:
            continue
        h_ps, h_be = hdlr_l[0]
        if h_ps + 12 > h_be:
            continue
        htype = moov_bytes[h_ps + 8:h_ps + 12]
        stbl_l = _find_box(moov_bytes, ["minf", "stbl"], md_ps, md_be)
        if not stbl_l:
            continue
        st_ps, st_be = stbl_l[0]

        if htype == b"vide" and not meta.video_codec:
            meta.video_codec = _stsd_fourcc(moov_bytes, st_ps, st_be)
            if meta.video_codec:
                meta.can_copy_video = meta.video_codec in _COPYABLE_VCODECS
            mdhd_l = _find_box(moov_bytes, ["mdhd"], md_ps, md_be)
            v_ts = 0
            if mdhd_l:
                mp, me = mdhd_l[0]
                ver = moov_bytes[mp] if mp < me else 0
                if ver == 0 and mp + 20 <= me:
                    v_ts, v_dur = struct.unpack_from(">II", moov_bytes, mp + 12)
                    if meta.duration <= 0 and v_ts > 0:
                        meta.duration = v_dur / float(v_ts)
                elif ver == 1 and mp + 32 <= me:
                    v_ts, v_dur = struct.unpack_from(">IQ", moov_bytes, mp + 20)
                    if meta.duration <= 0 and v_ts > 0:
                        meta.duration = v_dur / float(v_ts)
            if v_ts > 0:
                meta.keyframes = _extract_keyframe_times(moov_bytes, st_ps, st_be, v_ts)
        elif htype == b"soun" and not meta.audio_codec:
            meta.audio_codec = _stsd_fourcc(moov_bytes, st_ps, st_be)
            if meta.audio_codec:
                meta.can_copy_audio = meta.audio_codec in _COPYABLE_ACODECS

    return meta


def compute_segment_bounds(
    duration: float,
    slice_sec: float = DEFAULT_SLICE_SEC,
    keyframes: Optional[List[float]] = None,
) -> Tuple[List[float], bool]:
    """Map nominal virtual segments to monotonic keyframe boundaries when dense.

    Returns (bounds_list_of_len_N+1, is_keyframe_aligned).
    """
    grid = slice_grid(duration, slice_sec=slice_sec)
    if not grid:
        return [0.0], False
    dur = grid[-1][2]
    nominal = [0.0] + [g[2] for g in grid[:-1]] + [dur]
    n = len(grid)
    if n == 1 or not keyframes or len(keyframes) < 2:
        return nominal, bool(keyframes and n == 1)

    import bisect
    kfs = keyframes
    bounds: List[float] = [0.0]
    for m in range(1, n):
        target = m * slice_sec
        prev = bounds[-1]
        pos = bisect.bisect_left(kfs, target)
        cands = []
        if pos < len(kfs):
            cands.append(kfs[pos])
        if pos > 0:
            cands.append(kfs[pos - 1])
        # Pick closest keyframe that moves forward cleanly and leaves tail room.
        valid = [c for c in cands if c > prev + 0.5 and c < dur - 0.5]
        if not valid:
            # If keyframe spacing around target is too sparse, fall back to nominal + re-encode keyframes.
            if pos < len(kfs) and prev + 0.5 < kfs[pos] < dur - 0.5 and (kfs[pos] - prev) <= MAX_KEYFRAME_GAP_COPY:
                chosen = kfs[pos]
            else:
                return nominal, False
        else:
            chosen = min(valid, key=lambda c: abs(c - target))
        if (chosen - prev) > MAX_KEYFRAME_GAP_COPY:
            return nominal, False
        bounds.append(chosen)
    bounds.append(dur)
    if (bounds[-1] - bounds[-2]) > max(MAX_KEYFRAME_GAP_COPY + 4.0, slice_sec * 2.0):
        # Allow minor end GOP overshoot only if not huge
        if (bounds[-1] - bounds[-2]) > 22.0:
            return nominal, False
    return bounds, True


def format_range_response(data: bytes, range_header: Optional[str]) -> Tuple[int, List[Tuple[str, str]], bytes]:
    """Slice segment bytes into an HTTP 200, 206, or 416 response tuple."""
    total = len(data)
    base_hdrs = [
        ("Content-Type", "video/mp2t"),
        ("Accept-Ranges", "bytes"),
        ("Cache-Control", "no-store"),
        ("Connection", "keep-alive"),
    ]
    if not range_header:
        return 200, base_hdrs + [("Content-Length", str(total))], data

    m = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
    if not m or (not m.group(1) and not m.group(2)):
        return 200, base_hdrs + [("Content-Length", str(total))], data

    a, b = m.group(1), m.group(2)
    if not a:
        suffix = int(b)
        if suffix <= 0 or total == 0:
            return 416, base_hdrs + [("Content-Range", f"bytes */{total}"), ("Content-Length", "0")], b""
        start = max(0, total - suffix)
        end = total - 1
    else:
        start = int(a)
        end = min(int(b), total - 1) if b else (total - 1)

    if start >= total or start > end:
        return 416, base_hdrs + [("Content-Range", f"bytes */{total}"), ("Content-Length", "0")], b""

    chunk = data[start:end + 1]
    hdrs = base_hdrs + [
        ("Content-Range", f"bytes {start}-{end}/{total}"),
        ("Content-Length", str(len(chunk))),
    ]
    return 206, hdrs, chunk


class _TsStreamSplitter:
    """Splits a continuous 188-byte MPEG-TS byte stream on PAT+PMT+IDR boundaries."""

    def __init__(self, target_rel_offsets: List[float], on_segment: Callable[[int, bytes], None], start_idx: int):
        self.targets = list(target_rel_offsets)
        self.on_segment = on_segment
        self.start_idx = start_idx
        self._tgt_pos = 0
        self._buf = bytearray()
        self._cur_seg = bytearray()
        self._cur_idx = start_idx
        self._pmt_pid: Optional[int] = None
        self._vid_pid: Optional[int] = None
        self._aud_pid: Optional[int] = None
        self._last_pat_off: int = -1
        self._pat_pkt: Optional[bytes] = None
        self._pmt_pkt: Optional[bytes] = None
        self._base_pts_raw: Optional[int] = None
        self._prev_pts_raw: Optional[int] = None
        self._accum_pts: float = 0.0

    def _emit_current(self, cut_off: int, tail_carry: bytes) -> None:
        if cut_off <= 0:
            return
        seg_bytes = bytes(self._cur_seg[:cut_off])
        del self._cur_seg[:cut_off]
        self.on_segment(self._cur_idx, seg_bytes)
        self._cur_idx += 1
        if tail_carry and not (self._cur_seg.startswith(self._pat_pkt or b"\xff")):
            # If splitting did not start at PAT (e.g. non-standard muxer), prepend PAT+PMT
            hdr = (self._pat_pkt or b"") + (self._pmt_pkt or b"")
            if hdr and not bytes(self._cur_seg).startswith(hdr[:4]):
                self._cur_seg[:0] = hdr

    def _parse_pes_pts_raw(self, pkt: bytes, adapt_len: int) -> Optional[int]:
        pes_off = 4 + (adapt_len + 1 if adapt_len >= 0 else 0)
        if pes_off + 14 > 188 or pkt[pes_off:pes_off + 3] != b"\x00\x00\x01":
            return None
        if not (pkt[pes_off + 7] & 0x80):
            return None
        b = pkt[pes_off + 9:pes_off + 14]
        return (
            ((b[0] & 0x0E) << 29)
            | (b[1] << 22)
            | ((b[2] & 0xFE) << 14)
            | (b[3] << 7)
            | (b[4] >> 1)
        )

    def _process_packet(self, pkt: bytes) -> None:
        if len(pkt) != 188 or pkt[0] != 0x47:
            return
        pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
        pusi = (pkt[1] & 0x40) != 0
        afc = (pkt[3] >> 4) & 0x3
        adapt_len = pkt[4] if (afc & 0x2) and len(pkt) > 4 else -1
        pkt_start_in_seg = len(self._cur_seg)
        self._cur_seg.extend(pkt)

        if pid == 0 and pusi:
            self._pat_pkt = pkt
            self._last_pat_off = pkt_start_in_seg
            if self._pmt_pid is None:
                off = 4 + (adapt_len + 1 if adapt_len >= 0 else 0)
                if off + 1 < 188:
                    off += 1 + pkt[off]
                    if off + 12 <= 188:
                        self._pmt_pid = ((pkt[off + 10] & 0x1F) << 8) | pkt[off + 11]
        elif self._pmt_pid is not None and pid == self._pmt_pid and pusi:
            self._pmt_pkt = pkt
            if self._vid_pid is None:
                off = 4 + (adapt_len + 1 if adapt_len >= 0 else 0)
                if off + 1 < 188:
                    off += 1 + pkt[off]
                    if off + 12 <= 188:
                        pil = ((pkt[off + 10] & 0x0F) << 8) | pkt[off + 11]
                        sec_len = ((pkt[off + 1] & 0x0F) << 8) | pkt[off + 2]
                        pos = off + 12 + pil
                        sec_end = min(188, off + 3 + sec_len - 4)
                        while pos + 5 <= sec_end:
                            stype = pkt[pos]
                            epid = ((pkt[pos + 1] & 0x1F) << 8) | pkt[pos + 2]
                            es_il = ((pkt[pos + 3] & 0x0F) << 8) | pkt[pos + 4]
                            if stype in _TS_VIDEO_STREAM_TYPES and self._vid_pid is None:
                                self._vid_pid = epid
                            elif stype in (0x0F, 0x03, 0x04, 0x81) and self._aud_pid is None:
                                self._aud_pid = epid
                            pos += 5 + es_il
        elif ((self._vid_pid is not None and pid == self._vid_pid)
              or (self._vid_pid is None and self._aud_pid is not None and pid == self._aud_pid)) and pusi:
            is_vid = pid == self._vid_pid
            rai = True if not is_vid else ((afc & 0x2) and adapt_len > 0 and (pkt[5] & 0x40) != 0)
            if not rai:
                return
            pts_raw = self._parse_pes_pts_raw(pkt, adapt_len)
            if pts_raw is None:
                return
            if self._base_pts_raw is None:
                self._base_pts_raw = pts_raw
                self._prev_pts_raw = pts_raw
                self._accum_pts = 0.0
            else:
                delta_ticks = (pts_raw - self._prev_pts_raw) & ((1 << 33) - 1)
                if delta_ticks > (1 << 32):
                    delta_ticks -= (1 << 33)
                self._accum_pts += delta_ticks / 90000.0
                self._prev_pts_raw = pts_raw

            while self._tgt_pos < len(self.targets) and self._accum_pts >= self.targets[self._tgt_pos]:
                # Cut cleanly right before the PAT+PMT+Keyframe block when adjacent (within 6 pkts).
                if self._last_pat_off > 0 and (pkt_start_in_seg - self._last_pat_off) <= 6 * 188:
                    cut_off = self._last_pat_off
                    carry = b""
                else:
                    cut_off = pkt_start_in_seg
                    carry = b"need_hdr"
                self._tgt_pos += 1
                if cut_off > 0:
                    self._emit_current(cut_off, carry)
                    self._last_pat_off = -1
                    break

    def feed(self, data: bytes) -> None:
        if not data:
            return
        self._buf.extend(data)
        pos = 0
        n = len(self._buf)
        while pos + 188 <= n:
            if self._buf[pos] != 0x47:
                sync = self._buf.find(b"\x47", pos + 1)
                if sync < 0:
                    self._buf.clear()
                    return
                pos = sync
                if pos + 188 > n:
                    break
            self._process_packet(bytes(self._buf[pos:pos + 188]))
            pos += 188
        if pos > 0:
            del self._buf[:pos]

    def finish(self) -> None:
        if self._cur_seg:
            self.on_segment(self._cur_idx, bytes(self._cur_seg))
            self._cur_seg.clear()
            self._cur_idx += 1


@dataclass
class _Mp4ItemState:
    key: str
    url: str
    headers: Dict[str, str]
    declared_duration: float = 0.0
    refresh_fn: Optional[Callable[[str], Optional[Tuple[str, Dict[str, str]]]]] = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    probed: bool = False
    total_size: int = 0
    head_bytes: bytes = b""
    tail_start: int = 0
    tail_bytes: bytes = b""
    meta: Mp4Meta = field(default_factory=Mp4Meta)
    bounds: List[float] = field(default_factory=list)
    kf_aligned: bool = False
    timeline_offset: float = 0.0
    seg_cache: SegmentCache = field(default_factory=lambda: SegmentCache(max_segments=64))
    worker: Optional["_RollingWorker"] = None


class _RollingWorker:
    """Single rolling ffmpeg remux process + lookahead demand coordination."""

    def __init__(self, item: _Mp4ItemState, start_idx: int, feed_url: str):
        self.item = item
        self.start_idx = start_idx
        self.feed_url = feed_url
        self.max_requested = start_idx
        self.latest_produced = start_idx - 1
        self.closed = False
        self.done = False
        self.error = ""
        self.cond = threading.Condition()
        self.proc: Optional[subprocess.Popen] = None
        self.last_touch = time.monotonic()

    def touch(self, seg_idx: int) -> None:
        with self.cond:
            if seg_idx > self.max_requested:
                self.max_requested = seg_idx
            self.last_touch = time.monotonic()
            self.cond.notify_all()

    def mark_produced(self, seg_idx: int, data: bytes) -> None:
        self.item.seg_cache.put(f"{self.item.key}:{seg_idx}", data)
        if seg_idx == self.start_idx:
            log(f"mp4_slicer: ready first seg {self.item.key}@{seg_idx} ({len(data)} bytes)", logging.INFO)
        with self.cond:
            if seg_idx > self.latest_produced:
                self.latest_produced = seg_idx
            self.cond.notify_all()

    def wait_for_demand(self, stop_flag: Callable[[], bool]) -> bool:
        """Pause upstream feed when lookahead buffer is full; False if worker closed."""
        while not self.closed and not stop_flag():
            with self.cond:
                if self.latest_produced < self.max_requested + LOOKAHEAD_SEGS:
                    return True
                if time.monotonic() - self.last_touch > IDLE_WORKER_TTL_S:
                    threading.Thread(target=self.stop, daemon=True).start()
                    return False
                self.cond.wait(timeout=0.15)
        return False

    def stop(self) -> None:
        with self.cond:
            if self.closed:
                return
            self.closed = True
            self.cond.notify_all()
        p = self.proc
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass
            try:
                p.wait(timeout=1.5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    def run(self) -> None:
        bounds = self.item.bounds
        n_segs = max(1, len(bounds) - 1)
        start_t = bounds[self.start_idx]
        targets: List[float] = []
        for m in range(self.start_idx + 1, n_segs):
            prev_b = bounds[m - 1]
            b = bounds[m]
            gap = max(0.2, b - prev_b)
            margin = min(0.25, 0.25 * gap)
            targets.append(max(0.05, (b - start_t) - margin))

        ff = _ffmpeg_bin()
        if not ff:
            with self.cond:
                self.error = "ffmpeg missing"
                self.done = True
                self.cond.notify_all()
            return

        cmd = [ff, "-nostdin", "-loglevel", "error", "-y"]
        use_direct = ".m3u8" in self.item.url.split("?", 1)[0].lower()
        if use_direct:
            ua = self.item.headers.get("User-Agent")
            if ua:
                cmd += ["-user_agent", ua]
            extra_h = "".join(f"{k}: {v}\r\n" for k, v in self.item.headers.items() if k.lower() != "user-agent")
            if extra_h:
                cmd += ["-headers", extra_h]
        if start_t > 0:
            ss_val = start_t + 0.10 if (self.item.kf_aligned and not use_direct) else start_t
            cmd += ["-ss", f"{ss_val:.3f}"]
        cmd += ["-i", self.item.url if use_direct else self.feed_url, "-map", "0:v:0?", "-map", "0:a:0?"]

        meta = self.item.meta
        if self.item.kf_aligned and meta.can_copy_video:
            cmd += ["-c:v", "copy"]
        else:
            # Force periodic keyframes when source is not clean copyable MP4 keyframes
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-g", "60",
                    "-force_key_frames", f"expr:gte(t,n_forced*{DEFAULT_SLICE_SEC:.1f})"]
        if meta.can_copy_audio:
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-b:a", "160k"]

        ts_offset = max(0.0, float(self.item.timeline_offset or 0.0) + start_t)
        if ts_offset > 0:
            cmd += ["-output_ts_offset", f"{ts_offset:.3f}"]
        cmd += ["-mpegts_flags", "+resend_headers+pat_pmt_at_frames", "-f", "mpegts", "pipe:1"]

        splitter = _TsStreamSplitter(
            target_rel_offsets=targets,
            on_segment=self.mark_produced,
            start_idx=self.start_idx,
        )

        try:
            self.proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=NO_WINDOW,
                preexec_fn=_PDEATHSIG,
            )
            fd = self.proc.stdout.fileno() if self.proc.stdout is not None else -1
            while not self.closed and fd >= 0:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                splitter.feed(chunk)
            if not self.closed:
                splitter.finish()
            rc = self.proc.wait(timeout=3) if self.proc.poll() is None else self.proc.returncode
            if not self.closed and rc != 0:
                err_txt = (self.proc.stderr.read().decode("utf-8", "replace") if self.proc.stderr else "").strip()
                self.error = err_txt[:200] or f"ffmpeg exit {rc}"
                log(f"mp4_slicer: worker {self.item.key}@{self.start_idx} error: {self.error}", logging.WARNING)
        except Exception as e:
            if not self.closed:
                self.error = str(e)
                log(f"mp4_slicer: worker exception {self.item.key}@{self.start_idx}: {e}", logging.WARNING)
        finally:
            if self.proc is not None:
                try:
                    if self.proc.poll() is None:
                        self.proc.kill()
                        self.proc.wait(timeout=1)
                except Exception:
                    pass
                for stream in (self.proc.stdout, self.proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
            with self.cond:
                self.done = True
                self.cond.notify_all()


class _ThreadedLoopbackServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Mp4HlsSlicer:
    """Thread-safe coordinator slicing progressive media URLs into seekable MPEG-TS segments."""

    def __init__(self, slice_sec: float = DEFAULT_SLICE_SEC):
        self.slice_sec = slice_sec
        self._lock = threading.Lock()
        self._items: OrderedDict[str, _Mp4ItemState] = OrderedDict()
        self._token_to_item: Dict[str, _Mp4ItemState] = {}
        self._client = FetchClient(pacer=NullPacer(max_bytes=0))
        self._httpd: Optional[_ThreadedLoopbackServer] = None
        self._port: int = 0
        self._closed = False

    def _ensure_feed_server(self) -> int:
        with self._lock:
            if self._httpd is not None:
                return self._port
            slicer = self

            class FeedHandler(http.server.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format, *args):
                    pass

                def handle(self):
                    try:
                        super().handle()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass

                def do_HEAD(self):
                    self._serve(head_only=True)

                def do_GET(self):
                    self._serve(head_only=False)

                def _serve(self, head_only: bool):
                    parts = self.path.split("?", 1)[0].strip("/").split("/")
                    if len(parts) < 2 or parts[0] != "mp4":
                        self.send_error(404)
                        return
                    token = parts[1]
                    item = slicer._token_to_item.get(token)
                    if item is None:
                        self.send_error(404)
                        return
                    slicer._handle_feed_request(self, item, head_only=head_only)

            self._httpd = _ThreadedLoopbackServer(("127.0.0.1", 0), FeedHandler)
            self._port = int(self._httpd.server_address[1])
            threading.Thread(target=self._httpd.serve_forever, daemon=True, name="Mp4FeedServer").start()
            return self._port

    def _handle_feed_request(self, handler: http.server.BaseHTTPRequestHandler, item: _Mp4ItemState, head_only: bool) -> None:
        total = item.total_size
        rng = handler.headers.get("Range")
        start = 0
        end = total - 1 if total > 0 else None
        is_range = False
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
            if m and (m.group(1) or m.group(2)):
                is_range = True
                a, b = m.group(1), m.group(2)
                if not a and total > 0:
                    start = max(0, total - int(b))
                    end = total - 1
                else:
                    start = int(a or 0)
                    end = min(int(b), total - 1) if (b and total > 0) else (int(b) if b else (total - 1 if total > 0 else None))

        if total > 0 and start >= total:
            handler.send_response(416)
            handler.send_header("Content-Range", f"bytes */{total}")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return

        clen = (end - start + 1) if end is not None else None
        handler.send_response(206 if is_range else 200)
        handler.send_header("Content-Type", "video/mp4")
        handler.send_header("Accept-Ranges", "bytes")
        if is_range and end is not None:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{total if total > 0 else '*'}")
        if clen is not None:
            handler.send_header("Content-Length", str(clen))
        handler.send_header("Connection", "close")
        handler.end_headers()
        if head_only:
            return

        pos = start
        # Serve cached head (ftyp + moov) and tail (non-faststart moov) straight from RAM
        head_len = len(item.head_bytes)
        if pos < head_len and (end is None or end >= pos):
            stop = min(head_len - 1, end) if end is not None else (head_len - 1)
            handler.wfile.write(item.head_bytes[pos:stop + 1])
            pos = stop + 1

        if end is not None and pos > end:
            return

        if item.tail_bytes and pos >= item.tail_start:
            rel_s = pos - item.tail_start
            if rel_s < len(item.tail_bytes):
                tail_end = len(item.tail_bytes) - 1
                rel_e = min(tail_end, end - item.tail_start) if end is not None else tail_end
                handler.wfile.write(item.tail_bytes[rel_s:rel_e + 1])
                pos += (rel_e - rel_s + 1)
                if end is not None and pos > end:
                    return

        # Fetch remaining mdat bytes upstream in bounded 16MB slices with lookahead pacing
        worker = item.worker
        while not self._closed and (end is None or pos <= end):
            if worker is not None and not worker.wait_for_demand(lambda: self._closed):
                break
            req_end = min(end, pos + 16 * 1024 * 1024 - 1) if end is not None else (pos + 16 * 1024 * 1024 - 1)
            if item.tail_bytes and pos < item.tail_start <= req_end:
                req_end = item.tail_start - 1
            rng_hdr = f"bytes={pos}-{req_end}"
            resp = None
            try:
                resp = self._client.fetch(item.url, headers=item.headers, range_header=rng_hdr, timeout=15)
                if resp.status_code in (403, 410) and item.refresh_fn is not None:
                    resp.close()
                    refreshed = item.refresh_fn(item.url)
                    if refreshed and refreshed[0]:
                        item.url = refreshed[0]
                        if refreshed[1]:
                            item.headers = dict(refreshed[1])
                        resp = self._client.fetch(item.url, headers=item.headers, range_header=rng_hdr, timeout=15)
                if resp.status_code not in (200, 206):
                    break
                if resp.status_code == 200 and pos > 0:
                    break
                for chunk in resp.iter_content(131072):
                    if not chunk:
                        continue
                    if self._closed or (worker is not None and not worker.wait_for_demand(lambda: self._closed)):
                        return
                    if end is not None and pos + len(chunk) > end + 1:
                        chunk = chunk[:end + 1 - pos]
                    handler.wfile.write(chunk)
                    pos += len(chunk)
                    if end is not None and pos > end:
                        break
            except (BrokenPipeError, ConnectionResetError, OSError):
                break
            except Exception as e:
                log(f"mp4_slicer: upstream feed error at {pos}: {e}", logging.DEBUG)
                break
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
            if item.tail_bytes and pos == item.tail_start:
                rel_e = min(len(item.tail_bytes) - 1, end - item.tail_start) if end is not None else (len(item.tail_bytes) - 1)
                if rel_e >= 0:
                    handler.wfile.write(item.tail_bytes[:rel_e + 1])
                    pos += rel_e + 1

    def _item_token(self, key: str) -> str:
        return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]

    def _get_or_create_item(
        self,
        item_key: str,
        url: str,
        headers: Optional[Dict[str, str]],
        duration: float,
        refresh_fn: Optional[Callable[[str], Optional[Tuple[str, Dict[str, str]]]]] = None,
    ) -> _Mp4ItemState:
        with self._lock:
            it = self._items.get(item_key)
            if it is not None:
                self._items.move_to_end(item_key)
                if url and url != it.url:
                    it.url = url
                if headers:
                    it.headers = dict(headers)
                if duration > 0 and it.declared_duration <= 0:
                    it.declared_duration = float(duration)
                if refresh_fn is not None:
                    it.refresh_fn = refresh_fn
                return it

            while len(self._items) >= 6:
                ev_key, ev_it = self._items.popitem(last=False)
                self._token_to_item.pop(self._item_token(ev_key), None)
                if ev_it.worker is not None:
                    ev_it.worker.stop()

            it = _Mp4ItemState(
                key=item_key,
                url=url,
                headers=dict(headers or {}),
                declared_duration=float(duration or 0.0),
                refresh_fn=refresh_fn,
            )
            self._items[item_key] = it
            self._token_to_item[self._item_token(item_key)] = it
            return it

    def _fetch_range_bytes(self, item: _Mp4ItemState, start: int, end: int) -> Tuple[int, int, bytes]:
        resp = self._client.fetch(item.url, headers=item.headers, range_header=f"bytes={start}-{end}", timeout=12)
        if resp.status_code in (403, 410) and item.refresh_fn is not None:
            resp.close()
            refreshed = item.refresh_fn(item.url)
            if refreshed and refreshed[0]:
                item.url = refreshed[0]
                if refreshed[1]:
                    item.headers = dict(refreshed[1])
                resp = self._client.fetch(item.url, headers=item.headers, range_header=f"bytes={start}-{end}", timeout=12)
        try:
            total = item.total_size
            cr = resp.headers.get("Content-Range") or resp.headers.get("content-range") or ""
            m_tot = re.match(r"bytes\s+\d+-\d+/(\d+)", cr)
            if m_tot:
                total = int(m_tot.group(1))
            elif resp.status_code == 200:
                cl = resp.headers.get("Content-Length") or resp.headers.get("content-length") or ""
                if cl.isdigit():
                    total = int(cl)
            data = resp.read() if resp.status_code in (200, 206) else b""
            return resp.status_code, total, data
        finally:
            resp.close()

    def _ensure_probed(self, item: _Mp4ItemState) -> None:
        if item.probed:
            return
        is_hls = ".m3u8" in item.url.split("?", 1)[0].lower()
        if is_hls:
            dur = item.declared_duration
            if dur <= 0:
                dur = self._ffprobe_duration(item)
            if dur > 0:
                item.declared_duration = dur
            item.bounds, item.kf_aligned = compute_segment_bounds(dur if dur > 0 else self.slice_sec, slice_sec=self.slice_sec, keyframes=None)
            item.meta.can_copy_video = True
            item.meta.can_copy_audio = False
            item.probed = True
            return
        t0 = time.monotonic()
        moov_slice = b""
        try:
            st, total, chunk0 = self._fetch_range_bytes(item, 0, PROBE_HEAD_BYTES - 1)
            if total > 0:
                item.total_size = total
            if st in (200, 206) and len(chunk0) >= 8:
                item.head_bytes = chunk0
                moov_off, moov_end, mdat_end = -1, -1, -1
                off = 0
                for typ, b_start, _, b_end in _iter_boxes(chunk0, 0, len(chunk0)):
                    off = b_end
                    if typ == "moov":
                        moov_off, moov_end = b_start, b_end
                        break
                    if typ == "mdat":
                        mdat_end = b_end
                        break
                if moov_off >= 0:
                    if moov_end > len(chunk0) and (moov_end - moov_off) <= MAX_CACHED_MOOV_BYTES:
                        st2, _, rest = self._fetch_range_bytes(item, len(chunk0), moov_end - 1)
                        if st2 in (200, 206) and rest:
                            item.head_bytes = chunk0 + rest
                    moov_slice = item.head_bytes[moov_off:moov_end]
                elif mdat_end > 0 and total > mdat_end and (total - mdat_end) <= MAX_CACHED_MOOV_BYTES:
                    st2, _, trailer = self._fetch_range_bytes(item, mdat_end, total - 1)
                    if st2 in (200, 206) and trailer:
                        item.tail_start = mdat_end
                        item.tail_bytes = trailer
                        moov_slice = trailer
                if moov_slice:
                    item.meta = parse_mp4_moov(moov_slice)
                    log(
                        f"mp4_slicer: probed moov for {item.key} in {time.monotonic()-t0:.2f}s "
                        f"({len(item.meta.keyframes)} kfs, dur={item.meta.duration:.1f}s, "
                        f"v={item.meta.video_codec}, a={item.meta.audio_codec})",
                        logging.INFO,
                    )
        except Exception as e:
            log(f"mp4_slicer: moov probe failed for {item.key}: {e}", logging.DEBUG)

        dur = item.declared_duration if item.declared_duration > 0 else item.meta.duration
        if dur <= 0:
            dur = self._ffprobe_duration(item)
        if dur > 0:
            item.declared_duration = dur
        item.bounds, item.kf_aligned = compute_segment_bounds(
            dur if dur > 0 else self.slice_sec,
            slice_sec=self.slice_sec,
            keyframes=item.meta.keyframes,
        )
        item.probed = True

    def _ffprobe_duration(self, item: _Mp4ItemState) -> float:
        fp = _ffprobe_bin()
        if not fp:
            return 0.0
        try:
            pre = []
            ua = item.headers.get("User-Agent")
            if ua:
                pre += ["-user_agent", ua]
            extra = "".join(f"{k}: {v}\r\n" for k, v in item.headers.items() if k.lower() != "user-agent")
            if extra:
                pre += ["-headers", extra]
            out = subprocess.check_output(
                [fp, "-v", "error", *pre, "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", item.url],
                stdin=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=NO_WINDOW,
            ).decode("utf-8", "replace").strip()
            val = float(out)
            return val if val > 0 else 0.0
        except Exception:
            return 0.0

    def probe_duration(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        refresh_fn: Optional[Callable[[str], Optional[Tuple[str, Dict[str, str]]]]] = None,
    ) -> float:
        """Probe duration for a progressive media file without downloading its body."""
        if not url:
            return 0.0
        key = f"probe:{self._item_token(url.split('#', 1)[0])}"
        item = self._get_or_create_item(key, url, headers, 0.0, refresh_fn=refresh_fn)
        with item.lock:
            self._ensure_probed(item)
            return float(item.declared_duration or item.meta.duration or 0.0)

    def get_item_feed(
        self,
        item_key: str,
        url: str,
        duration: float,
        headers: Optional[Dict[str, str]] = None,
        refresh_fn: Optional[Callable[[str], Optional[Tuple[str, Dict[str, str]]]]] = None,
    ) -> Tuple[str, _Mp4ItemState]:
        """Ensure item `moov` is probed & cached, returning (loopback_or_direct_url, item_state)."""
        item = self._get_or_create_item(item_key, url, headers, duration, refresh_fn=refresh_fn)
        port = self._ensure_feed_server()
        feed_url = f"http://127.0.0.1:{port}/mp4/{self._item_token(item_key)}/stream.mp4"
        with item.lock:
            self._ensure_probed(item)
        use_direct = ".m3u8" in (item.url or "").split("?", 1)[0].lower()
        return (item.url if use_direct else feed_url), item

    def _fallback_white_response(
        self,
        item: _Mp4ItemState,
        cache_key: str,
        seg_idx: int,
        range_header: Optional[str],
    ) -> Optional[Tuple[int, List[Tuple[str, str]], bytes]]:
        bounds = item.bounds
        if not bounds or seg_idx < 0 or seg_idx >= len(bounds) - 1:
            return None
        start_t = bounds[seg_idx]
        seg_dur = max(1.0, bounds[seg_idx + 1] - start_t)
        ts_offset = max(0.0, float(item.timeline_offset or 0.0) + start_t)
        log(f"mp4_slicer: item={item.key} seg={seg_idx} failed; serving dummy white frame slate", logging.WARNING)
        slate = generate_white_ts_chunk(duration=seg_dur, ts_offset=ts_offset)
        if not slate:
            return None
        item.seg_cache.put(cache_key, slate)
        return format_range_response(slate, range_header)

    def get_segment(
        self,
        item_key: str,
        url: str,
        seg_idx: int,
        duration: float,
        headers: Optional[Dict[str, str]] = None,
        refresh_fn: Optional[Callable[[str], Optional[Tuple[str, Dict[str, str]]]]] = None,
        range_header: Optional[str] = None,
        timeline_offset: float = 0.0,
    ) -> Tuple[int, List[Tuple[str, str]], bytes]:
        """Return (status_code, headers_list, body_bytes) for virtual segment `seg_idx`."""
        item = self._get_or_create_item(item_key, url, headers, duration, refresh_fn=refresh_fn)
        cache_key = f"{item_key}:{seg_idx}"
        with item.lock:
            if abs(item.timeline_offset - float(timeline_offset or 0.0)) > 0.5:
                item.timeline_offset = float(timeline_offset or 0.0)
                item.seg_cache.clear()
                if item.worker is not None:
                    item.worker.stop()
                    item.worker = None

        cached = item.seg_cache.get(cache_key)
        if cached is not None:
            if item.worker is not None and not item.worker.closed:
                item.worker.touch(seg_idx)
            return format_range_response(cached, range_header)

        port = self._ensure_feed_server()
        feed_url = f"http://127.0.0.1:{port}/mp4/{self._item_token(item_key)}/stream.mp4"

        with item.lock:
            self._ensure_probed(item)
            n_segs = max(1, len(item.bounds) - 1)
            if seg_idx < 0 or seg_idx >= n_segs:
                return 404, [("Content-Length", "0")], b""

            cached = item.seg_cache.get(cache_key)
            if cached is not None:
                if item.worker is not None and not item.worker.closed:
                    item.worker.touch(seg_idx)
                return format_range_response(cached, range_header)

            w = item.worker
            need_new = (
                w is None
                or w.closed
                or w.done
                or seg_idx < w.start_idx
                or (seg_idx <= w.latest_produced and cached is None)
                or seg_idx > max(w.max_requested, w.latest_produced) + 6
            )
            if need_new:
                if w is not None:
                    w.stop()
                # Free upstream bandwidth on other items when user switches/seeks to a new video
                with self._lock:
                    others = [other.worker for k, other in self._items.items() if k != item_key and other.worker is not None and not other.worker.closed]
                for ow in others:
                    ow.stop()
                w = _RollingWorker(item=item, start_idx=seg_idx, feed_url=feed_url)
                item.worker = w
                log(
                    f"mp4_slicer: seek worker start item={item_key} seg={seg_idx}/{n_segs} "
                    f"at {item.bounds[seg_idx]:.1f}s ({'copy' if item.kf_aligned and item.meta.can_copy_video else 'remux'})",
                    logging.INFO,
                )
                threading.Thread(target=w.run, daemon=True, name=f"Mp4Slicer-{seg_idx}").start()
            else:
                w.touch(seg_idx)

        # Wait outside item.lock for this segment to complete
        deadline = time.monotonic() + SEGMENT_WAIT_TIMEOUT_S
        while True:
            cached = item.seg_cache.get(cache_key)
            if cached is not None:
                return format_range_response(cached, range_header)
            with w.cond:
                if w.closed or w.done:
                    cached = item.seg_cache.get(cache_key)
                    if cached is not None:
                        return format_range_response(cached, range_header)
                    fb = self._fallback_white_response(item, cache_key, seg_idx, range_header)
                    return fb if fb is not None else (502, [("Content-Length", "0")], b"")
                rem = deadline - time.monotonic()
                if rem <= 0:
                    fb = self._fallback_white_response(item, cache_key, seg_idx, range_header)
                    return fb if fb is not None else (504, [("Content-Length", "0")], b"")
                w.cond.wait(timeout=min(0.25, rem))

    def close(self) -> None:
        self._closed = True
        with self._lock:
            items = list(self._items.values())
            self._items.clear()
            self._token_to_item.clear()
            httpd = self._httpd
            self._httpd = None
        for it in items:
            if it.worker is not None:
                it.worker.stop()
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass
