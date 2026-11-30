"""stitched MP4 with reserved segment sizes: no measuring, every segment padded to its slot with a free
box, and the result is a valid, seekable MP4 (ffprobe/ffmpeg read it and seek into it)."""

import http.server
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest
import urllib.request

os.environ.setdefault("SLC_VPN_ONLY", "0")

from helper.streaming_lan_cast.servers import hls_stitch
from helper.streaming_lan_cast.servers.hls_stitch import StitchedSegmentIndex, make_stitched_mp4_server
from helper.streaming_lan_cast.servers.manifest import ManifestAST

FF, FP = shutil.which("ffmpeg"), shutil.which("ffprobe")


@unittest.skipUnless(FF and FP, "needs ffmpeg and ffprobe")
class TestReservedSizes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="stitch-reserved-")
        d = cls.dir
        subprocess.run([FF, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "12",
                        "-c:v", "libx264", "-g", "48", "-b:v", "800k", "-maxrate", "900k", "-bufsize", "900k",
                        "-c:a", "aac", "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "vod",
                        "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
                        "-hls_segment_filename", os.path.join(d, "seg-%d.m4s"), os.path.join(d, "index.m3u8")],
                       check=True, timeout=120)
        # flixcdn's segments are plain moof+mdat; ffmpeg's add styp+sidx per segment, which confuses
        # readers of a stitched file. Keep only moof/mdat, like the real site.
        for name in os.listdir(d):
            if name.endswith(".m4s"):
                path = os.path.join(d, name)
                data, out, off = open(path, "rb").read(), b"", 0
                while off + 8 <= len(data):
                    size, typ = struct.unpack(">I4s", data[off:off + 8])
                    if typ in (b"moof", b"mdat"):
                        out += data[off:off + size]
                    off += size
                open(path, "wb").write(out)
        handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=d, **k)  # noqa: E731
        http.server.SimpleHTTPRequestHandler.log_message = lambda *a: None
        cls.origin = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=cls.origin.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{cls.origin.server_address[1]}/"
        ast = ManifestAST.from_string(open(os.path.join(d, "index.m3u8")).read())
        cls.init = base + ast.init_map_uri
        cls.segs = [base + s.uri for s in ast.segments]
        cls.extinf = [s.duration for s in ast.segments]
        cls.real = [os.path.getsize(os.path.join(d, s.uri)) for s in ast.segments]
        hls_stitch._INDEX_DIR_OVERRIDE = d          # keep saved sizes out of the owner's home

    @classmethod
    def tearDownClass(cls):
        cls.origin.shutdown()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def setUp(self):
        self._orig_cache = hls_stitch._index_cache_file
        hls_stitch._index_cache_file = lambda i, s: os.path.join(self.dir, "none.json")   # nothing saved

    def tearDown(self):
        hls_stitch._index_cache_file = self._orig_cache

    def _serve(self, idx):
        httpd, url = make_stitched_mp4_server(idx, bind_ip="127.0.0.1", port=0)
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        return url

    def test_reserved_file_is_valid_and_seekable_without_measuring(self):
        idx = StitchedSegmentIndex.reserve_and_build(self.init, self.segs, self.extinf, peak_bps=1_200_000)
        self.assertIsNotNone(idx)
        self.assertEqual(len(idx.slot_by_url), len(self.segs))
        for slot, real in zip(idx.segment_sizes, self.real):
            self.assertGreater(slot, real + 8)               # every real segment fits with its free box
        url = self._serve(idx)
        with urllib.request.urlopen(url, timeout=60) as r:
            whole = r.read()
        self.assertEqual(len(whole), idx.total_size)
        out = os.path.join(self.dir, "padded.mp4")
        with open(out, "wb") as f:
            f.write(whole)
        info = subprocess.run([FP, "-v", "error", "-show_entries", "format=duration:stream=codec_name",
                               "-of", "csv=p=0", out], capture_output=True, text=True, timeout=30).stdout.split()
        self.assertIn("h264", info)
        self.assertAlmostEqual(float(info[-1]), 12.0, delta=0.6)
        # decodes all the way through, and a seek lands and decodes
        dec = subprocess.run([FF, "-v", "error", "-i", out, "-f", "null", "-"], capture_output=True, text=True,
                             timeout=60)
        self.assertEqual(dec.returncode, 0, dec.stderr[-400:])
        self.assertEqual(dec.stderr.strip(), "")
        seek = subprocess.run([FF, "-v", "error", "-ss", "8.5", "-i", out, "-frames:v", "1", "-f", "null", "-"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(seek.returncode, 0, seek.stderr[-400:])
        # a byte range at a segment boundary from the sidx starts exactly at that segment's moof
        k = 2
        off = idx.cumulative_offsets[k]
        rq = urllib.request.Request(url, headers={"Range": f"bytes={off}-{off + 7}"})
        with urllib.request.urlopen(rq, timeout=30) as r:
            self.assertEqual(r.read()[4:8], b"moof")

    def test_no_declared_peak_reserves_from_segment_0_and_height(self):
        # the page loaded only a media playlist: no BANDWIDTH anywhere
        idx = StitchedSegmentIndex.reserve_and_build(self.init, self.segs, self.extinf, peak_bps=0)
        self.assertIsNotNone(idx)
        for slot, real in zip(idx.segment_sizes, self.real):
            self.assertGreater(slot, real + 8)
        self.assertIn(self.segs[0], idx.prefetched)       # segment 0 is served from what was read
        url = self._serve(idx)
        with urllib.request.urlopen(url, timeout=60) as r:
            whole = r.read()
        out = os.path.join(self.dir, "nopeak.mp4")
        with open(out, "wb") as f:
            f.write(whole)
        dec = subprocess.run([FF, "-v", "error", "-i", out, "-f", "null", "-"], capture_output=True, text=True,
                             timeout=60)
        self.assertEqual(dec.returncode, 0, dec.stderr[-400:])
        self.assertEqual(dec.stderr.strip(), "")

    def test_a_segment_over_its_slot_is_logged(self):
        idx = StitchedSegmentIndex.reserve_and_build(self.init, self.segs, self.extinf, peak_bps=10_000)
        data = b"x" * (idx.segment_sizes[0] + 100)
        out = idx.pad(self.segs[0], data)
        self.assertEqual(len(out), idx.segment_sizes[0])      # the layout holds; the overflow is logged
        self.assertIn(self.segs[0], idx.overflowed)

    def test_fmp4_is_player_with_or_without_a_declared_peak(self):
        from helper.streaming_lan_cast.core.source import Rendition, Source, Timeline
        from helper.streaming_lan_cast.strategies.seekable_file import SeekableFile
        r = [Rendition(url="https://cdn/1080.m3u8", height=1080, bandwidth=2_100_000, container="fmp4"),
             Rendition(url="https://cdn/720.m3u8", height=720, bandwidth=1_200_000, container="fmp4")]
        src = Source(protocol="hls", url="https://cdn/m.m3u8", renditions=r, timeline=Timeline(kind="vod"))
        self.assertEqual(SeekableFile().requests_for(src), "player")
        r[1].bandwidth = 0                       # no declared peak: still reserved (from segment 0)
        self.assertEqual(SeekableFile().requests_for(src), "player")


if __name__ == "__main__":
    unittest.main()
