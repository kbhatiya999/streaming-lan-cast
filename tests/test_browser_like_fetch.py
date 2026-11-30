"""Fetches must look like the owner's browser: no page fetch by us when the browser found the stream,
and media requests carry the browser's fingerprint and headers."""

import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.core.source import Rendition, Source
from helper.streaming_lan_cast.servers import browser_session as B

S = "helper.streaming_lan_cast.control.server"


class TestBrowserSession(unittest.TestCase):
    def test_target_follows_the_browser(self):
        self.assertEqual(B._target({"User-Agent": "Mozilla/5.0 (Macintosh) AppleWebKit Chrome/142.0 Safari/537.36"}), "chrome")
        self.assertEqual(B._target({"user-agent": "Mozilla/5.0 (Macintosh; rv:144.0) Gecko/20100101 Firefox/144.0"}), "firefox")
        self.assertEqual(B._target({"User-Agent": "Mozilla/5.0 (Macintosh) AppleWebKit Version/18.0 Safari/605.1.15"}), "safari")
        self.assertEqual(B._target({}), "chrome")

    def test_browser_headers_kept_transport_and_placeholder_dropped(self):
        fake = MagicMock()
        cr = MagicMock()
        cr.Session.return_value = fake
        sess = B._BrowserSession(cr)
        sess.get("https://cdn.example/v.mp4", headers={
            "User-Agent": "Mozilla/5.0", "Cookie": "a=1", "Referer": "https://site.example/",
            "Accept-Encoding": "gzip", "Host": "x", "sec-ch-ua": '"Chromium";v="142"'}, stream=True, timeout=5)
        _, kw = fake.get.call_args
        self.assertEqual(kw["impersonate"], "chrome")
        self.assertEqual(kw["headers"], {"Cookie": "a=1", "Referer": "https://site.example/",
                                         "sec-ch-ua": '"Chromium";v="142"'})


class TestCastNeverFetchesThePage(unittest.TestCase):
    def test_sniffed_media_is_probed_and_the_page_is_not_resolved(self):
        from helper.streaming_lan_cast.control.server import serve_control
        box = {}

        def fake_server_init(addr, handler):
            box["h"] = handler
            srv = MagicMock()
            srv.serve_forever.side_effect = lambda: None
            return srv

        file_src = Source(url="https://cdn.example/Full_6K.mp4", protocol="file",
                          renditions=[Rendition(url="https://cdn.example/Full_6K.mp4", container="mp4")])
        resolve = MagicMock(return_value=[])
        probe = MagicMock(return_value=file_src)
        with tempfile.TemporaryDirectory() as td:
            patches = [
                patch(f"{S}.ThreadingHTTPServer", side_effect=fake_server_init),
                patch("helper.streaming_lan_cast.core.tuning.ATTEMPTS_FILE", os.path.join(td, "a.json")),
                patch("helper.streaming_lan_cast.core.tuning.TUNING_FILE", os.path.join(td, "t.json")),
                patch("signal.signal"), patch("threading.current_thread", return_value=MagicMock()),
                patch("threading.Thread"), patch(f"{S}.AppLifecycle.bootstrap"),
                patch(f"{S}.load_or_create_token", return_value="t"), patch(f"{S}.load_cast_state", return_value={}),
                patch(f"{S}.probe_stream", return_value={"status": "ok"}),
                patch("helper.streaming_lan_cast.resolvers.registry.ResolverRegistry.resolve", resolve),
                patch(f"{S}.probe_source", probe),
                patch(f"{S}.spawn_proxy"), patch(f"{S}.build_cast_args", MagicMock(return_value=[])),
                patch(f"{S}.peek_device_by_host", return_value=None),
                patch(f"{S}._dlna_control_for", return_value=""),
                patch(f"{S}.create_player", return_value=MagicMock()),
                patch("helper.streaming_lan_cast.core.session_record.SESSION_FILE", os.path.join(td, "s.json")),
                patch(f"{S}.log"),
            ]
            for p in patches:
                p.start()
                self.addCleanup(p.stop)
            serve_control(port=9995)
            h = MagicMock()
            out = []
            h._json = lambda obj, code=200: out.append(obj)
            box["h"]._cast(h, {"url": ["https://site.example/v1"], "device": ["192.0.2.10"], "kind": ["dlna"],
                               "media": ["https://cdn.example/Full_6K.mp4"],
                               "headers": [json.dumps({"Referer": "https://site.example/"})]})
        resolve.assert_not_called()                     # the page is never fetched by us
        self.assertEqual(probe.call_args[0][0], ["https://cdn.example/Full_6K.mp4"])
        self.assertTrue(out[-1].get("ok"), out[-1])


if __name__ == "__main__":
    unittest.main()
