"""Unit and integration tests for the DLNA MediaServer ContentDirectoryService."""

import html
import json
import os
import tempfile
import unittest
import urllib.request

from streaming_lan_cast.config import QUEUE_CACHE_FILE
from streaming_lan_cast.servers.media_server import (
    DlnaMediaServer,
    get_queue_items,
    save_queue_items,
    start_media_server,
    stop_media_server,
)


class TestMediaServer(unittest.TestCase):
    """Test MediaServer description, SOAP Browse, and queue caching."""

    @classmethod
    def setUpClass(cls):
        cls.orig_queue_content = None
        if os.path.exists(QUEUE_CACHE_FILE):
            try:
                with open(QUEUE_CACHE_FILE, "r", encoding="utf-8") as f:
                    cls.orig_queue_content = f.read()
            except Exception:
                pass

        cls.test_items = [
            {"title": "Video Alpha", "duration": 600.0, "url": "http://test.com/a.mp4", "media": "http://test.com/a.mp4"},
            {"title": "Video Beta", "duration": 1200.0, "url": "http://test.com/b.mp4", "media": "http://test.com/b.mp4"},
        ]
        save_queue_items(cls.test_items)
        cls.port = 43919
        cls.server = start_media_server(host_ip="127.0.0.1", port=cls.port)

    @classmethod
    def tearDownClass(cls):
        stop_media_server()
        if cls.orig_queue_content is not None:
            try:
                with open(QUEUE_CACHE_FILE, "w", encoding="utf-8") as f:
                    f.write(cls.orig_queue_content)
            except Exception:
                pass
        elif os.path.exists(QUEUE_CACHE_FILE):
            try:
                os.remove(QUEUE_CACHE_FILE)
            except OSError:
                pass

    def test_device_description(self):
        url = f"http://127.0.0.1:{self.port}/desc.xml"
        resp = urllib.request.urlopen(url, timeout=3).read().decode("utf-8")
        self.assertIn("Streaming LAN Cast (Queue)", resp)
        self.assertIn("urn:schemas-upnp-org:service:ContentDirectory:1", resp)
        self.assertIn("urn:schemas-upnp-org:service:ConnectionManager:1", resp)

    def test_cds_scpd(self):
        url = f"http://127.0.0.1:{self.port}/cds.xml"
        resp = urllib.request.urlopen(url, timeout=3).read().decode("utf-8")
        self.assertIn("<name>Browse</name>", resp)
        self.assertIn("<name>GetSystemUpdateID</name>", resp)

    def test_soap_browse_root_children(self):
        soap_req = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
<s:Body>
<u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">
<ObjectID>0</ObjectID>
<BrowseFlag>BrowseDirectChildren</BrowseFlag>
<Filter>*</Filter>
<StartingIndex>0</StartingIndex>
<RequestedCount>0</RequestedCount>
<SortCriteria></SortCriteria>
</u:Browse>
</s:Body>
</s:Envelope>"""
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/cds/action",
            data=soap_req.encode("utf-8"),
            headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'},
        )
        resp = urllib.request.urlopen(req, timeout=3).read().decode("utf-8")
        self.assertIn("BrowseResponse", resp)
        self.assertIn("Active Video Queue", resp)
        self.assertIn("Video Alpha", resp)
        self.assertIn("Video Beta", resp)
        self.assertIn(f"http://127.0.0.1:{self.port}/media/0/stream.mp4", resp)

    def test_soap_browse_queue_container(self):
        soap_req = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
<s:Body>
<u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">
<ObjectID>queue</ObjectID>
<BrowseFlag>BrowseDirectChildren</BrowseFlag>
<Filter>*</Filter>
<StartingIndex>0</StartingIndex>
<RequestedCount>0</RequestedCount>
<SortCriteria></SortCriteria>
</u:Browse>
</s:Body>
</s:Envelope>"""
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/cds/action",
            data=soap_req.encode("utf-8"),
            headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'},
        )
        resp = urllib.request.urlopen(req, timeout=3).read().decode("utf-8")
        self.assertIn("BrowseResponse", resp)
        self.assertIn("Video Alpha", resp)
        self.assertIn("Video Beta", resp)

    def test_combined_m3u8_uses_seekable_virtual_ts_slices(self):
        url = f"http://127.0.0.1:{self.port}/queue/combined.m3u8"
        manifest = urllib.request.urlopen(url, timeout=3).read().decode("utf-8")
        self.assertIn("#EXTM3U", manifest)
        self.assertIn("#EXT-X-TARGETDURATION:16", manifest)
        self.assertIn("#EXT-X-DISCONTINUITY", manifest)
        self.assertIn(f"http://127.0.0.1:{self.port}/media/0/seg/0.ts", manifest)
        self.assertIn(f"http://127.0.0.1:{self.port}/media/0/seg/59.ts", manifest)
        self.assertIn(f"http://127.0.0.1:{self.port}/media/1/seg/0.ts", manifest)
        self.assertIn(f"http://127.0.0.1:{self.port}/media/1/seg/119.ts", manifest)
        self.assertNotIn("/stream.mp4", manifest)
        self.assertIn("#EXT-X-ENDLIST", manifest)


class TestMp4HlsSlicer(unittest.TestCase):
    """Unit and end-to-end tests for Mp4HlsSlicer keyframe mapping, TS splitting, and seeking."""

    def test_slice_grid_and_keyframe_bounds(self):
        from streaming_lan_cast.servers.mp4_hls_slicer import slice_grid, compute_segment_bounds

        grid = slice_grid(25.4, slice_sec=10.0)
        self.assertEqual(len(grid), 3)
        self.assertAlmostEqual(sum(g[3] for g in grid), 25.4, places=3)

        # Tiny <1s tail merges into previous segment
        grid_tail = slice_grid(20.4, slice_sec=10.0)
        self.assertEqual(len(grid_tail), 2)
        self.assertAlmostEqual(grid_tail[-1][3], 10.4, places=3)

        # 4s GOP keyframes snap cleanly around 10s grid without drift
        kfs = [i * 4.0 for i in range(10)]
        bounds, aligned = compute_segment_bounds(40.0, slice_sec=10.0, keyframes=kfs)
        self.assertTrue(aligned)
        self.assertEqual(bounds, [0.0, 12.0, 20.0, 32.0, 40.0])

        # Sparse >15s GOP falls back cleanly to nominal non-aligned bounds
        sparse_kfs = [0.0, 20.0, 40.0]
        bounds_s, aligned_s = compute_segment_bounds(40.0, slice_sec=10.0, keyframes=sparse_kfs)
        self.assertFalse(aligned_s)
        self.assertEqual(bounds_s, [0.0, 10.0, 20.0, 30.0, 40.0])

    def test_parse_mp4_moov_boxes(self):
        import struct
        from streaming_lan_cast.servers.mp4_hls_slicer import parse_mp4_moov

        def box(typ: bytes, payload: bytes) -> bytes:
            return struct.pack(">I4s", 8 + len(payload), typ) + payload

        mvhd = box(b"mvhd", b"\x00\x00\x00\x00" + b"\x00" * 8 + struct.pack(">II", 1000, 12000) + b"\x00" * 80)
        hdlr = box(b"hdlr", b"\x00" * 8 + b"vide" + b"\x00" * 16)
        mdhd = box(b"mdhd", b"\x00\x00\x00\x00" + b"\x00" * 8 + struct.pack(">II", 12800, 12800 * 12) + b"\x00" * 4)
        stsd = box(b"stsd", struct.pack(">II", 0, 1) + box(b"avc1", b"\x00" * 24))
        stts = box(b"stts", struct.pack(">IIII", 0, 1, 300, 512))  # 300 samples, delta 512 (25fps at 12800) = 0.04s/frame
        stss = box(b"stss", struct.pack(">IIIII", 0, 3, 1, 101, 201))  # keyframes at 0.0s, 4.0s, 8.0s
        stbl = box(b"stbl", stsd + stts + stss)
        minf = box(b"minf", stbl)
        mdia = box(b"mdia", mdhd + hdlr + minf)
        trak_v = box(b"trak", mdia)
        hdlr_a = box(b"hdlr", b"\x00" * 8 + b"soun" + b"\x00" * 16)
        stsd_a = box(b"stsd", struct.pack(">II", 0, 1) + box(b"mp4a", b"\x00" * 24))
        trak_a = box(b"trak", box(b"mdia", hdlr_a + box(b"minf", box(b"stbl", stsd_a))))
        moov = box(b"moov", mvhd + trak_v + trak_a)

        meta = parse_mp4_moov(moov)
        self.assertAlmostEqual(meta.duration, 12.0, places=2)
        self.assertEqual(meta.video_codec, "avc1")
        self.assertEqual(meta.audio_codec, "mp4a")
        self.assertTrue(meta.can_copy_video)
        self.assertTrue(meta.can_copy_audio)
        self.assertEqual(meta.keyframes, [0.0, 4.0, 8.0])

    def test_format_range_response_and_ts_splitter(self):
        from streaming_lan_cast.servers.mp4_hls_slicer import format_range_response, _TsStreamSplitter

        payload = b"0123456789ABCDEF"
        st200, h200, b200 = format_range_response(payload, None)
        self.assertEqual(st200, 200)
        self.assertEqual(b200, payload)

        st206, h206, b206 = format_range_response(payload, "bytes=4-9")
        self.assertEqual(st206, 206)
        self.assertEqual(b206, b"456789")
        self.assertIn(("Content-Range", "bytes 4-9/16"), h206)

        st416, _, _ = format_range_response(payload, "bytes=99-120")
        self.assertEqual(st416, 416)

        # Construct minimal PAT -> PMT -> video keyframe packets at 0.0s and 8.0s
        def make_pkt(pid: int, pusi: bool, afc: int, payload_bytes: bytes, rai: bool = False) -> bytes:
            b1 = (0x40 if pusi else 0x00) | ((pid >> 8) & 0x1F)
            b2 = pid & 0xFF
            b3 = (afc << 4) & 0x30
            pkt = bytearray(188)
            pkt[0:4] = bytes([0x47, b1, b2, b3])
            pos = 4
            if afc & 0x2:
                pkt[4] = 1  # adapt_len = 1
                pkt[5] = 0x40 if rai else 0x00
                pos = 6
            end = min(188, pos + len(payload_bytes))
            pkt[pos:end] = payload_bytes[:end - pos]
            return bytes(pkt)

        def encode_pts(sec: float) -> bytes:
            val = int(round(sec * 90000))
            return bytes([
                0x21 | (((val >> 30) & 0x07) << 1),
                (val >> 22) & 0xFF,
                0x01 | (((val >> 15) & 0x7F) << 1),
                (val >> 7) & 0xFF,
                0x01 | ((val & 0x7F) << 1),
            ])

        # PAT mapping program -> PMT PID 0x100
        pat_sec = bytes([0x00, 0x00, 0xB0, 0x0D, 0, 1, 0xC1, 0, 0, 0, 1, 0xE1, 0x00, 0, 0, 0, 0])
        pat_pkt = make_pkt(0x0000, True, 0x1, pat_sec)
        # PMT declaring video PID 0x0101 (stream_type 0x1B = H264)
        pmt_sec = bytes([0x00, 0x02, 0xB0, 0x12, 0, 1, 0xC1, 0, 0, 0xE1, 0x01, 0xF0, 0x00, 0x1B, 0xE1, 0x01, 0xF0, 0x00, 0, 0, 0, 0])
        pmt_pkt = make_pkt(0x0100, True, 0x1, pmt_sec)

        def vid_kf(pts_sec: float) -> bytes:
            pes = b"\x00\x00\x01\xe0\x00\x00\x80\x80\x05" + encode_pts(pts_sec)
            return make_pkt(0x0101, True, 0x3, pes, rai=True)

        pad_vid = make_pkt(0x0101, False, 0x1, b"\x00" * 20)
        produced = []
        splitter = _TsStreamSplitter([7.75], lambda idx, data: produced.append((idx, data)), start_idx=5)
        stream = (
            pat_pkt + pmt_pkt + vid_kf(0.0) + pad_vid
            + pat_pkt + pmt_pkt + vid_kf(4.0) + pad_vid
            + pat_pkt + pmt_pkt + vid_kf(8.0) + pad_vid
        )
        splitter.feed(stream)
        splitter.finish()
        self.assertEqual([idx for idx, _ in produced], [5, 6])
        self.assertEqual(len(produced[0][1]), 8 * 188)
        self.assertEqual(len(produced[1][1]), 4 * 188)
        self.assertTrue(produced[1][1].startswith(pat_pkt))

    def test_end_to_end_local_mp4_seek_slice(self):
        import functools
        import http.server
        import shutil
        import socketserver
        import subprocess
        import threading
        from streaming_lan_cast.servers.mp4_hls_slicer import Mp4HlsSlicer

        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not available")

        with tempfile.TemporaryDirectory() as td:
            mp4_path = os.path.join(td, "sample.mp4")
            subprocess.run([
                "ffmpeg", "-v", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=size=160x90:rate=25:duration=28",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=28",
                "-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-keyint_min", "50", "-sc_threshold", "0",
                "-c:a", "aac", "-movflags", "+faststart", mp4_path,
            ], check=True)
            with open(mp4_path, "rb") as mf:
                mp4_bytes = mf.read()
            ranges_seen = []

            class RangeHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_GET(self):
                    rng = self.headers.get("Range")
                    ranges_seen.append(rng)
                    s, e = 0, len(mp4_bytes) - 1
                    if rng and rng.startswith("bytes="):
                        a, b = rng[6:].split("-", 1)
                        s = int(a or 0)
                        e = min(int(b), len(mp4_bytes) - 1) if b else len(mp4_bytes) - 1
                        chunk = mp4_bytes[s:e + 1]
                        self.send_response(206)
                        self.send_header("Content-Range", f"bytes {s}-{e}/{len(mp4_bytes)}")
                    else:
                        chunk = mp4_bytes
                        self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)

            class ThreadedSrv(socketserver.ThreadingMixIn, http.server.HTTPServer):
                daemon_threads = True

            srv = ThreadedSrv(("127.0.0.1", 0), RangeHandler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            slicer = Mp4HlsSlicer()
            try:
                url = f"http://127.0.0.1:{srv.server_address[1]}/sample.mp4"
                # Jump directly to segment 2 (~20s) without ever touching segment 0 or 1
                st, _, seg2 = slicer.get_segment("test:0", url, seg_idx=2, duration=28.0, timeline_offset=100.0)
                self.assertEqual(st, 200)
                self.assertGreater(len(seg2), 188 * 10)
                self.assertEqual(seg2[0], 0x47)
                # Confirm Range 206 read works on cached segment
                st_r, hdrs_r, part = slicer.get_segment("test:0", url, seg_idx=2, duration=28.0, range_header="bytes=0-375", timeline_offset=100.0)
                self.assertEqual(st_r, 206)
                self.assertEqual(len(part), 376)
                self.assertEqual(part, seg2[:376])
            finally:
                slicer.close()
                srv.shutdown()
                srv.server_close()

    def test_hls_proxy_append_mode_progressive_mp4_immediate_seekable(self):
        from streaming_lan_cast.config import PLAYLIST_FILE
        from streaming_lan_cast.servers.hls_proxy import make_hls_proxy
        from streaming_lan_cast.core.pacer import NullPacer

        orig_pl = None
        if os.path.exists(PLAYLIST_FILE):
            with open(PLAYLIST_FILE, "r", encoding="utf-8") as f:
                orig_pl = f.read()

        handler_cls = None
        try:
            os.makedirs(os.path.dirname(PLAYLIST_FILE), exist_ok=True)
            with open(PLAYLIST_FILE, "w", encoding="utf-8") as f:
                json.dump({
                    "mode": "append",
                    "items": [
                        {"title": "Part A", "duration": 25.0, "media": "https://cdn.example/a.mp4", "url": "https://site.example/a"},
                        {"title": "Part B", "duration": 35.0, "media": "https://cdn.example/b.mp4", "url": "https://site.example/b"},
                    ],
                }, f)

            handler_cls = make_hls_proxy(
                "https://cdn.example/a.mp4",
                {"Referer": "https://site.example"},
                tv="127.0.0.1",
                pacer=NullPacer(),
            )
            pl = handler_cls._playlist
            self.assertEqual(pl.count, 2)
            self.assertAlmostEqual(pl.total_duration, 60.0)
            self.assertEqual(len(pl.items[0].segments), 3)
            self.assertEqual(len(pl.items[1].segments), 4)
            self.assertTrue(pl.items[1].segments[2].url.startswith("vseg://"))

            manifest = pl.generate_hls_manifest(base_proxy_url="http://127.0.0.1:9999", finished=True)
            self.assertIn("#EXT-X-TARGETDURATION:16", manifest)
            self.assertIn("#EXT-X-DISCONTINUITY", manifest)
            self.assertIn("#EXT-X-ENDLIST", manifest)
            self.assertIn("http://127.0.0.1:9999/item/1/seg/2", manifest)
        finally:
            if handler_cls is not None and getattr(handler_cls, "_mp4_slicer", None) is not None:
                handler_cls._mp4_slicer.close()
            if orig_pl is not None:
                with open(PLAYLIST_FILE, "w", encoding="utf-8") as f:
                    f.write(orig_pl)
            elif os.path.exists(PLAYLIST_FILE):
                os.remove(PLAYLIST_FILE)


class TestCombinedStreamAndFallback(unittest.TestCase):
    def test_combined_ts_unaligned_range_aligns_packets_and_tail_padding(self):
        import http.server
        import socketserver
        import threading
        import urllib.request
        from unittest.mock import patch
        from streaming_lan_cast.servers.combined_ts import CombinedByteStream, TS_PACKET_SIZE
        from streaming_lan_cast.servers.mp4_hls_slicer import Mp4HlsSlicer

        fake_ts_pkt = b"\x47\x40\x00\x10" + b"\xab" * (TS_PACKET_SIZE - 4)
        fake_slate = fake_ts_pkt * 3000  # 564,000 bytes (< virtual 20 MB -> hits tail padding)

        slicer = Mp4HlsSlicer()
        cts = CombinedByteStream(slicer)
        items = [{"url": "http://127.0.0.1:9/dead.mp4", "title": "DeadItem", "duration": 10.0}]

        def item_info(it):
            return it["url"], it["title"], {}

        class _H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                cts.handle_http(self, items, item_info)

            def do_HEAD(self):
                cts.handle_http(self, items, item_info, head_only=True)

            def log_message(self, *args):
                pass

        class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        srv = _Srv(("127.0.0.1", 0), _H)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with patch("streaming_lan_cast.servers.combined_ts._ffmpeg_bin", return_value=""), \
                 patch(
                     "streaming_lan_cast.servers.combined_ts.generate_white_ts_chunk",
                     side_effect=lambda duration=5.0, ts_offset=0.0: fake_ts_pkt if ts_offset >= 9.0 else fake_slate,
                 ):
                # 1. HEAD reports video/mp2t + Accept-Ranges + virtual size % 188 == 0
                req = urllib.request.Request(f"http://127.0.0.1:{port}/queue/combined.ts", method="HEAD")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Content-Type"), "video/mp2t")
                    self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
                    total_size = int(resp.headers.get("Content-Length"))
                    self.assertEqual(total_size % TS_PACKET_SIZE, 0)

                # 2. Unaligned mid-stream Range (250000 % 188 == 148) aligns base to 188B boundary
                start_off = 250000
                end_off = 251999
                req2 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/queue/combined.ts",
                    headers={"Range": f"bytes={start_off}-{end_off}"},
                )
                with urllib.request.urlopen(req2, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    body = resp.read()
                self.assertEqual(len(body), end_off - start_off + 1)
                self.assertEqual(cts._runs[-1].base % TS_PACKET_SIZE, 0)
                first_sync = (TS_PACKET_SIZE - (start_off % TS_PACKET_SIZE)) % TS_PACKET_SIZE
                self.assertEqual(body[first_sync], 0x47)
                self.assertEqual(body[first_sync + TS_PACKET_SIZE], 0x47)

                # 3. Unaligned tail Range triggers aligned TS_NULL_PKT padding after 1-packet EOF
                tail_start = total_size - 400
                req3 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/queue/combined.ts",
                    headers={"Range": f"bytes={tail_start}-{total_size - 1}"},
                )
                with urllib.request.urlopen(req3, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    tail_body = resp.read()
                self.assertEqual(len(tail_body), 400)
                tail_sync = (TS_PACKET_SIZE - (tail_start % TS_PACKET_SIZE)) % TS_PACKET_SIZE
                self.assertEqual(tail_body[tail_sync], 0x47)
                self.assertEqual(tail_body[tail_sync + 1], 0x1F)
                self.assertEqual(tail_body[tail_sync + 2], 0xFF)
                self.assertEqual(tail_body[tail_sync + TS_PACKET_SIZE], 0x47)
        finally:
            cts.close()
            slicer.close()
            srv.shutdown()
            srv.server_close()

    def test_mp4_slicer_unavailable_item_serves_white_ts_slate(self):
        from unittest.mock import patch
        from streaming_lan_cast.servers.combined_ts import TS_PACKET_SIZE
        from streaming_lan_cast.servers.mp4_hls_slicer import (
            Mp4HlsSlicer,
            _ffmpeg_bin,
            generate_white_ts_chunk,
            generate_white_mp4_bytes,
        )

        # Verify real ffmpeg dummy generators when ffmpeg binary is available
        if _ffmpeg_bin():
            ts_bytes = generate_white_ts_chunk(duration=1.5, ts_offset=30.0)
            self.assertGreater(len(ts_bytes), 0)
            self.assertEqual(len(ts_bytes) % TS_PACKET_SIZE, 0)
            self.assertEqual(ts_bytes[0], 0x47)

            mp4_bytes = generate_white_mp4_bytes(duration=1.5)
            self.assertIn(b"ftyp", mp4_bytes[:64])
            self.assertIn(b"moov", mp4_bytes)

        slicer = Mp4HlsSlicer()
        fake_slate = (b"\x47\x40\x00\x10" + b"\xcd" * (TS_PACKET_SIZE - 4)) * 20
        try:
            with patch.object(slicer._client, "fetch", side_effect=ConnectionError("upstream down")), \
                 patch("streaming_lan_cast.servers.mp4_hls_slicer._ffmpeg_bin", return_value=""), \
                 patch("streaming_lan_cast.servers.mp4_hls_slicer.generate_white_ts_chunk", return_value=fake_slate):
                code, hdrs, body = slicer.get_segment(
                    item_key="dead_item",
                    url="http://127.0.0.1:9/dead.mp4",
                    seg_idx=0,
                    duration=12.0,
                )
            self.assertEqual(code, 200)
            self.assertEqual(len(body) % TS_PACKET_SIZE, 0)
            self.assertEqual(body[0], 0x47)
            hdr_map = {k.lower(): v for k, v in hdrs}
            self.assertEqual(hdr_map.get("content-type"), "video/mp2t")
        finally:
            slicer.close()


if __name__ == "__main__":
    unittest.main()
