"""Unit tests for upstream CDN faults, signature expiration, and network resilience.

Verifies:
1. Transient upstream 404 on segment (/p) propagates cleanly without breaking the proxy.
2. Main playlist 403 (token/signature expiration) sets PROXY_ERR_FILE diagnostic for the popup.
3. Upstream network failure (connection refused) returns HTTP 502 Bad Gateway.
4. Image-wrapped media streams (e.g. 1x1 PNG header prepended) are de-wrapped and served as video/mp2t.
"""

import http.server
import json
import os
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from helper.streaming_lan_cast.config import PROXY_ERR_FILE
from helper.streaming_lan_cast.servers.hls_proxy import make_hls_proxy


class TestUpstreamResilience(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Ephemeral upstream mock server capable of programmable routes
        cls.routes = {}

        class ProgrammableHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                route = cls.routes.get(self.path)
                if not route:
                    self.send_response(404)
                    self.end_headers()
                    return

                status, headers, body = route
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def log_message(self, *args):
                pass

        cls.up_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ProgrammableHandler)
        cls.up_port = cls.up_server.server_address[1]
        cls.up_thread = threading.Thread(target=cls.up_server.serve_forever, daemon=True)
        cls.up_thread.start()

        # Ephemeral HlsProxy targeting our mock upstream
        cls.base_url = f"http://127.0.0.1:{cls.up_port}"
        cls.live_url = f"{cls.base_url}/live.m3u8"
        proxy_cls = make_hls_proxy(cls.live_url, {}, tv="127.0.0.1")
        cls.proxy_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), proxy_cls)
        cls.proxy_port = cls.proxy_server.server_address[1]
        cls.proxy_thread = threading.Thread(target=cls.proxy_server.serve_forever, daemon=True)
        cls.proxy_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.proxy_server.shutdown()
        cls.proxy_server.server_close()
        cls.up_server.shutdown()
        cls.up_server.server_close()

    def setUp(self):
        # Clear PROXY_ERR_FILE before each test
        if os.path.exists(PROXY_ERR_FILE):
            try:
                os.unlink(PROXY_ERR_FILE)
            except OSError:
                pass

    def tearDown(self):
        if os.path.exists(PROXY_ERR_FILE):
            try:
                os.unlink(PROXY_ERR_FILE)
            except OSError:
                pass

    def test_upstream_404_on_segment_propagates(self):
        """When an upstream segment is gone (404), proxy returns 404 without writing PROXY_ERR_FILE."""
        seg_url = f"{self.base_url}/missing_seg.ts"
        # Register 404 on upstream
        self.__class__.routes["/missing_seg.ts"] = (404, {}, b"Not found")

        proxy_req_url = f"http://127.0.0.1:{self.proxy_port}/p?u={seg_url}"
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(proxy_req_url, timeout=5)

        try:
            self.assertEqual(ctx.exception.code, 404)
        finally:
            ctx.exception.close()

        # Per-segment errors must NOT trigger PROXY_ERR_FILE (they are transient)
        self.assertFalse(os.path.exists(PROXY_ERR_FILE))

    def test_upstream_403_on_master_playlist_sets_perror(self):
        """When the main /live.m3u8 playlist returns 403 (expired token), PROXY_ERR_FILE is written."""
        # Upstream returns 403 on live playlist
        self.__class__.routes["/live.m3u8"] = (403, {}, b"Signature Expired")

        proxy_req_url = f"http://127.0.0.1:{self.proxy_port}/live.m3u8"
        with patch("helper.streaming_lan_cast.servers.hls_proxy.time.sleep", lambda s: None):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(proxy_req_url, timeout=5)

        try:
            self.assertEqual(ctx.exception.code, 403)
        finally:
            ctx.exception.close()

        # Master playlist failure must set PROXY_ERR_FILE diagnostic for control server /status
        self.assertTrue(os.path.exists(PROXY_ERR_FILE))
        with open(PROXY_ERR_FILE, encoding="utf-8") as ef:
            data = json.load(ef)
        self.assertEqual(data.get("code"), 403)
        self.assertGreater(data.get("ts", 0), 0)

    def test_upstream_connection_failure_returns_502(self):
        """When upstream URL cannot be connected to (dead host), proxy returns HTTP 502 Bad Gateway."""
        # Port 1 is reserved and closed on loopback
        dead_url = "http://127.0.0.1:1/nonexistent.ts"
        proxy_req_url = f"http://127.0.0.1:{self.proxy_port}/p?u={dead_url}"

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(proxy_req_url, timeout=5)

        try:
            self.assertEqual(ctx.exception.code, 502)
        finally:
            ctx.exception.close()
        ctx.exception.close()

    def test_upstream_image_header_dewrapping(self):
        """When upstream prepends a 1x1 PNG header before MPEG-TS, proxy strips header and serves video/mp2t."""
        png_head = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00"
            b"\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        ts_body = b"\x47" + (b"\x11" * 187) + b"\x47" + (b"\x22" * 187) + b"\x47" + (b"\x33" * 187)
        wrapped_content = png_head + ts_body

        self.__class__.routes["/wrapped_seg.ts"] = (
            200,
            {"Content-Type": "image/png", "Content-Length": str(len(wrapped_content))},
            wrapped_content,
        )

        seg_url = f"{self.base_url}/wrapped_seg.ts"
        proxy_req_url = f"http://127.0.0.1:{self.proxy_port}/p?u={seg_url}"

        with urllib.request.urlopen(proxy_req_url, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "video/mp2t")
            body = resp.read()
            self.assertEqual(body, ts_body)
            self.assertFalse(body.startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
