"""Continuous byte-seekable MPEG-TS stream for Append Mode queues (4XVR DLNA).

4XVR on Oculus Quest plays and seeks raw byte-ranged video streams cleanly
(`DLNA.ORG_OP=01`, `Accept-Ranges: bytes`, `Content-Length`), whereas its HLS
`.m3u8` player chokes on multi-discontinuity playlists or jumps tracks when
scrubbing. This module serves an entire multi-video Append Mode queue as ONE
continuous virtual `video/mp2t` file (`combined.ts`) backed by `Mp4HlsSlicer`:

- Byte offsets map linearly (`VIRTUAL_BYTES_PER_SEC`) to cumulative timeline
  timestamps across all queued items, with matching monotonic `-output_ts_offset`.
- Head (`0-`) and tail (`EOF-N..`) probes let renderers read exact start/end PTS
  and render the full multi-hour scrub bar immediately.
- Seeking to any minute or hour jumps straight to that item's cached `moov`
  keyframe offset via HTTP Range.
- Unreachable/broken queue items are seamlessly filled with dummy H.264+AAC
  white-frame slates so playback and scrubbing never stall or abort.
"""

import bisect
from dataclasses import dataclass, field
import hashlib
import logging
import os
import re
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..config import DLNA_VOD_CF, NO_WINDOW
from ..utils import _PDEATHSIG, _ffmpeg_bin, log
from .mp4_hls_slicer import Mp4HlsSlicer, generate_white_ts_chunk

VIRTUAL_BYTES_PER_SEC = 2_000_000  # 16 Mbit/s linear virtual timeline mapping
DUMMY_ITEM_DUR = 5.0
TS_PACKET_SIZE = 188
TS_NULL_PKT = b"\x47\x1f\xff\x10" + b"\xff" * 184
RUN_KEEP_BYTES = 48 * 1024 * 1024
RUN_AHEAD_BYTES = 24 * 1024 * 1024
MAX_RUNS = 4
IDLE_RUN_TTL_S = 25.0


@dataclass
class TimelineSlot:
    index: int
    start_t: float
    end_t: float
    dur: float
    url: str
    headers: Dict[str, str]
    title: str
    raw_item: Dict[str, Any] = field(default_factory=dict)


@dataclass
class TimelineLayout:
    sig: str
    slots: List[TimelineSlot]
    starts: List[float]
    total_dur: float
    total_size: int

    def at_time(self, t: float) -> Tuple[int, float]:
        if not self.slots:
            return 0, 0.0
        clamped = max(0.0, min(float(t), self.total_dur))
        idx = bisect.bisect_right(self.starts, clamped) - 1
        idx = max(0, min(idx, len(self.slots) - 1))
        slot = self.slots[idx]
        local_t = max(0.0, min(clamped - slot.start_t, max(0.0, slot.dur - 0.1)))
        return idx, local_t

    def offset_to_time(self, off: int) -> float:
        if self.total_size <= 0:
            return 0.0
        return max(0.0, min(self.total_dur, (off / float(self.total_size)) * self.total_dur))


class _ByteStreamRun:
    """Producer thread streaming continuous MPEG-TS from `(start_idx, local_t)` onward."""

    def __init__(
        self,
        stream: "CombinedByteStream",
        layout: TimelineLayout,
        base: int,
        start_t: float,
        tail_probe: bool = False,
    ):
        self.stream = stream
        self.layout = layout
        self.base = base
        self.start_t = start_t
        self.tail_probe = tail_probe
        self.buf = bytearray()
        self.done = False
        self.eof_reached = False
        self.readers: Dict[int, int] = {}
        self.idle_since = time.monotonic()
        self.proc: Optional[subprocess.Popen] = None
        self.cv = threading.Condition()
        threading.Thread(target=self._produce, daemon=True, name="CombinedTsRun").start()

    @property
    def end(self) -> int:
        return self.base + len(self.buf)

    def covers(self, off: int) -> bool:
        with self.cv:
            return not (self.done and off >= self.end) and self.base <= off <= self.end + 4 * 1024 * 1024

    def read(self, rid: int, off: int, n: int, timeout: float = 30.0) -> Optional[bytes]:
        deadline = time.monotonic() + timeout
        with self.cv:
            self.readers[rid] = off
            self.cv.notify_all()
            while off >= self.end and not self.done:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self.cv.wait(min(left, 0.5))
            if off < self.base:
                return None
            if off >= self.end:
                return b""
            return bytes(self.buf[off - self.base: off - self.base + n])

    def leave(self, rid: int) -> None:
        with self.cv:
            self.readers.pop(rid, None)
            if not self.readers:
                self.idle_since = time.monotonic()
            self.cv.notify_all()

    def kill(self) -> None:
        with self.cv:
            if self.done:
                return
            self.done = True
            self.cv.notify_all()
        p = self.proc
        if p is not None and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass
            try:
                p.wait(timeout=1.0)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    def _wait_ahead_room(self) -> bool:
        with self.cv:
            while not self.done:
                if self.readers:
                    if self.end - min(self.readers.values()) <= RUN_AHEAD_BYTES:
                        break
                elif len(self.buf) < RUN_AHEAD_BYTES:
                    break
                elif time.monotonic() - self.idle_since > IDLE_RUN_TTL_S:
                    # the renderer left: stop here instead of fetching the rest of the video
                    self.done = True
                    break
                self.cv.wait(0.25)
            return not self.done

    def _append_bytes(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self.cv:
            self.buf.extend(chunk)
            drop = len(self.buf) - RUN_KEEP_BYTES
            if drop > 0:
                del self.buf[:drop]
                self.base += drop
            self.cv.notify_all()

    def _emit_dummy_slate(self, slot: TimelineSlot, from_local_t: float) -> None:
        rem = max(1.0, slot.dur - from_local_t)
        pos_t = from_local_t
        while rem > 0.1 and not self.done:
            if not self._wait_ahead_room():
                return
            piece = min(5.0, rem) if not self.tail_probe else min(5.0, rem)
            slate = generate_white_ts_chunk(duration=piece, ts_offset=slot.start_t + pos_t)
            if not slate:
                return
            self._append_bytes(slate)
            pos_t += piece
            rem -= piece
            if self.tail_probe and pos_t >= slot.dur - 0.1:
                break

    def _stream_slot(self, slot: TimelineSlot, local_t: float) -> bool:
        ff = _ffmpeg_bin()
        if not ff or not slot.url:
            return False

        refresh_fn = self.stream.make_refresh_fn(slot.raw_item)
        item_key = f"cts:{slot.index}:{slot.url.split('?', 1)[0]}"
        feed_url, item_state = self.stream.slicer.get_item_feed(
            item_key=item_key,
            url=slot.url,
            duration=slot.dur,
            headers=slot.headers,
            refresh_fn=refresh_fn,
        )

        # Tail probes near the end of an item pull back slightly to catch the last IDR keyframe
        seek_t = local_t
        if self.tail_probe and slot.dur > 6.0 and seek_t > slot.dur - 6.0:
            seek_t = max(0.0, slot.dur - 6.0)

        kfs = item_state.meta.keyframes
        use_direct = ".m3u8" in (slot.url or "").split("?", 1)[0].lower()
        if not use_direct and item_state.total_size == 0 and not item_state.head_bytes:
            return False
        if kfs and not use_direct:
            pos = bisect.bisect_right(kfs, seek_t)
            if pos > 0:
                seek_t = max(0.0, kfs[pos - 1])

        cmd = [ff, "-nostdin", "-loglevel", "error"]
        if use_direct:
            ua = slot.headers.get("User-Agent")
            if ua:
                cmd += ["-user_agent", ua]
            extra_h = "".join(f"{k}: {v}\r\n" for k, v in slot.headers.items() if k.lower() != "user-agent")
            if extra_h:
                cmd += ["-headers", extra_h]
        if seek_t > 0:
            ss_arg = seek_t + 0.08 if (kfs and not use_direct) else seek_t
            cmd += ["-ss", f"{ss_arg:.3f}"]
        cmd += ["-i", feed_url, "-map", "0:v:0?", "-map", "0:a:0?"]

        if item_state.meta.can_copy_video and not use_direct:
            cmd += ["-c:v", "copy"]
        elif use_direct:
            cmd += ["-c:v", "copy"]
        else:
            cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-g", "50"]

        if item_state.meta.can_copy_audio or use_direct:
            cmd += ["-c:a", "copy"]
        else:
            cmd += ["-c:a", "aac", "-b:a", "128k"]

        ts_off = slot.start_t + seek_t
        if ts_off > 0:
            cmd += ["-output_ts_offset", f"{ts_off:.3f}"]
        cmd += ["-mpegts_flags", "+resend_headers", "-f", "mpegts", "-muxdelay", "0", "-muxpreload", "0", "pipe:1"]

        total_out = 0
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
            while not self.done and fd >= 0:
                if not self._wait_ahead_room():
                    break
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                self._append_bytes(chunk)
                total_out += len(chunk)
            rc = self.proc.wait(timeout=2) if self.proc.poll() is None else self.proc.returncode
            return total_out > 0 and (rc == 0 or self.done)
        except Exception as e:
            log(f"combined_ts: item #{slot.index} error: {e}", logging.DEBUG)
            return False
        finally:
            if self.proc is not None:
                try:
                    if self.proc.poll() is None:
                        self.proc.kill()
                        self.proc.wait(timeout=1)
                except Exception:
                    pass
                for st in (self.proc.stdout, self.proc.stderr):
                    if st is not None:
                        try:
                            st.close()
                        except Exception:
                            pass
                self.proc = None

    def _produce(self) -> None:
        try:
            cur_idx, local_t = self.layout.at_time(self.start_t)
            while cur_idx < len(self.layout.slots) and not self.done:
                slot = self.layout.slots[cur_idx]
                ok = self._stream_slot(slot, local_t)
                if self.done:
                    return
                if not ok:
                    log(
                        f"combined_ts: item #{slot.index} '{slot.title[:40]}' unavailable; "
                        f"filling with dummy white frame slate",
                        logging.WARNING,
                    )
                    self._emit_dummy_slate(slot, local_t)
                cur_idx += 1
                local_t = 0.0
                if self.tail_probe:
                    break
            self.eof_reached = True
        finally:
            with self.cv:
                self.done = True
                self.cv.notify_all()


class CombinedByteStream:
    """Manages byte-ranged runs for virtual `combined.ts` DLNA playback."""

    def __init__(self, slicer: Mp4HlsSlicer):
        self.slicer = slicer
        self._lock = threading.Lock()
        self._runs: List[_ByteStreamRun] = []
        self._seq = 0
        self._last_sig = ""
        self._probe_cache: Dict[str, float] = {}
        self._refresh_factory: Optional[Callable[[Dict[str, Any]], Any]] = None

    def make_refresh_fn(self, it: Dict[str, Any]):
        if self._refresh_factory is not None:
            return self._refresh_factory(it)
        return None

    def build_layout(
        self,
        items: List[Dict[str, Any]],
        item_info_fn: Callable[[Dict[str, Any]], Tuple[str, str, Dict[str, str]]],
    ) -> TimelineLayout:
        slots: List[TimelineSlot] = []
        starts: List[float] = []
        cur_t = 0.0
        sig_parts = []
        for idx, it in enumerate(items):
            media_url, _, hdrs = item_info_fn(it)
            dur = float(it.get("duration") or 0.0)
            if dur <= 0 and media_url:
                cached_d = self._probe_cache.get(media_url)
                if cached_d is None:
                    cached_d = self.slicer.probe_duration(media_url, headers=hdrs)
                    self._probe_cache[media_url] = cached_d
                dur = cached_d
            if dur <= 0:
                dur = DUMMY_ITEM_DUR
            clean_title = (it.get("title") or f"Video {idx + 1}").strip()
            starts.append(cur_t)
            slots.append(TimelineSlot(
                index=idx,
                start_t=cur_t,
                end_t=cur_t + dur,
                dur=dur,
                url=media_url,
                headers=hdrs,
                title=clean_title,
                raw_item=it,
            ))
            cur_t += dur
            sig_parts.append(f"{idx}:{media_url.split('?', 1)[0]}:{dur:.2f}")

        sig = hashlib.sha1("|".join(sig_parts).encode("utf-8")).hexdigest()[:16]
        total_dur = max(1.0, cur_t)
        total_size = max(TS_PACKET_SIZE, (int(round(total_dur * VIRTUAL_BYTES_PER_SEC)) // TS_PACKET_SIZE) * TS_PACKET_SIZE)
        return TimelineLayout(sig=sig, slots=slots, starts=starts, total_dur=total_dur, total_size=total_size)

    def _run_for(self, layout: TimelineLayout, off: int, tail_probe: bool, fresh_only: bool = False) -> Tuple[_ByteStreamRun, bool]:
        with self._lock:
            now = time.monotonic()
            if self._last_sig and self._last_sig != layout.sig:
                for old_r in self._runs:
                    old_r.kill()
                self._runs.clear()
            self._last_sig = layout.sig

            for r in list(self._runs):
                if not r.readers and (now - r.idle_since) > IDLE_RUN_TTL_S:
                    r.kill()
                    self._runs.remove(r)

            if not fresh_only:
                for r in reversed(self._runs):
                    if r.covers(off) and (not tail_probe or r.tail_probe):
                        return r, False

            while len(self._runs) >= MAX_RUNS:
                idle = [r for r in self._runs if not r.readers]
                victim = idle[0] if idle else self._runs[0]
                victim.kill()
                self._runs.remove(victim)

            aligned_off = (off // TS_PACKET_SIZE) * TS_PACKET_SIZE
            t = layout.offset_to_time(aligned_off)
            r = _ByteStreamRun(self, layout, base=aligned_off, start_t=t, tail_probe=tail_probe)
            self._runs.append(r)
            return r, True

    def handle_http(
        self,
        handler: Any,
        items: List[Dict[str, Any]],
        item_info_fn: Callable[[Dict[str, Any]], Tuple[str, str, Dict[str, str]]],
        refresh_factory: Optional[Callable[[Dict[str, Any]], Any]] = None,
        head_only: bool = False,
    ) -> None:
        if refresh_factory is not None:
            self._refresh_factory = refresh_factory
        layout = self.build_layout(items, item_info_fn)
        total_size = layout.total_size

        rng_hdr = handler.headers.get("Range")
        m = re.match(r"bytes=(\d*)-(\d*)$", rng_hdr.strip()) if rng_hdr else None
        if not m or (not m.group(1) and not m.group(2)):
            a, b, is_range, bounded = 0, total_size - 1, False, False
        else:
            g1, g2 = m.group(1), m.group(2)
            is_range = True
            if not g1:
                suffix = int(g2)
                a = max(0, total_size - suffix)
                b = total_size - 1
                bounded = True
            else:
                a = int(g1)
                b = min(int(g2), total_size - 1) if g2 else (total_size - 1)
                bounded = bool(g2)

        if a >= total_size or a > b:
            handler.send_response(416)
            handler.send_header("Content-Range", f"bytes */{total_size}")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return

        if is_range:
            handler.send_response(206)
            handler.send_header("Content-Range", f"bytes {a}-{b}/{total_size}")
            handler.send_header("Content-Length", str(b - a + 1))
        else:
            handler.send_response(200)
            handler.send_header("Content-Length", str(total_size))

        handler.send_header("Content-Type", "video/mp2t")
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("transferMode.dlna.org", "Streaming")
        handler.send_header("contentFeatures.dlna.org", DLNA_VOD_CF)
        handler.send_header("Connection", "close")
        if hasattr(handler, "_cors_headers"):
            handler._cors_headers()
        handler.end_headers()
        if head_only:
            return

        span = b - a + 1
        tail_probe = a >= max(0, total_size - 4 * 1024 * 1024) and span <= 8 * 1024 * 1024
        run, fresh = self._run_for(layout, a, tail_probe=tail_probe)
        with self._lock:
            self._seq += 1
            rid = self._seq
        log(
            f"combined_ts: {handler.client_address[0]} range={rng_hdr or '-'} -> "
            f"{'new' if fresh else 'cont'} t={run.start_t:.1f}s/{layout.total_dur:.1f}s"
            + (" (tail-probe)" if tail_probe else ""),
            logging.INFO,
        )

        off = a
        sent = 0
        try:
            while off <= b:
                data = run.read(rid, off, min(65536, b - off + 1))
                if data is None:
                    if sent == 0 and not fresh:
                        run.leave(rid)
                        run, fresh = self._run_for(layout, off, tail_probe=tail_probe, fresh_only=True)
                        continue
                    break
                if not data:
                    if sent == 0 and not fresh and not run.eof_reached:
                        run.leave(rid)
                        run, fresh = self._run_for(layout, off, tail_probe=tail_probe, fresh_only=True)
                        continue
                    # For short range/tail reads near queue EOF (like 4XVR/FFmpeg duration checks), pad cleanly
                    # with MPEG-TS null packets so Content-Length completes without changing timestamps.
                    if span <= 16 * 1024 * 1024 and off <= b:
                        rem = b - off + 1
                        while rem > 0:
                            pad_skip = off % TS_PACKET_SIZE
                            chunk_len = min(rem, TS_PACKET_SIZE * 256)
                            repeats = (chunk_len + pad_skip + TS_PACKET_SIZE - 1) // TS_PACKET_SIZE
                            pad = (TS_NULL_PKT * repeats)[pad_skip : pad_skip + chunk_len]
                            handler.wfile.write(pad)
                            rem -= len(pad)
                            off += len(pad)
                    break
                handler.wfile.write(data)
                off += len(data)
                sent += len(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            run.leave(rid)

    def close(self) -> None:
        with self._lock:
            runs = list(self._runs)
            self._runs.clear()
        for r in runs:
            r.kill()
