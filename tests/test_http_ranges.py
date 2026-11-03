"""Unit tests for HTTP Range requests (RFC 7233 byte-range slicing, 206 Partial Content, 416 Unsatisfiable).

Covers playback compatibility requirements for DLNA players and VR headsets (e.g. Oculus Quest 4XVR)
that read media segments in byte-range slices.
"""

import http.server
import threading
import unittest
import urllib.error
import urllib.request

from helper.streaming_lan_cast.servers.hls_proxy import align_to_request, make_hls_proxy


class TestHttpRanges(unittest.TestCase):
    """Verifies byte-range alignment algorithms and real HTTP 206/416 proxy slicing."""

    def test_align_to_request_no_range(self):
        """When client specifies no Range header, upstream status and headers are passed through."""
        status, crange, clen, skip = align_to_request("", 200, {"Content-Length": "1000"})
        self.assertEqual(status, 200)
        self.assertIsNone(crange)
        self.assertEqual(clen, "1000")
        self.assertEqual(skip, 0)

    def test_align_to_request_upstream_full_200_fallback(self):
        """When client asks for bytes=200- but upstream returns 200 from byte 0, aligns to 206 and computes skip."""
        status, crange, clen, skip = align_to_request(
            "bytes=200-",
            200,
            {"Content-Length": "1000"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(crange, "bytes 200-999/1000")
        self.assertEqual(clen, "800")
        self.assertEqual(skip, 200)

    def test_align_to_request_upstream_earlier_range(self):
        """When client asks for bytes=500- but upstream started at 0, aligns to 206 and computes skip."""
        status, crange, clen, skip = align_to_request(
            "bytes=500-",
            206,
            {"Content-Range": "bytes 0-999/1000", "Content-Length": "1000"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(crange, "bytes 500-999/1000")
        self.assertEqual(clen, "500")
        self.assertEqual(skip, 500)

    def test_align_to_request_upstream_exact_range(self):
        """When upstream honors exact range requested, skip is 0."""
        status, crange, clen, skip = align_to_request(
            "bytes=500-",
            206,
            {"Content-Range": "bytes 500-999/1000", "Content-Length": "500"},
        )
        self.assertEqual(status, 206)
        self.assertEqual(crange, "bytes 500-999/1000")
        self.assertEqual(skip, 0)


class TestHttpProxyRangeServing(unittest.TestCase):
    """End-to-end loopback HTTP range tests against the HLS proxy segment slice engine."""

    @classmethod
    def setUpClass(cls):
        # 1. Start a local mock upstream server serving a 1000-byte test segment
        cls.sample_data = bytes(i % 256 for i in range(1000))

        class MockUpstreamHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Content-Length", str(len(cls.sample_data)))
                self.end_headers()
                self.wfile.write(cls.sample_data)

            def log_message(self, *args):
                pass

        cls.up_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockUpstreamHandler)
        cls.up_port = cls.up_server.server_address[1]
        cls.up_thread = threading.Thread(target=cls.up_server.serve_forever, daemon=True)
        cls.up_thread.start()

        # 2. Start HlsProxy targeting the mock upstream
        cls.upstream_url = f"http://127.0.0.1:{cls.up_port}/segment01.ts"
        proxy_cls = make_hls_proxy(cls.upstream_url, {}, tv="127.0.0.1")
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

    def test_unranged_full_segment(self):
        """A player requesting the segment without Range headers receives HTTP 200 with Accept-Ranges."""
        url = f"http://127.0.0.1:{self.proxy_port}/p?u={self.upstream_url}"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
            self.assertEqual(resp.headers.get("Content-Length"), "1000")
            body = resp.read()
            self.assertEqual(len(body), 1000)
            self.assertEqual(body, self.sample_data)

    def test_range_explicit_slice(self):
        """A player (like 4XVR) requesting bytes=100-299 receives 206 with exactly 200 bytes."""
        url = f"http://127.0.0.1:{self.proxy_port}/p?u={self.upstream_url}"
        req = urllib.request.Request(url, headers={"Range": "bytes=100-299"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 206)
            self.assertEqual(resp.headers.get("Content-Range"), "bytes 100-299/1000")
            self.assertEqual(resp.headers.get("Content-Length"), "200")
            self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
            body = resp.read()
            self.assertEqual(len(body), 200)
            self.assertEqual(body, self.sample_data[100:300])

    def test_range_open_ended(self):
        """A player requesting bytes=800- receives bytes 800 through 999."""
        url = f"http://127.0.0.1:{self.proxy_port}/p?u={self.upstream_url}"
        req = urllib.request.Request(url, headers={"Range": "bytes=800-"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 206)
            self.assertEqual(resp.headers.get("Content-Range"), "bytes 800-999/1000")
            self.assertEqual(resp.headers.get("Content-Length"), "200")
            body = resp.read()
            self.assertEqual(len(body), 200)
            self.assertEqual(body, self.sample_data[800:1000])

    def test_range_suffix(self):
        """A player requesting bytes=-150 receives the last 150 bytes of the segment."""
        url = f"http://127.0.0.1:{self.proxy_port}/p?u={self.upstream_url}"
        req = urllib.request.Request(url, headers={"Range": "bytes=-150"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 206)
            self.assertEqual(resp.headers.get("Content-Range"), "bytes 850-999/1000")
            self.assertEqual(resp.headers.get("Content-Length"), "150")
            body = resp.read()
            self.assertEqual(len(body), 150)
            self.assertEqual(body, self.sample_data[850:1000])

    def test_range_out_of_bounds_416(self):
        """Requesting an offset beyond file boundary returns HTTP 416 with Content-Range bytes */n."""
        url = f"http://127.0.0.1:{self.proxy_port}/p?u={self.upstream_url}"
        req = urllib.request.Request(url, headers={"Range": "bytes=1200-1500"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 416)
        self.assertEqual(ctx.exception.headers.get("Content-Range"), "bytes */1000")
        self.assertEqual(ctx.exception.headers.get("Content-Length"), "0")
        ctx.exception.read()
        ctx.exception.close()

    def test_range_inverted_416(self):
        """Requesting start > end returns HTTP 416."""
        url = f"http://127.0.0.1:{self.proxy_port}/p?u={self.upstream_url}"
        req = urllib.request.Request(url, headers={"Range": "bytes=500-400"})
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 416)
        ctx.exception.read()
        ctx.exception.close()


if __name__ == "__main__":
    unittest.main()
