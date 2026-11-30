"""Unit tests for StitchedSegmentIndex and StitchedMp4Server (Virtual fMP4 stitching)."""

import http.client
import urllib.parse
import urllib.request
import unittest

from helper.streaming_lan_cast.servers.hls_stitch import (
    StitchedSegmentIndex,
    make_stitched_mp4_server,
)
from helper.streaming_lan_cast.servers.segment_cache import SegmentCache


class TestHlsStitch(unittest.TestCase):
    def setUp(self):
        # 100 bytes init fragment
        self.init_bytes = b"I" * 100
        # 3 segments: seg0=500B, seg1=400B, seg2=600B. Total = 100 + 500 + 400 + 600 = 1600B.
        self.segment_urls = [
            "https://cdn.example.com/seg0.m4s",
            "https://cdn.example.com/seg1.m4s",
            "https://cdn.example.com/seg2.m4s",
        ]
        self.segment_sizes = [500, 400, 600]
        self.index = StitchedSegmentIndex(
            self.init_bytes,
            self.segment_urls,
            self.segment_sizes,
        )

    def test_cumulative_offsets_and_total_size(self):
        self.assertEqual(self.index.total_size, 1600)
        self.assertEqual(self.index.init_len, 100)
        # Seg 0 spans [100, 599]
        # Seg 1 spans [600, 999]
        # Seg 2 spans [1000, 1599]
        self.assertEqual(self.index.cumulative_offsets, [100, 600, 1000, 1600])

    def test_map_range_init_only(self):
        # Range 0-99 -> entire init fragment
        slices = self.index.map_range(0, 99)
        self.assertEqual(len(slices), 1)
        self.assertEqual(slices[0], (-1, 0, 99))

    def test_map_range_spanning_init_and_seg0(self):
        # Range 50-149 -> init[50:99] (50 bytes) + seg0[0:49] (50 bytes)
        slices = self.index.map_range(50, 149)
        self.assertEqual(len(slices), 2)
        self.assertEqual(slices[0], (-1, 50, 99))
        self.assertEqual(slices[1], (0, 0, 49))

    def test_map_range_single_segment(self):
        # Range 100-599 -> entire seg 0
        slices = self.index.map_range(100, 599)
        self.assertEqual(len(slices), 1)
        self.assertEqual(slices[0], (0, 0, 499))

    def test_map_range_spanning_two_segments(self):
        # Range 550-650 -> seg0[450:499] (50 bytes) + seg1[0:50] (51 bytes)
        slices = self.index.map_range(550, 650)
        self.assertEqual(len(slices), 2)
        self.assertEqual(slices[0], (0, 450, 499))
        self.assertEqual(slices[1], (1, 0, 50))

    def test_map_range_last_segment(self):
        # Range 1500-1599 -> seg2[500:599]
        slices = self.index.map_range(1500, 1599)
        self.assertEqual(len(slices), 1)
        self.assertEqual(slices[0], (2, 500, 599))

    def test_stitched_mp4_server_live_requests(self):
        # Populate pre-loaded cache for segments so no network call is needed
        cache = SegmentCache(max_segments=5)
        cache.put("https://cdn.example.com/seg0.m4s", b"0" * 500)
        cache.put("https://cdn.example.com/seg1.m4s", b"1" * 400)
        cache.put("https://cdn.example.com/seg2.m4s", b"2" * 600)

        httpd, local_url = make_stitched_mp4_server(
            self.index,
            bind_ip="127.0.0.1",
            port=18220,
            segment_cache=cache,
        )

        try:
            # 1. HEAD request
            req = urllib.request.Request(local_url, method="HEAD")
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Content-Type"), "video/mp4")
                self.assertEqual(resp.headers.get("Content-Length"), "1600")
                self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")

            # 2. GET range 0-99 (init fragment)
            req = urllib.request.Request(local_url, headers={"Range": "bytes=0-99"})
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.headers.get("Content-Range"), "bytes 0-99/1600")
                self.assertEqual(resp.headers.get("Content-Length"), "100")
                body = resp.read()
                self.assertEqual(len(body), 100)
                self.assertEqual(body, b"I" * 100)

            # 3. GET range 50-149 (spans init + seg0)
            req = urllib.request.Request(local_url, headers={"Range": "bytes=50-149"})
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.headers.get("Content-Range"), "bytes 50-149/1600")
                self.assertEqual(resp.headers.get("Content-Length"), "100")
                body = resp.read()
                self.assertEqual(len(body), 100)
                # First 50 bytes should be "I" from init, next 50 bytes should be "0" from seg0
                self.assertEqual(body[:50], b"I" * 50)
                self.assertEqual(body[50:], b"0" * 50)

            # 4. GET range 1500-1599 (end of video, seg2)
            req = urllib.request.Request(local_url, headers={"Range": "bytes=1500-1599"})
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.headers.get("Content-Range"), "bytes 1500-1599/1600")
                self.assertEqual(resp.headers.get("Content-Length"), "100")
                body = resp.read()
                self.assertEqual(len(body), 100)
                self.assertEqual(body, b"2" * 100)

            # 5. Out of bounds range (416)
            req = urllib.request.Request(local_url, headers={"Range": "bytes=2000-2500"})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5.0)
            self.assertEqual(ctx.exception.code, 416)

        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()


def _box(typ, payload):
    import struct
    return struct.pack(">I4s", 8 + len(payload), typ) + payload


def _full(typ, version, payload):
    return _box(typ, bytes([version, 0, 0, 0]) + payload)


def _trak(track_id, handler, timescale, duration):
    import struct
    tkhd = _full(b"tkhd", 0, struct.pack(">III", 0, 0, track_id) + b"\0" * 68)
    mdhd = _full(b"mdhd", 0, struct.pack(">IIII", 0, 0, timescale, duration) + b"\0" * 4)
    hdlr = _full(b"hdlr", 0, b"\0" * 4 + handler + b"\0" * 13)
    return _box(b"trak", tkhd + _box(b"mdia", mdhd + hdlr))


def _segment(tfdts):
    import struct
    trafs = b"".join(
        _box(b"traf", _full(b"tfhd", 0, struct.pack(">I", tid)) + _full(b"tfdt", 1, struct.pack(">Q", t)))
        for tid, t in tfdts
    )
    return _box(b"moof", _full(b"mfhd", 0, b"\0" * 4) + trafs) + _box(b"mdat", b"x" * 32)


class TestStitchSidx(unittest.TestCase):
    def setUp(self):
        from helper.streaming_lan_cast.servers import hls_stitch
        self.h = hls_stitch
        # Audio track first, so the video lookup must go by handler, not position
        self.init = _box(b"ftyp", b"iso6\0\0\0\0") + _box(
            b"moov", _trak(2, b"soun", 48000, 0) + _trak(1, b"vide", 90000, 1080000)
        )

    def test_video_track_found_by_handler(self):
        self.assertEqual(self.h._video_track(self.init), (1, 90000, 1080000))

    def test_segment_tfdt_picks_the_video_track(self):
        seg = _segment([(2, 192000), (1, 360000)])
        self.assertEqual(self.h._segment_tfdt(seg, 1), 360000)
        self.assertIsNone(self.h._segment_tfdt(seg, 7))

    def test_durations_from_tfdt_end_at_track_duration(self):
        durs = self.h._segment_durations([0, 360000, 720000], 1080000, 90000, None)
        self.assertEqual(durs, [360000, 360000, 360000])

    def test_durations_fall_back_to_extinf_without_drift(self):
        durs = self.h._segment_durations([0, None, None], 0, 90000, [4.004, 4.004, 4.004])
        self.assertEqual(sum(durs), round(12.012 * 90000))

    def test_sidx_fields(self):
        import struct
        sidx = self.h.build_sidx(1, 90000, 0, [500, 400], [360000, 360000])
        size, typ, ver = struct.unpack(">I4sB", sidx[:9])
        self.assertEqual((size, typ, ver, len(sidx)), (len(sidx), b"sidx", 1, 40 + 2 * 12))
        track, ts, ept, first_off, _, count = struct.unpack(">IIQQHH", sidx[12:40])
        self.assertEqual((track, ts, ept, first_off, count), (1, 90000, 0, 0, 2))
        self.assertEqual(struct.unpack(">III", sidx[40:52]), (500, 360000, 0x90000000))

    def test_sidx_parsed_by_ffprobe(self):
        import json, os, shutil, subprocess
        ffprobe = shutil.which("ffprobe") or os.path.expanduser("~/.local/share/streaming-lan-cast/ffprobe")
        if not os.path.exists(ffprobe):
            self.skipTest("ffprobe not available")
        segs = [_segment([(1, i * 360000)]) for i in range(3)]
        sidx = self.h.build_sidx(1, 90000, 0, [len(s) for s in segs], [360000] * 3)
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as f:
            f.write(self.init + sidx + b"".join(segs))
        try:
            out = subprocess.run([ffprobe, "-v", "trace", f.name], capture_output=True, text=True).stderr
            self.assertIn("type:'sidx'", out)
        finally:
            os.unlink(f.name)
