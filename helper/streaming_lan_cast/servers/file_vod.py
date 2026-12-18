"""HTTP server handler for direct file VOD with byte-range sliced streaming and pacing."""

import http.server
import logging
import re
import time
import urllib.error
import urllib.request
from typing import Optional

from ..config import DLNA_VOD_CF, _PROXY_STATS
from ..core.pacer import NullPacer, PacerBase
from ..utils import log
from ..utils.network import normalize_media_url
from .fetch import FetchClient
from .same_video import same_video


def make_file_vod_handler(
    source_url,
    headers=None,
    tv="",
    mime="video/mp4",
    duration=0.0,
    pacer: Optional[PacerBase] = None,
    items=None,
    candidates=None,
):
    """Serve direct remote media files (mp4/webm) via HTTP range requests with pacing,
    with multi-track queue support (/track/{idx}/...) for DLNA renderers like 4XVR."""
    seen = {"n": 0}
    hdrs = dict(headers or {})
    hdrs.setdefault("User-Agent", "Mozilla/5.0")
    said = {"off": False}
    dynamic_items = list(items) if isinstance(items, list) else []

    track_store = {}

    def _get_track_entry(path: str):
        m_tr = re.search(r"/track/(\d+)", path)
        idx = int(m_tr.group(1)) if m_tr else 0
        if idx in track_store:
            return track_store[idx]

        t_url = source_url
        t_hdrs = dict(hdrs)
        t_dur = float(duration or 0.0)
        t_mime = mime or "video/mp4"
        t_cands = [normalize_media_url(c) for c in (candidates or []) if isinstance(c, str) and c.startswith(("http://", "https://"))]

        if idx > 0:
            it = None
            if idx < len(dynamic_items):
                it = dynamic_items[idx]
            else:
                try:
                    import json
                    from ..config import PLAYLIST_FILE
                    with open(PLAYLIST_FILE, "r", encoding="utf-8") as pf:
                        p_data = json.load(pf)
                        p_items = p_data.get("items", [])
                        if idx < len(p_items):
                            it = p_items[idx]
                except Exception:
                    pass
                if not it:
                    try:
                        from ..control.state import state_mgr
                        if state_mgr and state_mgr.playlist and idx < len(state_mgr.playlist.items):
                            it = state_mgr.playlist.items[idx]
                    except Exception:
                        pass
            if it:
                if hasattr(it, "media_url"):
                    t_url = it.media_url or it.url or t_url
                    t_hdrs = dict(getattr(it, "headers", None) or hdrs)
                    t_dur = float(getattr(it, "duration", 0.0) or 0.0)
                    if getattr(it, "medias", None):
                        t_cands = [normalize_media_url(c) for c in it.medias if isinstance(c, str)]
                elif isinstance(it, dict):
                    t_url = it.get("media") or it.get("url") or t_url
                    t_hdrs = dict(it.get("headers") or hdrs)
                    t_dur = float(it.get("duration", 0.0) or 0.0)
                    if it.get("medias"):
                        t_cands = [normalize_media_url(c) for c in it.get("medias") if isinstance(c, str)]

        t_hdrs.setdefault("User-Agent", "Mozilla/5.0")
        t_meta = {"size": 0, "mime": t_mime}
        t_client = FetchClient(pacer=pacer or NullPacer(), default_headers=t_hdrs)
        t_bps = [0.0]

        entry = {
            "idx": idx,
            "url": t_url,
            "headers": t_hdrs,
            "meta": t_meta,
            "client": t_client,
            "duration": t_dur,
            "bps": t_bps,
            "candidates": t_cands,
        }
        track_store[idx] = entry
        return entry

    # Initialize track 0
    _get_track_entry("/track/0/video.mp4")

    def _rate(entry) -> float:
        bps = entry["bps"]
        if bps[0] > 0:
            return bps[0]
        dur = float(entry["duration"] or 0.0) or float(getattr(getattr(pacer, "clock", None), "duration", 0.0) or 0.0)
        sz = entry["meta"]["size"]
        if dur > 0 and sz > 0:
            bps[0] = sz / dur
            log(f"file_vod [track {entry['idx']}]: pacing on: {sz / 1e6:.0f} MB over {dur:.0f}s "
                f"= {bps[0] * 8 / 1e6:.1f} Mbit/s; window {getattr(pacer, 'max_ahead_s', 0):.0f}s ahead")
        elif pacer is not None and not getattr(pacer, "is_null", False) and not said["off"]:
            said["off"] = True
            log(f"file_vod [track {entry['idx']}]: duration unknown yet; not paced until renderer reports it", logging.DEBUG)
        return bps[0]

    def _probe_meta(entry):
        meta = entry["meta"]
        if meta["size"] > 0:
            return meta["size"], meta["mime"]
        from ..media.deobfuscate import is_astala_url, deobfuscate_astala_url
        raw_cands = [entry["url"]] + [u for u in entry.get("candidates", []) if u and u != entry["url"]]
        urls_to_try = []
        for u in raw_cands:
            urls_to_try.append(u)
            if is_astala_url(u):
                deob = deobfuscate_astala_url(u)
                if deob != u and deob not in urls_to_try:
                    urls_to_try.append(deob)
        for u in urls_to_try:
            if not same_video(u, entry["url"], entry["duration"], entry["headers"]):
                continue
            try:
                r = entry["client"].fetch(u, range_header="bytes=0-0")
                if r is None:
                    continue
                status = r.status_code
                ct = (r.headers.get("Content-Type") or r.headers.get("content-type") or "").lower()
                if status in (200, 206) and "text/html" not in ct:
                    cr = r.headers.get("Content-Range") or r.headers.get("content-range") or ""
                    m = re.match(r"bytes\s+\d+-\d+/(\d+)", cr)
                    if m:
                        meta["size"] = int(m.group(1))
                    elif (r.headers.get("Content-Length") or r.headers.get("content-length") or "").isdigit():
                        meta["size"] = int(r.headers.get("Content-Length") or r.headers.get("content-length"))
                    ct = r.headers.get("Content-Type") or r.headers.get("content-type")
                    if ct and ct.startswith("video/"):
                        meta["mime"] = ct
                    if u != entry["url"]:
                        log(f"file_vod: track {entry['idx']} primary URL rejected, switched to working candidate {u}")
                        entry["url"] = u
                    r.close()
                    break
                else:
                    log(f"file_vod: track {entry['idx']} candidate {u[:50]} returned HTTP {status}")
                r.close()
            except Exception as e:
                log(f"file_vod: probe failed for track {entry['idx']} on {u[:50]}: {e}")
        return meta["size"], meta["mime"]

    class FileVodHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def handle(self):
            try:
                super().handle()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def log_message(self, *a):
            pass

        def _foreign(self):
            bound_ip = getattr(getattr(self, "server", None), "server_address", ("",))[0]
            return self.client_address[0] not in (tv, "127.0.0.1", bound_ip)

        def do_HEAD(self):
            self._serve(head=True)

        def do_GET(self):
            self._serve(head=False)

        def do_POST(self):
            if self._foreign():
                self.send_error(403)
                return
            p = re.sub(r"\?.*$", "", self.path)
            if p not in ("/append", "/append_item"):
                self.send_error(404)
                return
            import json
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(min(max(0, length), 1048576)).decode("utf-8", "replace")
                data = json.loads(raw) if raw else {}
            except Exception as e:
                self.send_error(400, str(e))
                return
            if not isinstance(data, dict):
                self.send_error(400, "invalid payload")
                return
            if not dynamic_items:
                dynamic_items.append({
                    "url": source_url,
                    "media": source_url,
                    "duration": float(duration or 0.0),
                    "headers": dict(hdrs),
                    "medias": list(candidates or []),
                })
            new_it = {
                "url": data.get("url") or data.get("media_url") or data.get("media") or "",
                "media": data.get("media_url") or data.get("media") or data.get("url") or "",
                "title": data.get("title") or "",
                "duration": float(data.get("duration") or 0.0),
                "headers": data.get("headers") or dict(hdrs),
                "medias": data.get("medias") or data.get("candidates") or [],
            }
            idx = len(dynamic_items)
            dynamic_items.append(new_it)
            track_store.pop(idx, None)
            resp = json.dumps({
                "ok": True,
                "index": idx,
                "duration": new_it["duration"],
                "count": len(dynamic_items),
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            try:
                self.wfile.write(resp)
            except OSError:
                pass

        def _serve(self, head):
            if self._foreign():
                self.send_error(403)
                return
            entry = _get_track_entry(self.path)
            req_range = self.headers.get("Range")
            total_size, ct = _probe_meta(entry)
            m = re.match(r"bytes=(\d*)-(\d*)$", req_range.strip()) if req_range else None

            if seen["n"] < 40:
                seen["n"] += 1
                log(f"vod file [track {entry['idx']}]: {self.command} {req_range or 'whole file'} ({total_size // 1024}KB, {ct})")

            try:
                if not m or (not m.group(1) and not m.group(2)):
                    self.send_response(200)
                    self.send_header("Content-Type", ct)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("transferMode.dlna.org", "Streaming")
                    self.send_header("contentFeatures.dlna.org", DLNA_VOD_CF)
                    if total_size > 0:
                        self.send_header("Content-Length", str(total_size))
                    self.send_header("Connection", "keep-alive" if total_size > 0 else "close")
                    self.end_headers()
                    if not head:
                        self._stream_slices(entry, 0, total_size - 1 if total_size > 0 else None)
                    return

                a, b = m.group(1), m.group(2)
                if not a:
                    start = max(0, total_size - int(b)) if total_size > 0 else 0
                    end = total_size - 1 if total_size > 0 else None
                else:
                    start = int(a)
                    end = int(b) if b else (total_size - 1 if total_size > 0 else None)

                if total_size > 0 and start >= total_size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total_size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                clen = (end - start + 1) if end is not None else None
                crange = f"bytes {start}-{end}/{total_size if total_size > 0 else '*'}" if end is not None else None

                self.send_response(206)
                self.send_header("Content-Type", ct)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("transferMode.dlna.org", "Streaming")
                self.send_header("contentFeatures.dlna.org", DLNA_VOD_CF)
                if crange:
                    self.send_header("Content-Range", crange)
                if clen is not None:
                    self.send_header("Content-Length", str(clen))
                self.send_header("Connection", "keep-alive")
                self.end_headers()

                if not head:
                    if a and not b:
                        self._follow_seek(entry, start)
                    self._stream_slices(entry, start, end)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _follow_seek(self, entry, start):
            # An open-ended read from past the window is the renderer seeking. Its position report
            # comes seconds later, and until then the pacer would hold back the very read the seek
            # is waiting on.
            clock = getattr(pacer, "clock", None)
            rate = _rate(entry)
            if clock is not None and rate > 0 and pacer.would_wait(start / rate):
                log(f"file_vod [track {entry['idx']}]: seek to {start / rate:.0f}s; moving the pacer there")
                clock.seek(start / rate)

        def _stream_slices(self, entry, start, end):
            pos = start
            # Each slice is one upstream range request. A browser's player reads an MP4 as one long
            # range; 5 MB slices meant a new request every ~1.5 s of a 30 Mbit/s VR file (a
            # downloader's pattern, and a first-byte wait each time). 32 MB keeps requests rare while
            # a dropped connection still resumes from the slice.
            SLICE_MAX = 32 * 1024 * 1024
            n_slice = 0
            while end is None or pos <= end:
                want_end = min(end, pos + SLICE_MAX - 1) if end is not None else (pos + SLICE_MAX - 1)
                rng = f"bytes={pos}-{want_end}"
                rate = _rate(entry)
                media_t = (pos / rate) if rate > 0 else None
                t_req = time.monotonic()
                try:
                    up = entry["client"].fetch(
                        entry["url"],
                        range_header=rng,
                        media_t=media_t,
                        bitrate_bps=(rate * 8.0) if rate > 0 else None,
                    )
                except Exception:
                    break
                if up is None:
                    break
                status = up.status_code
                if status not in (200, 206):
                    up.close()
                    switched = False
                    all_alts = list(entry.get("candidates", []))
                    if is_astala_url(entry["url"]):
                        deob_cur = deobfuscate_astala_url(entry["url"])
                        if deob_cur != entry["url"] and deob_cur not in all_alts:
                            all_alts.insert(0, deob_cur)
                    for alt_u in all_alts:
                        if alt_u and alt_u != entry["url"] and same_video(
                                alt_u, entry["url"], entry["duration"], entry["headers"]):
                            try:
                                alt_up = entry["client"].fetch(
                                    alt_u,
                                    range_header=rng,
                                    media_t=media_t,
                                    bitrate_bps=(rate * 8.0) if rate > 0 else None,
                                )
                                if alt_up and alt_up.status_code in (200, 206):
                                    log(f"file_vod: track {entry['idx']} slice stream switched to candidate {alt_u}")
                                    entry["url"] = alt_u
                                    up = alt_up
                                    status = alt_up.status_code
                                    switched = True
                                    break
                                elif alt_up:
                                    alt_up.close()
                            except Exception:
                                pass
                    if not switched:
                        break
                if status == 200 and pos != 0:
                    up.close()
                    break
                bytes_in_slice = 0
                t_first = time.monotonic()
                try:
                    for chunk in up.iter_content(262144):
                        if not chunk:
                            continue
                        if end is not None and pos + len(chunk) > end + 1:
                            chunk = chunk[:(end + 1 - pos)]
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        _PROXY_STATS["bytes_served"] += len(chunk)
                        pos += len(chunk)
                        bytes_in_slice += len(chunk)
                        if end is not None and pos > end:
                            break
                finally:
                    up.close()
                    n_slice += 1
                    took = time.monotonic() - t_first
                    if bytes_in_slice and took > 0:
                        # where the time goes: the site's first-byte wait vs. its delivery rate
                        log(f"file_vod [track {entry['idx']}]: slice {n_slice} {bytes_in_slice / 1e6:.1f} MB at "
                            f"{(pos - bytes_in_slice) / 1e6:.0f} MB: first byte {t_first - t_req:.2f}s, "
                            f"{bytes_in_slice * 8 / took / 1e6:.1f} Mbit/s"
                            + (f" (needs {rate * 8 / 1e6:.1f})" if rate > 0 else ""), logging.DEBUG)
                if bytes_in_slice == 0:
                    break
                if status == 200:
                    break
                cr = getattr(up, "headers", {}).get("Content-Range") or getattr(up, "headers", {}).get("content-range") or ""
                m_tot = re.match(r"bytes\s+\d+-\d+/(\d+)", cr)
                if m_tot and entry["meta"]["size"] == 0:
                    entry["meta"]["size"] = int(m_tot.group(1))
                if end is None and m_tot and pos >= int(m_tot.group(1)):
                    break

    return FileVodHandler
