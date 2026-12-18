"""file-proxy through a local origin: bytes arrive intact, unpaced inside the window, and the
renderer-reported duration turns pacing on when the probe had none."""

import http.server
import os
import re
import threading
import time
import unittest
import urllib.request

os.environ.setdefault("SLC_VPN_ONLY", "0")

from helper.streaming_lan_cast.core.pacer import Pacer, PlaybackClock
from helper.streaming_lan_cast.servers.file_vod import make_file_vod_handler

BODY = bytes(range(256)) * (6 * 1024 * 1024 // 256)       # 6 MB


class _Origin(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    ranges = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
        a = int(m.group(1)) if m else 0
        b = int(m.group(2)) if (m and m.group(2)) else len(BODY) - 1
        b = min(b, len(BODY) - 1)
        _Origin.ranges.append((a, b))
        self.send_response(206)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Range", f"bytes {a}-{b}/{len(BODY)}")
        self.send_header("Content-Length", str(b - a + 1))
        self.end_headers()
        self.wfile.write(BODY[a:b + 1])


def _serve(handler):
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


class TestFileVodPacing(unittest.TestCase):
    def setUp(self):
        _Origin.ranges = []
        self.origin = _serve(_Origin)
        self.src = f"http://127.0.0.1:{self.origin.server_address[1]}/v.mp4"

    def tearDown(self):
        self.origin.shutdown()

    def _get(self, pacer, duration=0.0, rng="bytes=0-"):
        proxy = _serve(make_file_vod_handler(self.src, {}, duration=duration, pacer=pacer))
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{proxy.server_address[1]}/v.mp4",
                                         headers={"Range": rng})
            t0 = time.monotonic()
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
            return data, time.monotonic() - t0
        finally:
            proxy.shutdown()

    def test_bytes_intact_and_few_upstream_requests(self):
        data, _ = self._get(Pacer(PlaybackClock(), max_ahead_s=180))
        self.assertEqual(data, BODY)
        media = [r for r in _Origin.ranges if r != (0, 0)]
        self.assertEqual(len(media), 1)          # 6 MB fits in one 32 MB slice

    def test_inside_the_window_is_not_slowed(self):
        # 6 MB over 600 s = 80 kbit/s; at position 0 the whole file is 600 s ahead... so use a long
        # duration where all of it lies inside the window instead: 6 MB over 10 s, window 180 s
        data, dt = self._get(Pacer(PlaybackClock(), max_ahead_s=180), duration=10.0)
        self.assertEqual(data, BODY)
        self.assertLess(dt, 1.5)

    def test_a_seek_past_the_window_is_not_held_back(self):
        # 6 MiB over 600 s, window 200 s, playback at 0: a read from 500 s is past the window, and the
        # 100 s left after it fit inside once the clock has moved there
        clock = PlaybackClock()
        clock.report(0.0)
        start = len(BODY) * 5 // 6
        data, dt = self._get(Pacer(clock, max_ahead_s=200), duration=600.0, rng=f"bytes={start}-")
        self.assertEqual(data, BODY[start:])
        self.assertLess(dt, 4.0)                 # held back, it would wait 8 s first
        self.assertGreaterEqual(clock.position(), 499.0)

    def test_renderer_duration_turns_pacing_on(self):
        # no probe duration; the renderer reports 4 s for 6 MiB (12.6 Mbit/s). With the position held
        # at 0 and the smallest window (1 s), the first ~1.6 MB stream at once and the other ~4.7 MB
        # drip at 1.2x the bitrate (~1.9 MB/s): ~2.5 s in all
        clock = PlaybackClock()
        clock.report(0.0, duration=4.0)
        clock.set_playing(False)                 # the position holds at 0
        data, dt = self._get(Pacer(clock, max_ahead_s=1.0))
        self.assertEqual(data, BODY)
        self.assertGreater(dt, 1.8)
        self.assertLess(dt, 4.0)

if __name__ == "__main__":
    unittest.main()
