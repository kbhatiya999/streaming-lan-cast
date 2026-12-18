"""An HLS video with MPEG-TS segments as one seekable stream, without ffmpeg.

The stream is a fixed layout, so a byte position always holds the same bytes and a player can
reconnect anywhere: each segment has a slot sized by its duration, and its TS packets are spread
evenly over that slot with empty packets between them. Byte position therefore follows playback time,
which is what a player's seek assumes, and timestamps are found wherever it looks. A segment is
passed through as it arrives from the site.
"""

import bisect
import logging
import re
import threading
from typing import Any, Dict, List

from ..config import DLNA_VOD_CF
from ..media.probe import strip_picture
from ..utils import log
from .combined_ts import TS_NULL_PKT, TS_PACKET_SIZE

_SNIFF = 8192        # enough to find where the media starts behind a picture
_NULLS = TS_NULL_PKT * 349
_videos: Dict[str, Dict[str, Any]] = {}      # per video: bytes per second of slot, known segment sizes
_lock = threading.Lock()


def plain_ts(segs: List[Any]) -> bool:
    """Segments that can be passed through as they are (not encrypted, not byte ranges of a file)."""
    return bool(segs) and all(s.method in ("", "NONE", None) for s in segs) \
        and len({s.url for s in segs}) == len(segs)


def _media_length(client: Any, url: str) -> int:
    """A segment's size without its picture, from one small request."""
    r = client.fetch(url, timeout=15.0, range_header=f"bytes=0-{_SNIFF - 1}")
    try:
        if r.status_code not in (200, 206):
            raise OSError(f"HTTP {r.status_code}")
        head = b""
        for chunk in r.iter_content(4096):
            head += chunk
            if len(head) >= _SNIFF:
                break
        m = re.search(r"/(\d+)$", r.headers.get("Content-Range", ""))
        whole = int(m.group(1)) if m else int(r.headers.get("Content-Length") or 0)
        if not whole:
            raise OSError("no size")
        head = head[:_SNIFF]
        return whole - (len(head) - len(strip_picture(head)))
    finally:
        r.close()


def _video(segs: List[Any], client: Any) -> Dict[str, Any]:
    """Slot rate for a video: twice the heaviest of a few of its segments, decided once."""
    key = segs[0].url.split("?", 1)[0]
    with _lock:
        v = _videos.get(key)
    if v:
        return v
    lengths = {}
    for i in sorted({len(segs) // 4, len(segs) // 2, len(segs) * 3 // 4}):
        lengths[i] = _media_length(client, segs[i].url)
    heaviest = max(n / max(0.1, float(segs[i].duration or 0.0)) for i, n in lengths.items())
    v = {"rate": min(4_000_000, max(750_000, int(heaviest * 2))), "len": lengths}
    with _lock:
        return _videos.setdefault(key, v)


def serve(handler: Any, segs: List[Any], client: Any, cache: Any, head_only: bool = False) -> bool:
    """Answer a GET or HEAD. False when the video could not be read and nothing was sent."""
    try:
        video = _video(segs, client)
    except Exception as e:
        log(f"hls_direct: can't size the video: {type(e).__name__}: {e}", logging.WARNING)
        return False
    starts, total = [], 0.0
    for s in segs:
        starts.append(total)
        total += max(0.1, float(s.duration or 0.0))
    slots = [(int(t * video["rate"]) // TS_PACKET_SIZE) * TS_PACKET_SIZE for t in starts + [total]]
    size = slots[-1]

    rng = handler.headers.get("Range")
    m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip()) if rng else None
    a, b = 0, size - 1
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            a = int(m.group(1))
            b = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
        else:
            a = max(0, size - int(m.group(2)))
    else:
        m = None
    if a >= size or a > b:
        handler.send_response(416)
        handler.send_header("Content-Range", f"bytes */{size}")
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return True

    handler.send_response(206 if m else 200)
    if m:
        handler.send_header("Content-Range", f"bytes {a}-{b}/{size}")
    handler.send_header("Content-Length", str(b - a + 1))
    handler.send_header("Content-Type", "video/mp2t")
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("transferMode.dlna.org", "Streaming")
    handler.send_header("contentFeatures.dlna.org", DLNA_VOD_CF)
    handler.send_header("Connection", "close")
    if hasattr(handler, "_cors_headers"):
        handler._cors_headers()
    handler.end_headers()
    if head_only:
        return True

    def _fetch(url: str):
        """(media bytes expected, chunks as they arrive without the picture); cached once complete."""
        held = cache.get(url)
        if held is not None:
            return len(held), iter((held,))
        r = client.fetch(url, timeout=15.0)
        try:
            if r.status_code not in (200, 206):
                raise OSError(f"HTTP {r.status_code}")
            body = iter(r.iter_content(65536))
            head = b""
            for chunk in body:
                head += chunk
                if len(head) >= _SNIFF:
                    break
            media = strip_picture(head)
            cr = re.search(r"/(\d+)$", r.headers.get("Content-Range", ""))
            whole = int(cr.group(1)) if cr else int(r.headers.get("Content-Length") or 0)
            if not whole:                       # size unknown until it has all arrived
                media += b"".join(body)
        except BaseException:
            r.close()
            raise
        expected = whole - (len(head) - len(strip_picture(head))) if whole else len(media)

        def _rest():
            got = [media]
            try:
                yield media
                for chunk in body:
                    got.append(chunk)
                    yield chunk
                cache.put(url, b"".join(got))
            finally:
                r.close()

        return expected, _rest()

    def _whole(url: str) -> bytes:
        return b"".join(_fetch(url)[1])

    pos = a

    def _filler(upto: int):
        nonlocal pos
        upto = min(upto, b + 1)
        while pos < upto:
            at = pos % TS_PACKET_SIZE            # slots are aligned to whole packets
            piece = _NULLS[at:at + min(upto - pos, len(_NULLS) - at)]
            handler.wfile.write(piece)
            pos += len(piece)

    def _spread(i: int):
        """Write slot i from pos on: packet k of the segment goes to packet k * room / count."""
        nonlocal pos
        lo, hi = slots[i], slots[i + 1]
        length, chunks = _fetch(segs[i].url)
        room, count = (hi - lo) // TS_PACKET_SIZE, max(1, length // TS_PACKET_SIZE)
        step = max(1.0, room / count)
        k, buf = 0, b""
        for chunk in chunks:
            buf += chunk
            usable = len(buf) - len(buf) % TS_PACKET_SIZE
            out = bytearray()
            for off in range(0, usable, TS_PACKET_SIZE):
                at = lo + int(k * step) * TS_PACKET_SIZE
                k += 1
                if at + TS_PACKET_SIZE <= pos + len(out) or at >= hi:
                    continue
                gap = at - (pos + len(out))
                if gap > 0:
                    lead = (pos + len(out)) % TS_PACKET_SIZE
                    out += (TS_NULL_PKT * (gap // TS_PACKET_SIZE + 2))[lead:lead + gap]
                out += buf[off + max(0, -gap):off + TS_PACKET_SIZE]
                if pos + len(out) > b:
                    break
            buf = buf[usable:]
            if out:
                out = out[:b + 1 - pos]
                handler.wfile.write(out)
                pos += len(out)
                # a seek probe reads little and leaves; a player that stays gets the next one ready
                if i + 1 < len(segs) and pos - a > 1_000_000:
                    cache.prefetch(segs[i + 1].url, _whole)
            if pos > b:
                return

    i = max(0, bisect.bisect_right(slots, a) - 1)
    log(f"hls_direct: {handler.client_address[0]} range={rng or '-'} -> segment {i}/{len(segs)} ({starts[i]:.0f}s)",
        logging.INFO)
    try:
        while pos <= b and i < len(segs):
            try:
                _spread(i)
            except (BrokenPipeError, ConnectionResetError):
                raise
            except Exception as e:               # one lost segment is skipped, not retried forever
                log(f"hls_direct: segment {i}: {type(e).__name__}: {e}", logging.WARNING)
            _filler(slots[i + 1])
            i += 1
    except (BrokenPipeError, ConnectionResetError):
        pass                        # the player moved on: that is a seek
    return True
