"""Virtual Stitched MP4 Server for Fragmented MP4 (fMP4) HLS Playlists.

Synthesizes a virtual, monolithic seekable MP4 presentation (/video.mp4)
from an initialization fragment (#EXT-X-MAP) and sequential fMP4 media segments.
Enables native seeking and playback on devices (like 4XVR on Oculus Quest 2)
whose HLS parsers reject fMP4 playlists, with 0 MB disk spooling.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import http.server
import json
import logging
import os
import re
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, List, Optional, Tuple

from ..config import DLNA_VOD_CF, _PROXY_STATS
from ..core.pacer import NullPacer, PacerBase
from ..utils import log
from .base import bind_server_with_fallback
from .fetch import FetchClient
from .segment_cache import SegmentCache


_SEG_HEAD_BYTES = 16384  # enough for the moof's tfhd/tfdt (a 2160p moof is ~6 KB)
_INDEX_TTL = 7 * 86400   # measured segment sizes are reused this long (recast, resume, another device)
_INDEX_KEEP = 40         # newest index files kept


def _index_cache_file(init_url: str, segment_urls: List[str]) -> str:
    """Where the measured sizes of this rendition are kept. Keyed by the URL paths without their query
    (signed hash/expires/ip change on every page load; the segments don't)."""
    from ..config.paths import slc_home
    paths = "\n".join(urllib.parse.urlsplit(u).path for u in [init_url] + list(segment_urls))
    host = urllib.parse.urlsplit(init_url).hostname or ""
    key = hashlib.sha1(f"{host}\n{paths}".encode()).hexdigest()[:16]
    return os.path.join(slc_home(), "stitch-index", key + ".json")


def _load_index(path: str, n: int) -> Optional[Tuple[List[int], List[Optional[int]]]]:
    try:
        if time.time() - os.path.getmtime(path) > _INDEX_TTL:
            return None
        with open(path) as f:
            d = json.load(f)
        sizes, tfdts = d.get("sizes") or [], d.get("tfdts") or []
        if len(sizes) == n and len(tfdts) == n and all(isinstance(x, int) and x > 0 for x in sizes):
            return sizes, tfdts
        log(f"stitch: saved sizes don't fit this playlist ({len(sizes)} vs {n} segments); measuring", logging.DEBUG)
    except FileNotFoundError:
        pass
    except Exception as e:
        log(f"stitch: saved sizes unreadable ({type(e).__name__}: {e}); measuring", logging.DEBUG)
    return None


def _save_index(path: str, sizes: List[int], tfdts: List[Optional[int]]) -> None:
    try:
        d = os.path.dirname(path)
        os.makedirs(d, mode=0o700, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"sizes": sizes, "tfdts": tfdts}, f)
        os.replace(tmp, path)
        old = sorted((os.path.join(d, x) for x in os.listdir(d) if x.endswith(".json")),
                     key=os.path.getmtime, reverse=True)[_INDEX_KEEP:]
        for x in old:
            os.remove(x)
    except Exception as e:
        log(f"stitch: couldn't save the measured sizes ({type(e).__name__}: {e})", logging.DEBUG)


def _iter_boxes(b: bytes, off: int, end: int):
    """Yields (type, box_start, payload_start, box_end) for ISO-BMFF boxes in b[off:end]."""
    while off + 8 <= end:
        size, typ = struct.unpack(">I4s", b[off:off + 8])
        hdr = 8
        if size == 1:
            if off + 16 > end:
                return
            size = struct.unpack(">Q", b[off + 8:off + 16])[0]
            hdr = 16
        elif size == 0:
            size = end - off
        if size < hdr:
            return
        yield typ.decode("latin-1"), off, off + hdr, off + size
        off += size


def _find_box(b: bytes, path: List[str], off: int = 0, end: Optional[int] = None):
    """Returns (payload_start, box_end) of every box matching path, e.g. ['moov', 'trak']."""
    end = len(b) if end is None else end
    out = []
    for typ, _, ps, be in _iter_boxes(b, off, end):
        if typ != path[0]:
            continue
        if len(path) == 1:
            out.append((ps, be))
        elif be <= len(b):
            out.extend(_find_box(b, path[1:], ps, be))
    return out


def build_chpl_box(chapters: List[Tuple[float, str]]) -> bytes:
    """Build a QuickTime/Nero chpl chapter box wrapped in udta."""
    chpl_body = bytearray()
    chpl_body.append(1)  # version 1 (64-bit timestamps in 100ns units)
    chpl_body.extend(b"\x00\x00\x00")  # flags
    chpl_body.append(0)  # reserved
    chpl_body.extend(struct.pack(">I", len(chapters)))
    for start_sec, title in chapters:
        ts_100ns = int(round(start_sec * 10_000_000))
        title_b = (title or "Chapter").encode("utf-8")[:255]
        chpl_body.extend(struct.pack(">QB", ts_100ns, len(title_b)))
        chpl_body.extend(title_b)
    chpl_box = struct.pack(">I4s", 8 + len(chpl_body), b"chpl") + chpl_body
    udta_box = struct.pack(">I4s", 8 + len(chpl_box), b"udta") + chpl_box
    return udta_box


def inject_chapters_into_moov(init_bytes: bytes, chapters: List[Tuple[float, str]]) -> bytes:
    """Inject udta.chpl chapter markers into the moov box of an MP4 init fragment."""
    if not chapters:
        return init_bytes
    udta_box = build_chpl_box(chapters)
    off = 0
    while off < len(init_bytes):
        if off + 8 > len(init_bytes):
            break
        sz = struct.unpack(">I", init_bytes[off:off + 4])[0]
        typ = init_bytes[off + 4:off + 8]
        if sz == 1:
            if off + 16 > len(init_bytes):
                break
            sz = struct.unpack(">Q", init_bytes[off + 8:off + 16])[0]
            hdr = 16
        else:
            hdr = 8
        if sz < hdr:
            break
        if typ == b"moov":
            moov_payload = init_bytes[off + hdr:off + sz]
            new_moov = struct.pack(">I4s", hdr + len(moov_payload) + len(udta_box), b"moov") + moov_payload + udta_box
            return init_bytes[:off] + new_moov + init_bytes[off + sz:]
        off += sz
    return init_bytes


def _video_track(init: bytes) -> Optional[Tuple[int, int, int]]:
    """(track_id, timescale, duration) of the first video track in an init fragment."""
    for ps, be in _find_box(init, ["moov", "trak"]):
        hdlr = _find_box(init, ["mdia", "hdlr"], ps, be)
        if not hdlr or init[hdlr[0][0] + 8:hdlr[0][0] + 12] != b"vide":
            continue
        tkhd = _find_box(init, ["tkhd"], ps, be)
        mdhd = _find_box(init, ["mdia", "mdhd"], ps, be)
        if not tkhd or not mdhd:
            continue
        t, m = tkhd[0][0], mdhd[0][0]
        track_id = struct.unpack(">I", init[t + 12:t + 16] if init[t] == 0 else init[t + 20:t + 24])[0]
        if init[m] == 0:
            timescale, duration = struct.unpack(">II", init[m + 12:m + 20])
        else:
            timescale, duration = struct.unpack(">IQ", init[m + 20:m + 32])
        return track_id, timescale, duration
    return None


def _video_height(init: bytes) -> int:
    """The video track's height from its tkhd (16.16 fixed point at the end of the box), 0 if unknown."""
    for ps, be in _find_box(init, ["moov", "trak"]):
        hdlr = _find_box(init, ["mdia", "hdlr"], ps, be)
        if not hdlr or init[hdlr[0][0] + 8:hdlr[0][0] + 12] != b"vide":
            continue
        tkhd = _find_box(init, ["tkhd"], ps, be)
        if tkhd:
            return struct.unpack(">I", init[tkhd[0][1] - 4:tkhd[0][1]])[0] >> 16
    return 0


# A generous peak per height (bits/s) when the playlist declares none: well above what sites serve
# (flixcdn 1080p AV1 declares ~1.4-5.5 Mbit/s). Too high only costs LAN bytes; too low damages video.
_PEAK_BY_HEIGHT = ((240, 2_000_000), (480, 4_000_000), (720, 8_000_000), (1080, 14_000_000),
                   (1440, 24_000_000), (2160, 40_000_000), (99999, 60_000_000))


def _segment_tfdt(head: bytes, track_id: int) -> Optional[int]:
    """baseMediaDecodeTime of track_id from the first moof in a segment's leading bytes."""
    for ps, be in _find_box(head, ["moof", "traf"]):
        tfhd = _find_box(head, ["tfhd"], ps, min(be, len(head)))
        tfdt = _find_box(head, ["tfdt"], ps, min(be, len(head)))
        if not tfhd or not tfdt or struct.unpack(">I", head[tfhd[0][0] + 4:tfhd[0][0] + 8])[0] != track_id:
            continue
        d = tfdt[0][0]
        if head[d] == 1:
            return struct.unpack(">Q", head[d + 4:d + 12])[0]
        return struct.unpack(">I", head[d + 4:d + 8])[0]
    return None


def build_sidx(track_id: int, timescale: int, earliest: int, sizes: List[int], durations: List[int]) -> bytes:
    """A version 1 sidx box with one reference per segment; segments start right after it."""
    refs = b"".join(
        struct.pack(">III", sz & 0x7FFFFFFF, dur, 0x90000000)  # starts_with_SAP=1, SAP_type=1
        for sz, dur in zip(sizes, durations)
    )
    body = struct.pack(">B3xIIQQHH", 1, track_id, timescale, earliest, 0, 0, len(sizes)) + refs
    return struct.pack(">I4s", 8 + len(body), b"sidx") + body


def _segment_durations(
    tfdts: List[Optional[int]],
    track_duration: int,
    timescale: int,
    extinf: Optional[List[float]],
) -> Optional[List[int]]:
    """Per-segment durations in timescale units: tfdt differences, else cumulative EXTINF."""
    n = len(tfdts)
    if all(t is not None for t in tfdts) and track_duration > tfdts[-1]:
        ends = tfdts[1:] + [track_duration]
        durs = [e - s for s, e in zip(tfdts, ends)]
        if all(d > 0 for d in durs):
            return durs
    if extinf and len(extinf) == n:
        acc, prev, durs = 0.0, 0, []
        for x in extinf:
            acc += x
            cur = round(acc * timescale)
            durs.append(cur - prev)
            prev = cur
        return durs
    return None


class StitchedSegmentIndex:
    """Byte-offset index mapping a virtual continuous MP4 to upstream fMP4 segments."""

    def __init__(
        self,
        init_bytes: bytes,
        segment_urls: List[str],
        segment_sizes: List[int],
        segment_times: Optional[List[float]] = None,
    ):
        self._lock = threading.Lock()
        # init_bytes is the whole header region: the init fragment, plus a sidx when one was built
        self.init_bytes = init_bytes
        self.segment_urls = list(segment_urls)
        self.segment_sizes = list(segment_sizes)
        self.segment_times = list(segment_times) if segment_times is not None else None
        # reserved mode: each segment's slot (from the declared peak bitrate), filled with a free box
        self.slot_by_url: Dict[str, int] = {}
        self.overflowed: set = set()
        self.prefetched: Dict[str, bytes] = {}   # segments read while building (handed to the server cache)

        # Calculate cumulative byte offsets
        # Offset 0 is the start of segment 0 (right after init_bytes)
        self.init_len = len(init_bytes)
        self.cumulative_offsets: List[int] = [self.init_len]

        running_offset = self.init_len
        for sz in segment_sizes:
            running_offset += sz
            self.cumulative_offsets.append(running_offset)

        self.total_size = running_offset

    def append_segments(
        self,
        new_urls: List[str],
        new_sizes: List[int],
        new_times: Optional[List[float]] = None,
    ) -> None:
        """Dynamically append media segments from another video to the end of the virtual MP4."""
        with self._lock:
            self.segment_urls.extend(new_urls)
            self.segment_sizes.extend(new_sizes)
            if self.segment_times is not None and new_times:
                self.segment_times.extend(new_times)
            running = self.cumulative_offsets[-1]
            for sz in new_sizes:
                running += sz
                self.cumulative_offsets.append(running)
            self.total_size = running
            log(f"stitch: appended {len(new_urls)} segments -> new total size {self.total_size / 1048576:.1f} MB", logging.INFO)

    def set_chapters(self, chapters: List[Tuple[float, str]]) -> None:
        """Inject chapter markers into the moov header for VR players (4XVR) chapter navigation."""
        with self._lock:
            new_init = inject_chapters_into_moov(self.init_bytes, chapters)
            if len(new_init) != len(self.init_bytes):
                delta = len(new_init) - len(self.init_bytes)
                self.init_bytes = new_init
                self.init_len = len(new_init)
                for i in range(len(self.cumulative_offsets)):
                    if i == 0:
                        self.cumulative_offsets[0] = self.init_len
                    else:
                        self.cumulative_offsets[i] += delta
                self.total_size += delta
                log(f"stitch: injected {len(chapters)} chapters into moov (init header is now {self.init_len} bytes)", logging.INFO)

    @classmethod
    def probe_and_build(
        cls,
        init_url: str,
        segment_urls: List[str],
        auth_headers: Optional[Dict[str, str]] = None,
        max_workers: int = 16,
        extinf: Optional[List[float]] = None,
        index: bool = True,
        pacer: Optional[PacerBase] = None,
    ) -> "StitchedSegmentIndex":
        """Fetches the init fragment, measures segment lengths in parallel, and indexes them with a sidx.

        Without a sidx, players (4XVR) read every fragment of the file to learn its seek points
        before starting, which through the CDN means downloading the whole video first.
        """
        headers = dict(auth_headers or {})
        client = FetchClient(pacer=pacer or NullPacer(), default_headers=headers)

        log(f"stitch: fetching init fragment {init_url.rsplit('/', 1)[-1]}", logging.INFO)
        init_bytes = client.fetch_bytes(init_url, timeout=12.0)
        log(f"stitch: init fragment size: {len(init_bytes)} bytes", logging.DEBUG)
        video = _video_track(init_bytes)
        if video is None:
            log("stitch: no video track in the init fragment; serving without a sidx", logging.WARNING)

        num_segs = len(segment_urls)
        segment_sizes: List[int] = [0] * num_segs
        segment_tfdts: List[Optional[int]] = [None] * num_segs

        def _probe_size(idx: int, url: str) -> Tuple[int, int]:
            # Ranged GET of the segment's start: the total size from Content-Range, and the tfdt
            try:
                resp = client.fetch(url, timeout=10.0, range_header=f"bytes=0-{_SEG_HEAD_BYTES - 1}")
                try:
                    cr = resp.headers.get("Content-Range") or ""
                    total = cr.rsplit("/", 1)[-1].strip() if resp.status_code == 206 else resp.headers.get("Content-Length", "")
                    head = b""
                    while len(head) < _SEG_HEAD_BYTES:
                        chunk = resp.read(_SEG_HEAD_BYTES - len(head))
                        if not chunk:
                            break
                        head += chunk
                finally:
                    resp.close()
                if video is not None:
                    segment_tfdts[idx] = _segment_tfdt(head, video[0])
                if total and total.isdigit() and int(total) > 0:
                    return idx, int(total)
            except Exception as e:
                log(f"stitch: ranged probe of segment {idx} failed ({e}); trying HEAD", logging.DEBUG)

            try:
                resp = client.fetch(url, timeout=10.0, range_header="bytes=0-0")
                try:
                    cr = resp.headers.get("Content-Range") or ""
                    if "/" in cr:
                        total_str = cr.rsplit("/", 1)[-1].strip()
                        if total_str.isdigit() and int(total_str) > 0:
                            return idx, int(total_str)
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit() and int(cl) > 0:
                        return idx, int(cl)
                finally:
                    resp.close()
            except Exception:
                pass

            # Last resort: full download
            try:
                b = client.fetch_bytes(url, timeout=15.0)
                return idx, len(b)
            except Exception as e:
                log(f"stitch: failed to measure segment {idx}: {e}", logging.WARNING)
                return idx, 0

        cache_file = _index_cache_file(init_url, segment_urls)
        saved = _load_index(cache_file, num_segs)
        if saved is not None and video is not None and saved[1][0] is None:
            saved = None                         # saved without tfdts; measure for a proper sidx
        if saved is not None:
            segment_sizes, segment_tfdts = list(saved[0]), list(saved[1])
            log(f"stitch: reusing the measured sizes of {num_segs} segments (saved earlier); no measuring", logging.INFO)
        else:
            took: List[float] = []

            def _timed(i, u):
                t = time.monotonic()
                r = _probe_size(i, u)
                took.append(time.monotonic() - t)
                return r

            t0 = time.monotonic()
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [executor.submit(_timed, i, u) for i, u in enumerate(segment_urls)]
                for fut in as_completed(futures):
                    idx, sz = fut.result()
                    segment_sizes[idx] = sz

            elapsed = time.monotonic() - t0
            took.sort()
            per = (f"; per request median {took[len(took) // 2]:.2f}s, slowest {took[-1]:.2f}s, "
                   f"{max_workers} at a time") if took else ""
            log(f"stitch: measured {num_segs} segments in {elapsed:.2f}s{per}", logging.INFO)
            if all(sz > 0 for sz in segment_sizes):
                _save_index(cache_file, segment_sizes, segment_tfdts)

        header = init_bytes
        if not index:
            log("stitch: serving without a sidx (index=none); the player reads fragments to find seek points", logging.INFO)
        elif video is not None:
            track_id, timescale, track_duration = video
            durations = _segment_durations(segment_tfdts, track_duration, timescale, extinf)
            known = sum(t is not None for t in segment_tfdts)
            if durations is None:
                log(f"stitch: no segment durations (tfdt {known}/{num_segs}, no EXTINF); serving without a sidx", logging.WARNING)
            elif not all(0 < sz < 2**31 for sz in segment_sizes):
                log("stitch: a segment size is unknown or too large for a sidx; serving without one", logging.WARNING)
            else:
                earliest = segment_tfdts[0] if segment_tfdts[0] is not None else 0
                sidx = build_sidx(track_id, timescale, earliest, segment_sizes, durations)
                header = init_bytes + sidx
                src = "tfdt" if known == num_segs else f"EXTINF (tfdt {known}/{num_segs})"
                log(f"stitch: sidx {len(sidx)} bytes, {num_segs} refs, {sum(durations) / timescale:.1f}s from {src}", logging.INFO)

        segment_times = None
        if extinf:
            acc = 0.0
            segment_times = []
            for d in extinf:
                segment_times.append(acc)
                acc += d

        return cls(header, segment_urls, segment_sizes, segment_times=segment_times)

    @classmethod
    def reserve_and_build(
        cls,
        init_url: str,
        segment_urls: List[str],
        extinf: List[float],
        peak_bps: int,
        auth_headers: Optional[Dict[str, str]] = None,
        pacer: Optional[PacerBase] = None,
    ) -> Optional["StitchedSegmentIndex"]:
        """A seekable MP4 with no measuring: every segment gets a slot sized from the playlist's declared
        peak bitrate (HLS: no segment's bitrate may exceed BANDWIDTH), and the sidx lists the slots. When a
        segment is served, its real bytes are followed by a `free` box filling the rest of its slot (MP4
        readers skip free boxes), so every offset in the index is exact. Costs: the init and the head of
        segment 0 (a player reads both first anyway), and padding on the LAN only. Returns None when it
        can't build one (no durations, no video track): the caller then measures, if allowed.
        Saved real sizes (from an earlier measuring) win: exact and unpadded."""
        n = len(segment_urls)
        if not extinf or len(extinf) != n:
            return None
        cache_file = _index_cache_file(init_url, segment_urls)
        saved = _load_index(cache_file, n)
        client = FetchClient(pacer=pacer or NullPacer(), default_headers=dict(auth_headers or {}))
        init_bytes = client.fetch_bytes(init_url, timeout=12.0)
        video = _video_track(init_bytes)
        if video is None:
            log("stitch: no video track in the init fragment; can't reserve sizes", logging.WARNING)
            return None
        track_id, timescale, track_duration = video
        if saved is not None and saved[1] and saved[1][0] is not None:
            sizes, tfdts = list(saved[0]), list(saved[1])
            durations = _segment_durations(tfdts, track_duration, timescale, extinf)
            if durations:
                sidx = build_sidx(track_id, timescale, tfdts[0], sizes, durations)
                log(f"stitch: reusing the measured sizes of {n} segments (saved earlier); no measuring", logging.INFO)
                times, acc = [], 0.0
                for d in extinf:
                    times.append(acc)
                    acc += d
                return cls(init_bytes + sidx, segment_urls, sizes, segment_times=times)
        tfdt0 = None
        seg0 = b""
        if peak_bps > 0:
            try:
                resp = client.fetch(segment_urls[0], timeout=10.0, range_header=f"bytes=0-{_SEG_HEAD_BYTES - 1}")
                try:
                    head = resp.read(_SEG_HEAD_BYTES) if resp.status_code < 400 else b""
                finally:
                    resp.close()
                tfdt0 = _segment_tfdt(head, track_id) if head else None
            except Exception as e:
                log(f"stitch: head of segment 0 unreadable ({e}); earliest time 0", logging.DEBUG)
            basis = f"the declared peak ({peak_bps / 1e6:.1f} Mbit/s x1.25)"
            rate = peak_bps * 1.25
        else:
            # No declared peak (the page loaded one media playlist, not the master). Read segment 0 whole
            # (the renderer needs it first anyway; it is handed to the server's cache, so the site sees it
            # once) and size every slot generously: 4x its bitrate, and at least the ceiling for the
            # video's height.
            try:
                seg0 = client.fetch_bytes(segment_urls[0], timeout=15.0, media_t=0.0)
            except Exception as e:
                log(f"stitch: segment 0 unreadable ({e}); can't reserve sizes", logging.WARNING)
                return None
            tfdt0 = _segment_tfdt(seg0[:_SEG_HEAD_BYTES], track_id)
            seg0_bps = len(seg0) * 8 / max(extinf[0], 0.1)
            height = _video_height(init_bytes)
            ceiling = next(bps for h, bps in _PEAK_BY_HEIGHT if height <= h) if height else 14_000_000
            rate = max(seg0_bps * 4, ceiling)
            basis = (f"no declared peak; {height or '?'}p ceiling {ceiling / 1e6:.0f} Mbit/s, segment 0 at "
                     f"{seg0_bps / 1e6:.1f} Mbit/s x4 -> {rate / 1e6:.1f} Mbit/s")
        slots = [int(rate * max(d, 0.1) / 8) + 4096 for d in extinf]
        durations = _segment_durations([tfdt0] + [None] * (n - 1), track_duration, timescale, extinf)
        if not durations or not all(0 < sz < 2**31 for sz in slots):
            return None
        sidx = build_sidx(track_id, timescale, tfdt0 or 0, slots, durations)
        times, acc = [], 0.0
        for d in extinf:
            times.append(acc)
            acc += d
        idx = cls(init_bytes + sidx, segment_urls, slots, segment_times=times)
        idx.slot_by_url = dict(zip(segment_urls, slots))
        if seg0:
            idx.prefetched = {segment_urls[0]: seg0}
        log(f"stitch: sizes reserved from {basis}: {n} segments, "
            f"{idx.total_size / 1e6:.0f} MB with padding; no measuring", logging.INFO)
        return idx

    def pad(self, url: str, data: bytes) -> bytes:
        """In reserved mode: a segment's real bytes followed by a free box filling its slot."""
        slot = self.slot_by_url.get(url)
        if not slot:
            return data
        room = slot - len(data)
        if room >= 8:
            return data + struct.pack(">I4s", room, b"free") + b"\0" * (room - 8)
        if room == 0:
            return data
        if url not in self.overflowed:
            self.overflowed.add(url)
            log(f"stitch: a segment ({len(data)} bytes) is bigger than its reserved slot ({slot}); the site "
                "exceeds its declared peak bitrate, so this part of the video will be damaged. Measure this "
                "site instead ([site_allow] measures).", logging.ERROR)
        if room < 0:
            return data[:slot]
        return data + b"\0" * room          # 1-7 bytes: too small for a box; rare, logged above

    def map_range(self, start: int, end: int) -> List[Tuple[int, int, int]]:
        """Maps virtual byte range [start:end] to chunk slices.

        Returns a list of tuples: (seg_idx, slice_start, slice_end)
        seg_idx = -1 indicates the init fragment.
        """
        slices: List[Tuple[int, int, int]] = []
        if start > end or start >= self.total_size:
            return slices

        # Clamp end to total size
        clamped_end = min(end, self.total_size - 1)

        # 1. Check if range overlaps init fragment [0, init_len - 1]
        if start < self.init_len:
            init_slice_end = min(clamped_end, self.init_len - 1)
            slices.append((-1, start, init_slice_end))

        # 2. Map overlapping segments
        # Segment i spans [cumulative_offsets[i], cumulative_offsets[i+1] - 1]
        for i, sz in enumerate(self.segment_sizes):
            seg_start = self.cumulative_offsets[i]
            seg_end = self.cumulative_offsets[i + 1] - 1

            if seg_end < start:
                continue
            if seg_start > clamped_end:
                break

            overlap_start = max(start, seg_start)
            overlap_end = min(clamped_end, seg_end)

            # Convert to segment-local indices
            local_start = overlap_start - seg_start
            local_end = overlap_end - seg_start

            slices.append((i, local_start, local_end))

        return slices


def make_stitched_mp4_server(
    index: StitchedSegmentIndex,
    bind_ip: str,
    port: int = 8088,
    segment_cache: Optional[SegmentCache] = None,
    auth_headers: Optional[Dict[str, str]] = None,
    media_url_path: str = "",
    pacer: Optional[PacerBase] = None,
) -> Tuple[http.server.ThreadingHTTPServer, str]:
    """Creates a local HTTP server exposing /video.mp4 backed by the virtual index."""
    cache = segment_cache or SegmentCache(max_segments=8)
    for _u, _b in (getattr(index, "prefetched", None) or {}).items():
        cache.put(_u, index.pad(_u, _b))     # read while building the index: serve it, don't fetch it again
    client = FetchClient(pacer=pacer or NullPacer(), default_headers=auth_headers or {})
    win = {"t0": time.monotonic(), "reqs": 0, "bytes": 0, "segs": set(), "lock": threading.Lock()}

    _track_indices: Dict[int, StitchedSegmentIndex] = {0: index}
    _track_indices_lock = threading.Lock()

    def _resolve_track_index(p: str) -> Tuple[Optional[StitchedSegmentIndex], int]:
        m_tr = re.search(r"/track/(\d+)", p)
        idx = int(m_tr.group(1)) if m_tr else 0
        with _track_indices_lock:
            if idx in _track_indices:
                return _track_indices[idx], idx

        from ..config import PLAYLIST_FILE
        if os.path.exists(PLAYLIST_FILE):
            try:
                with open(PLAYLIST_FILE, "r", encoding="utf-8") as f:
                    pl_data = json.load(f)
                items = pl_data.get("items", [])
                if idx < len(items):
                    it = items[idx]
                    t_url = it.get("media") or it.get("url") or ""
                    t_hdrs = dict(it.get("headers") or {})
                    t_client = FetchClient(pacer=pacer or NullPacer(), default_headers=t_hdrs)
                    from .manifest import ManifestAST
                    t_ast_txt = t_client.fetch_bytes(t_url, timeout=8.0).decode("utf-8", "replace")
                    t_ast = ManifestAST.from_string(t_ast_txt)
                    if t_ast.is_master and t_ast.variants:
                        top = max(t_ast.variants, key=lambda v: (v.bandwidth or 0, v.height or 0))
                        t_url = urllib.parse.urljoin(t_url, top.uri)
                        t_ast_txt = t_client.fetch_bytes(t_url, timeout=8.0).decode("utf-8", "replace")
                        t_ast = ManifestAST.from_string(t_ast_txt)
                    if t_ast.is_fmp4 and t_ast.init_map_uri and t_ast.segments:
                        t_init = urllib.parse.urljoin(t_url, t_ast.init_map_uri)
                        t_segs = [urllib.parse.urljoin(t_url, s.uri) for s in t_ast.segments]
                        t_extinf = [s.duration for s in t_ast.segments]
                        t_idx_obj = StitchedSegmentIndex.reserve_and_build(
                            t_init, t_segs, t_extinf, 0, auth_headers=t_hdrs, pacer=pacer or NullPacer()
                        )
                        if t_idx_obj is None:
                            t_idx_obj = StitchedSegmentIndex.probe_and_build(
                                t_init, t_segs, auth_headers=t_hdrs, extinf=t_extinf, index=True, pacer=pacer or NullPacer()
                            )
                        if t_idx_obj is not None:
                            with _track_indices_lock:
                                _track_indices[idx] = t_idx_obj
                            log(f"stitch: built discrete MP4 index for Track #{idx + 1} '{it.get('title')}' ({t_ast.total_duration():.1f}s)")
                            return t_idx_obj, idx
            except Exception as e:
                log(f"stitch: error resolving index for Track #{idx}: {e}", logging.WARNING)
        return (index if idx == 0 else None), idx

    from ..config import PLAYLIST_FILE
    if os.path.exists(PLAYLIST_FILE):
        try:
            with open(PLAYLIST_FILE, "r", encoding="utf-8") as f:
                pl_data = json.load(f)
            _init_items = pl_data.get("items", [])
            _init_mode = pl_data.get("mode", "playlist")
            if _init_mode == "append" and len(_init_items) > 1:
                chapters = []
                t_cur = 0.0
                for it in _init_items:
                    chapters.append((t_cur, it.get("title") or "Video"))
                    t_cur += float(it.get("duration") or 0.0)
                index.set_chapters(chapters)
        except Exception as e:
            log(f"stitch: initial chapter injection error: {e}", logging.DEBUG)

        def _bg_stitch_preload():
            try:
                with open(PLAYLIST_FILE, "r", encoding="utf-8") as f:
                    pl_data = json.load(f)
                items = pl_data.get("items", [])
                mode = pl_data.get("mode", "playlist")
                for i in range(1, len(items)):
                    trk_idx_obj, _ = _resolve_track_index(f"/track/{i}/video.mp4")
                    if mode == "append" and trk_idx_obj is not None:
                        index.append_segments(
                            trk_idx_obj.segment_urls,
                            trk_idx_obj.segment_sizes,
                            trk_idx_obj.segment_times,
                        )
            except Exception as e:
                log(f"stitch: bg preload/append error: {e}", logging.WARNING)
        threading.Thread(target=_bg_stitch_preload, name="StitchQueuePreload", daemon=True).start()

    def _note(seg_idxs, nbytes):
        # Every 30 s: which segments the renderer read. A playing renderer reads ~8 segments (4 s each)
        # per 30 s near its playhead; dozens in order mean it's scanning the file instead.
        with win["lock"]:
            win["reqs"] += 1
            win["bytes"] += nbytes
            _PROXY_STATS["bytes_served"] += nbytes
            win["segs"].update(i for i in seg_idxs if i >= 0)
            el = time.monotonic() - win["t0"]
            if el < 30:
                return
            segs = sorted(win["segs"])
            span = f"segments {segs[0]}-{segs[-1]} ({len(segs)} distinct)" if segs else "header only"
            log(f"stitch: last {el:.0f}s: {win['reqs']} requests, {span}, {win['bytes'] / 1048576:.1f} MB served, "
                f"cache {cache.stats()['hits']} hits / {cache.stats()['misses']} misses", logging.INFO)
            win.update(t0=time.monotonic(), reqs=0, bytes=0, segs=set())

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            # Suppress noisy standard request log lines; use structured logger
            pass

        def _cors(self, headers_list):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
            for k, v in headers_list:
                self.send_header(k, v)

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors([])
            self.end_headers()

        def do_HEAD(self):
            p = self.path.split("?", 1)[0]
            if not (p == "/video.mp4" or p.endswith(".mp4")):
                self.send_error(404)
                return

            target_index, _ = _resolve_track_index(p)
            if target_index is None:
                self.send_error(404)
                return

            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("transferMode.dlna.org", "Streaming")
            self.send_header("contentFeatures.dlna.org", DLNA_VOD_CF)
            self._cors([
                ("Content-Length", str(target_index.total_size)),
                ("Accept-Ranges", "bytes"),
            ])
            self.end_headers()

        def do_GET(self):
            p = self.path.split("?", 1)[0]
            if not (p == "/video.mp4" or p.endswith(".mp4")):
                self.send_error(404)
                return

            target_index, trk_num = _resolve_track_index(p)
            if target_index is None:
                self.send_error(404)
                return

            if trk_num > 0:
                try:
                    from ..core.session_record import write_session
                    write_session(current_track=trk_num)
                except Exception:
                    pass

            range_header = self.headers.get("Range", "").strip()
            total_size = target_index.total_size
            log(f"stitch: GET {p[:40]} range={range_header or 'none'} from {self.client_address[0]}", logging.DEBUG)

            # If no Range requested, serve from the start
            if not range_header:
                start = 0
                end = total_size - 1
                status = 200
                content_range = None
            else:
                m = re.match(r"bytes=(\d*)-(\d*)$", range_header)
                if not m:
                    self.send_error(400, "Malformed Range header")
                    return
                a, b = m.group(1), m.group(2)
                if not a and not b:
                    self.send_error(400, "Empty byte range")
                    return

                if a:
                    start = int(a)
                    end = min(int(b) if b else total_size - 1, total_size - 1)
                else:
                    # Suffix range: bytes=-500 means last 500 bytes
                    start = max(0, total_size - int(b))
                    end = total_size - 1

                if start >= total_size or start > end:
                    self.send_response(416)
                    self._cors([
                        ("Content-Range", f"bytes */{total_size}"),
                        ("Content-Length", "0"),
                    ])
                    self.end_headers()
                    return

                status = 206
                content_range = f"bytes {start}-{end}/{total_size}"

            clen = end - start + 1
            extra_headers = [
                ("Content-Length", str(clen)),
                ("Accept-Ranges", "bytes"),
            ]
            if content_range:
                extra_headers.append(("Content-Range", content_range))

            self.send_response(status)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("transferMode.dlna.org", "Streaming")
            self.send_header("contentFeatures.dlna.org", DLNA_VOD_CF)
            self._cors(extra_headers)
            self.end_headers()

            # Stream mapped chunks. Count what was written, not the asked range: renderers ask for
            # bytes=N-<end of file> and hang up after a few MB.
            slices = target_index.map_range(start, end)
            sent, touched = 0, []
            try:
                for seg_idx, s_start, s_end in slices:
                    if seg_idx == -1:
                        # Init fragment slice
                        chunk = target_index.init_bytes[s_start : s_end + 1]
                        try:
                            self.wfile.write(chunk)
                            sent += len(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            return
                    else:
                        seg_url = target_index.segment_urls[seg_idx]
                        seg_t = target_index.segment_times[seg_idx] if (getattr(target_index, "segment_times", None) and seg_idx < len(target_index.segment_times)) else None

                        def _fetch_seg(u: str) -> bytes:
                            return target_index.pad(u, client.fetch_bytes(u, media_t=seg_t))

                        try:
                            chunk, _ = cache.get_slice(seg_url, s_start, s_end, _fetch_seg)
                            touched.append(seg_idx)
                            self.wfile.write(chunk)
                            sent += len(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            return
                        except Exception as e:
                            log(f"stitch: error streaming segment {seg_idx}: {e}", logging.WARNING)
                            return

                        # Trigger prefetch of adjacent segment if near end
                        if seg_idx + 1 < len(target_index.segment_urls):
                            next_t = target_index.segment_times[seg_idx + 1] if (getattr(target_index, "segment_times", None) and seg_idx + 1 < len(target_index.segment_times)) else None
                            cache.prefetch(target_index.segment_urls[seg_idx + 1], _fetch_seg, pacer=pacer, media_t=next_t)
            finally:
                _note(touched, sent)

        def do_POST(self):
            p = self.path.split("?", 1)[0]
            if p in ("/append", "/append_item"):
                try:
                    length = int(self.headers.get("Content-Length", 0) or 0)
                    body = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else "{}"
                    data = json.loads(body)
                    media_u = data.get("media_url") or data.get("url") or ""
                    hdrs = dict(data.get("headers") or {})
                    client_fetch = FetchClient(pacer=pacer or NullPacer(), default_headers=hdrs)
                    from .manifest import ManifestAST
                    ast_txt = client_fetch.fetch_bytes(media_u, timeout=8.0).decode("utf-8", "replace")
                    ast = ManifestAST.from_string(ast_txt)
                    if ast.is_master and ast.variants:
                        top = max(ast.variants, key=lambda v: (v.bandwidth or 0, v.height or 0))
                        media_u = urllib.parse.urljoin(media_u, top.uri)
                        ast_txt = client_fetch.fetch_bytes(media_u, timeout=8.0).decode("utf-8", "replace")
                        ast = ManifestAST.from_string(ast_txt)
                    if ast.is_fmp4 and ast.init_map_uri and ast.segments:
                        t_init = urllib.parse.urljoin(media_u, ast.init_map_uri)
                        t_segs = [urllib.parse.urljoin(media_u, s.uri) for s in ast.segments]
                        t_ext = [s.duration for s in ast.segments]
                        new_idx_obj = StitchedSegmentIndex.reserve_and_build(
                            t_init, t_segs, t_ext, 0, auth_headers=hdrs, pacer=pacer or NullPacer()
                        )
                        if new_idx_obj is None:
                            new_idx_obj = StitchedSegmentIndex.probe_and_build(
                                t_init, t_segs, auth_headers=hdrs, extinf=t_ext, index=True, pacer=pacer or NullPacer()
                            )
                        if new_idx_obj is not None:
                            index.append_segments(
                                new_idx_obj.segment_urls,
                                new_idx_obj.segment_sizes,
                                new_idx_obj.segment_times,
                            )
                            new_trk_idx = len(_track_indices)
                            with _track_indices_lock:
                                _track_indices[new_trk_idx] = new_idx_obj
                            resp = json.dumps({"ok": True, "total_duration": sum(index.segment_times) if index.segment_times else 0.0}).encode("utf-8")
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(resp)))
                            self.end_headers()
                            self.wfile.write(resp)
                            return
                    self.send_error(400, "Unable to stitch appended video")
                except Exception as e:
                    log(f"stitch: append error: {e}", logging.WARNING)
                    self.send_error(500, str(e))
            else:
                self.send_error(404)

    httpd, actual_port = bind_server_with_fallback(bind_ip, port, Handler, max_attempts=20)

    default_handle_error = httpd.handle_error

    def _handle_error(request, client_address):
        # Renderers drop idle keep-alive connections all the time; don't print a traceback for each
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            log(f"stitch: {client_address[0]} closed the connection ({type(exc).__name__})", logging.DEBUG)
            return
        default_handle_error(request, client_address)

    httpd.handle_error = _handle_error

    t = threading.Thread(target=httpd.serve_forever, daemon=True, name="stitched-mp4-server")
    t.start()

    local_url = f"http://{bind_ip}:{actual_port}{media_url_path}" if media_url_path else f"http://{bind_ip}:{actual_port}/video.mp4"
    log(f"stitch: StitchedMp4Server active at {local_url} (size {index.total_size / (1024 * 1024):.1f} MB)", logging.INFO)
    return httpd, local_url
