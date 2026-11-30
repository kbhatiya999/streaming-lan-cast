"""Unit tests for unique media URLs and per-server routing adaptations.

Tests media_path slugification, ID stability, uniqueness, and ensures routing
servers accept the new /<id>/<slug>.<ext> path shape.
"""

import http.server
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from helper.streaming_lan_cast.servers import (
    _make_dash_server,
    _make_dir_server,
    _make_transcode_server,
    bind_server_with_fallback,
    make_hls_proxy,
    make_stitched_mp4_server,
    media_path,
    slugify,
)
from helper.streaming_lan_cast.servers.hls_stitch import StitchedSegmentIndex


class TestMediaPath(unittest.TestCase):
    """Test media_path helper and slugification rules."""

    def test_stability(self):
        url = "https://example.com/video/123"
        title = "My Test Video"
        p1 = media_path(url, title, "mp4")
        p2 = media_path(url, title, "mp4")
        self.assertEqual(p1, p2)
        self.assertTrue(p1.startswith("/"))
        self.assertTrue(p1.endswith(".mp4"))

    def test_uniqueness(self):
        p1 = media_path("https://example.com/video/1", "Title", "mp4")
        p2 = media_path("https://example.com/video/2", "Title", "mp4")
        self.assertNotEqual(p1, p2)
        # ID is different
        id1 = p1.split("/")[1]
        id2 = p2.split("/")[1]
        self.assertNotEqual(id1, id2)
        self.assertEqual(len(id1), 8)
        self.assertEqual(len(id2), 8)

    def test_media_url_fallback(self):
        p = media_path("", "Direct File", "mp4", media_url="https://cdn.com/stream.mp4")
        self.assertTrue(p.endswith("/direct-file.mp4"))
        self.assertEqual(len(p.split("/")[1]), 8)

    def test_slug_unicode_accents(self):
        slug = slugify("Café crème & naïve façade")
        self.assertEqual(slug, "cafe-creme-naive-facade")

    def test_slug_quotes_and_brackets(self):
        slug = slugify("What's \"This\"? [Passthrough] (6K)")
        self.assertEqual(slug, "what-s-this-passthrough-6k")

    def test_slug_emojis(self):
        slug = slugify("Movie 🍿🎬 1080p")
        self.assertEqual(slug, "movie-1080p")

    def test_slug_empty_fallback(self):
        self.assertEqual(slugify(""), "video")
        self.assertEqual(slugify("   "), "video")
        self.assertEqual(slugify("---"), "video")
        self.assertEqual(slugify("日本語タイトル"), "video")

    def test_slug_max_length(self):
        long_title = "A" * 100
        slug = slugify(long_title, maxlen=60)
        self.assertEqual(len(slug), 60)
        self.assertEqual(slug, "a" * 60)

    def test_slug_no_trailing_dash_after_truncation(self):
        # Truncating right on a boundary dash
        title = "abcdef-" + "x" * 100
        slug = slugify(title, maxlen=6)
        self.assertEqual(slug, "abcdef")
        self.assertFalse(slug.endswith("-"))

    def test_extensions(self):
        for ext in ("mp4", "ts", "m3u8", "mpd", "webm", ".mp4"):
            p = media_path("https://example.com", "Title", ext)
            clean = ext.lstrip(".")
            self.assertTrue(p.endswith(f".{clean}"))


class TestRoutingServersMediaPath(unittest.TestCase):
    """Test that all routing servers accept the new /<id>/<slug>.<ext> path shape."""

    def setUp(self):
        self.cleanups = []

    def tearDown(self):
        for c in reversed(self.cleanups):
            try:
                c()
            except Exception:
                pass

    def test_hls_proxy_unique_path(self):
        """hls_proxy must serve the manifest on /<id>/<slug>.m3u8 and segments on /p?u=..."""
        m3u8_content = "#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:10.0,\nseg1.ts\n#EXT-X-ENDLIST\n"

        class DummyOrigin(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                if self.path.endswith(".m3u8"):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.end_headers()
                    self.wfile.write(m3u8_content.encode())
                elif self.path.endswith(".ts"):
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp2t")
                    self.end_headers()
                    self.wfile.write(b"MPEG-TS-DUMMY-DATA-188-BYTES")
                else:
                    self.send_error(404)

        orig_httpd, orig_port = bind_server_with_fallback("127.0.0.1", 0, DummyOrigin)
        t_orig = threading.Thread(target=orig_httpd.serve_forever, daemon=True)
        t_orig.start()
        self.cleanups.append(lambda: (orig_httpd.shutdown(), orig_httpd.server_close()))

        origin_url = f"http://127.0.0.1:{orig_port}/playlist.m3u8"
        proxy_handler = make_hls_proxy(origin_url, {}, tv="127.0.0.1")
        proxy_httpd, proxy_port = bind_server_with_fallback("127.0.0.1", 0, proxy_handler)
        t_proxy = threading.Thread(target=proxy_httpd.serve_forever, daemon=True)
        t_proxy.start()
        self.cleanups.append(lambda: (proxy_httpd.shutdown(), proxy_httpd.server_close()))

        path = media_path("https://site.com/video1", "Monique Reed", "m3u8")
        req_url = f"http://127.0.0.1:{proxy_port}{path}"

        with urllib.request.urlopen(req_url, timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            body = resp.read().decode("utf-8")
            self.assertIn("#EXTM3U", body)
            self.assertIn("/p?u=", body)

    def test_hls_stitch_unique_path(self):
        """hls_stitch must accept /<id>/<slug>.mp4 for HEAD and GET."""
        index = StitchedSegmentIndex(
            init_bytes=b"ftypisom" + b"\x00" * 32,
            segment_urls=[],
            segment_sizes=[],
        )
        path = media_path("https://site.com/v", "Test Movie", "mp4")
        httpd, local_url = make_stitched_mp4_server(index, bind_ip="127.0.0.1", port=0, media_url_path=path)
        self.cleanups.append(lambda: (httpd.shutdown(), httpd.server_close()))

        self.assertTrue(local_url.endswith(path))

        # HEAD request
        req = urllib.request.Request(local_url, method="HEAD")
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "video/mp4")
            self.assertEqual(resp.headers.get("Content-Length"), "40")

        # GET request
        with urllib.request.urlopen(local_url, timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            data = resp.read()
            self.assertEqual(len(data), 40)

        # Non-matching path returns 404
        bad_url = local_url.replace(".mp4", ".mkv")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(bad_url, timeout=3.0)
        self.assertEqual(ctx.exception.code, 404)

    def test_transcode_server_unique_path(self):
        """transcode server must serve MPD on /<id>/<slug>.mpd and relative inits/segments."""
        td = tempfile.mkdtemp(prefix="tc_test_")
        self.cleanups.append(lambda: shutil.rmtree(td, ignore_errors=True))

        valid_box = b"\x00\x00\x00\x10ftypisom\x00\x00\x00\x00"
        with open(os.path.join(td, "init_v.mp4"), "wb") as f:
            f.write(valid_box)

        handler = _make_transcode_server(td, 10.0, "http://127.0.0.1/orig.m3u8", {}, tv="127.0.0.1")
        httpd, port = bind_server_with_fallback("127.0.0.1", 0, handler)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        self.cleanups.append(lambda: (httpd.shutdown(), httpd.server_close()))

        ident = "509b93b4"
        mpd_path = f"/{ident}/my-video.mpd"

        # Manifest
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{mpd_path}", timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("application/dash+xml", resp.headers.get("Content-Type", ""))
            body = resp.read().decode("utf-8")
            self.assertIn("<MPD", body)

        # Relative init under same directory
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/{ident}/init_v.mp4", timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), valid_box)

    def test_dash_server_unique_path(self):
        """dash_server must serve MPD on /<id>/<slug>.mpd and forward relative video/audio requests."""
        class DummyCdn(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.end_headers()
                self.wfile.write(b"CDN_BYTES")

        cdn_httpd, cdn_port = bind_server_with_fallback("127.0.0.1", 0, DummyCdn)
        t_cdn = threading.Thread(target=cdn_httpd.serve_forever, daemon=True)
        t_cdn.start()
        self.cleanups.append(lambda: (cdn_httpd.shutdown(), cdn_httpd.server_close()))

        upstreams = {
            "/video0.mp4": f"http://127.0.0.1:{cdn_port}/orig_v0.mp4",
            "/audio.mp4": f"http://127.0.0.1:{cdn_port}/orig_a.mp4",
        }
        mpd_sample = "<MPD><BaseURL>video0.mp4</BaseURL></MPD>"
        handler = _make_dash_server(mpd_sample, upstreams, "TestUA", tv="127.0.0.1")
        httpd, port = bind_server_with_fallback("127.0.0.1", 0, handler)
        t_dash = threading.Thread(target=httpd.serve_forever, daemon=True)
        t_dash.start()
        self.cleanups.append(lambda: (httpd.shutdown(), httpd.server_close()))

        ident = "abcdef01"
        mpd_path = f"/{ident}/youtube-vod.mpd"

        # Manifest
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{mpd_path}", timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read().decode("utf-8"), mpd_sample)

        # Relative video stream under /<id>/video0.mp4
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/{ident}/video0.mp4", timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), b"CDN_BYTES")

    def test_dir_server_unique_path(self):
        """_make_dir_server must map /<id>/<slug>.m3u8 to index.m3u8 and /<id>/index0.ts to index0.ts."""
        td = tempfile.mkdtemp(prefix="dir_test_")
        self.cleanups.append(lambda: shutil.rmtree(td, ignore_errors=True))

        with open(os.path.join(td, "index.m3u8"), "w") as f:
            f.write("#EXTM3U\nindex0.ts\n")
        with open(os.path.join(td, "index0.ts"), "wb") as f:
            f.write(b"TS_CHUNK")

        handler = _make_dir_server(td, tv="127.0.0.1")
        httpd, port = bind_server_with_fallback("127.0.0.1", 0, handler)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        self.cleanups.append(lambda: (httpd.shutdown(), httpd.server_close()))

        ident = "12345678"

        # /<id>/slug.m3u8 -> serves index.m3u8
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/{ident}/my-title.m3u8", timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("#EXTM3U", resp.read().decode("utf-8"))

        # /<id>/index0.ts -> serves index0.ts
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/{ident}/index0.ts", timeout=3.0) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), b"TS_CHUNK")


if __name__ == "__main__":
    unittest.main()
