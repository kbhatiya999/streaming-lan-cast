"""Tune on the picker screen: /options before a cast reads the captured stream, and /cast takes the
chosen strategy's params, or Auto over a saved preset (nosaved)."""

import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.core.source import Rendition, Source

S = "helper.streaming_lan_cast.control.server"


class TestPickerTune(unittest.TestCase):
    def _serve(self, td, extra):
        from helper.streaming_lan_cast.control.server import serve_control
        box = {}

        def fake_server_init(addr, handler):
            box["h"] = handler
            srv = MagicMock()
            srv.serve_forever.side_effect = lambda: None
            return srv

        patches = [
            patch(f"{S}.ThreadingHTTPServer", side_effect=fake_server_init),
            patch("helper.streaming_lan_cast.core.tuning.ATTEMPTS_FILE", os.path.join(td, "attempts.json")),
            patch("helper.streaming_lan_cast.core.tuning.TUNING_FILE", os.path.join(td, "tuning.json")),
            patch("signal.signal"),
            patch("threading.current_thread", return_value=MagicMock()),
            patch("threading.Thread"),
            patch(f"{S}.AppLifecycle.bootstrap"),
            patch(f"{S}.load_or_create_token", return_value="t"),
            patch(f"{S}.load_cast_state", return_value={}),
            patch(f"{S}.probe_stream", return_value={"status": "ok"}),
            patch("helper.streaming_lan_cast.resolvers.registry.ResolverRegistry.resolve", return_value=[]),
            patch("helper.streaming_lan_cast.core.session_record.SESSION_FILE", os.path.join(td, "session.json")),
            patch(f"{S}.log"),
        ] + extra
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        serve_control(port=9996)
        handler = MagicMock()
        out = []
        handler._json = lambda obj, code=200: out.append(obj)
        return box["h"], handler, out

    def test_options_before_cast_probes_captured_stream_with_its_headers(self):
        file_src = Source(url="https://cdn.example/Full_6K.mp4", protocol="file",
                          renditions=[Rendition(url="https://cdn.example/Full_6K.mp4", container="mp4")])
        probe = MagicMock(return_value=file_src)
        with tempfile.TemporaryDirectory() as td:
            cls, h, out = self._serve(td, [patch(f"{S}.probe_source", probe)])
            cls._options(h, {"url": ["https://site.example/v1"], "device": ["192.0.2.10"],
                             "media": ["https://cdn.example/Full_6K.mp4"],
                             "headers": [json.dumps({"Referer": "https://site.example/"})]})
        resp = out[-1]
        self.assertTrue(resp["ok"])
        args, _ = probe.call_args
        self.assertEqual(args[0], ["https://cdn.example/Full_6K.mp4"])
        self.assertEqual(args[1].get("Referer"), "https://site.example/")
        st = {s["id"]: s for s in resp["strategies"]}
        self.assertFalse(st.get("seekable-file", st.get("stitched-mp4"))["applies"])     # a file isn't an fMP4 playlist: shown before casting

    def test_cast_carries_chosen_params_and_nosaved_skips_preset(self):
        from helper.streaming_lan_cast.core.tuning import save_tuning_combo
        spawn = MagicMock()
        built = MagicMock(return_value=[])      # the worker's argv is built from these kwargs
        with tempfile.TemporaryDirectory() as td:
            # never reach a real renderer: no discovery, no SOAP
            cls, h, out = self._serve(td, [patch(f"{S}.spawn_proxy", spawn),
                                           patch(f"{S}.build_cast_args", built),
                                           patch(f"{S}.peek_device_by_host", return_value=None),
                                           patch(f"{S}._dlna_control_for", return_value=""),
                                           patch(f"{S}.create_player", return_value=MagicMock())])
            save_tuning_combo("site.example", "192.0.2.10", {"strategy": "stitched-mp4", "params": {}})
            base = {"url": ["https://site.example/v1"], "device": ["192.0.2.10"], "kind": ["dlna"],
                    "media": ["https://cdn.example/a.mp4"]}

            cls._cast(h, dict(base, nosaved=["1"]))
            kw = built.call_args.kwargs
            self.assertNotEqual(kw.get("strategy"), "stitched-mp4")
            self.assertEqual(kw.get("pinned_by"), "")

            cls._cast(h, dict(base, strategy=["hls-ts"], params=[json.dumps({"bogus": 1})]))
            self.assertIn("no parameter bogus", out[-1].get("error", ""))

            cls._cast(h, dict(base))                         # no choice: the saved preset still applies (migrated to seekable-file)
            self.assertEqual(built.call_args.kwargs.get("strategy"), "seekable-file")


    def test_recast_keeps_browser_headers_and_profile(self):
        """A Tune re-cast sends the CDN the same headers as the cast: 'Name=Value' values with ':' in
        them (Referer, Origin) stay whole and the User-Agent isn't dropped (eporner 404 on 2026-11-15)."""
        spawn = MagicMock()
        built = MagicMock(return_value=[])
        ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/142.0 Safari/537.36"
        hdrs = {"Referer": "https://site.example/v1", "Origin": "https://site.example", "User-Agent": ua}
        with tempfile.TemporaryDirectory() as td:
            cls, h, out = self._serve(td, [patch(f"{S}.spawn_proxy", spawn),
                                           patch(f"{S}.build_cast_args", built),
                                           patch(f"{S}.peek_device_by_host", return_value=None),
                                           patch(f"{S}._dlna_control_for", return_value=""),
                                           patch(f"{S}.create_player", return_value=MagicMock()),
                                           patch(f"{S}.probe_source", return_value=Source(
                                               url="https://cdn.example/a.mp4", protocol="file",
                                               renditions=[Rendition(url="https://cdn.example/a.mp4",
                                                                     container="mp4")]))])
            cls._cast(h, {"url": ["https://site.example/v1"], "device": ["192.0.2.10"], "kind": ["dlna"],
                          "media": ["https://cdn.example/a.mp4"], "headers": [json.dumps(hdrs)],
                          "profile": ["quest"]})
            self.assertTrue(out[-1].get("ok"), out[-1])
            cast_headers = spawn.call_args.kwargs["headers"]
            cast_profile = built.call_args.kwargs.get("profile", "")
            cls._tune(h, {}, json.dumps({"url": "https://site.example/v1", "device": "192.0.2.10"}))
            self.assertTrue(out[-1].get("ok"), out[-1])
        self.assertEqual(sorted(spawn.call_args.kwargs["headers"]), sorted(cast_headers))
        self.assertIn(f"User-Agent={ua}", spawn.call_args.kwargs["headers"])
        self.assertIn("Referer=https://site.example/v1", spawn.call_args.kwargs["headers"])
        self.assertEqual(built.call_args.kwargs.get("profile", ""), cast_profile)

if __name__ == "__main__":
    unittest.main()
