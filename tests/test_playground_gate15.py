"""Hermetic tests for Playground Gate 1.5.

Covers:
- cURL parser (Chrome bash, Chrome cmd, Firefox, -b cookies, quoted ; and =)
- wait() DLNA classification (playing on advance >=10s, stalled on 0:00 for 45s, failed on early STOPPED)
- DLNA worker drift guard
- x-hls-to-ts experiment (accepts, auto=False, and ffmpeg command builder)
"""

import json
import os
import shutil
import tempfile
import unittest

from playground.curl_import import parse_curl
from playground.experiments.x_hls_to_ts import XHlsToTs, ffmpeg_cmd
from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.media.probe import Source, Rendition
from helper.streaming_lan_cast.strategies import REGISTRY, select


class TestCurlParser(unittest.TestCase):
    def test_chrome_bash_curl(self):
        cmd = (
            "curl 'https://cdn.example.com/hls/master.m3u8?token=secret123' \\\n"
            "  -H 'accept: */*' \\\n"
            "  -H 'user-agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)' \\\n"
            "  -H 'referer: https://example.com/watch' \\\n"
            "  --compressed"
        )
        res = parse_curl(cmd)
        self.assertEqual(res["url"], "https://cdn.example.com/hls/master.m3u8?token=secret123")
        self.assertEqual(res["headers"].get("accept"), "*/*")
        self.assertEqual(res["headers"].get("user-agent"), "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)")
        self.assertEqual(res["headers"].get("referer"), "https://example.com/watch")

    def test_chrome_cmd_curl(self):
        cmd = (
            'curl ^"https://cdn.example.com/hls/master.m3u8?token=secret123^&sig=abc^" ^\r\n'
            '  -H ^"accept: */*^" ^\r\n'
            '  -H ^"user-agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64)^" ^\r\n'
            '  -H ^"referer: https://example.com/^" ^\r\n'
            '  --compressed'
        )
        res = parse_curl(cmd)
        self.assertEqual(res["url"], "https://cdn.example.com/hls/master.m3u8?token=secret123&sig=abc")
        self.assertEqual(res["headers"].get("accept"), "*/*")
        self.assertEqual(res["headers"].get("user-agent"), "Mozilla/5.0 (Windows NT 10.0; Win64; x64)")
        self.assertEqual(res["headers"].get("referer"), "https://example.com/")

    def test_firefox_curl(self):
        cmd = (
            'curl "https://example.com/live/playlist.m3u8" '
            "-H 'User-Agent: Mozilla/5.0 (X11; Linux x86_64; rv:109.0) Gecko/20100101 Firefox/119.0' "
            "-H 'Accept: */*' "
            "-H 'Accept-Language: en-US,en;q=0.5' "
            "-e 'https://example.com/'"
        )
        res = parse_curl(cmd)
        self.assertEqual(res["url"], "https://example.com/live/playlist.m3u8")
        self.assertEqual(res["headers"].get("User-Agent"), "Mozilla/5.0 (X11; Linux x86_64; rv:109.0) Gecko/20100101 Firefox/119.0")
        self.assertEqual(res["headers"].get("Referer"), "https://example.com/")

    def test_cookie_flags(self):
        cmd = "curl 'https://example.com/api' -b 'session_id=xyz789; token=def456' -A 'CustomApp/1.0'"
        res = parse_curl(cmd)
        self.assertEqual(res["url"], "https://example.com/api")
        self.assertEqual(res["headers"].get("Cookie"), "session_id=xyz789; token=def456")
        self.assertEqual(res["headers"].get("User-Agent"), "CustomApp/1.0")

    def test_quoted_headers_with_semicolon_and_equals(self):
        cmd = (
            'curl "https://example.com/post" '
            '-H "Content-Type: application/x-www-form-urlencoded; charset=UTF-8; boundary=----WebKitFormBoundary" '
            '-H "Cookie: auth_id=12345; prefs=lang=en; dark=true" '
            '-H "X-Custom-Data: val=42; foo=bar"'
        )
        res = parse_curl(cmd)
        self.assertEqual(res["headers"].get("Content-Type"), "application/x-www-form-urlencoded; charset=UTF-8; boundary=----WebKitFormBoundary")
        self.assertEqual(res["headers"].get("Cookie"), "auth_id=12345; prefs=lang=en; dark=true")
        self.assertEqual(res["headers"].get("X-Custom-Data"), "val=42; foo=bar")


class TestWaitDlnaClassification(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="slc-wait-dlna-")
        import playground.core as core
        self.orig_results = core.RESULTS_DIR
        core.RESULTS_DIR = self.test_dir

    def tearDown(self):
        import playground.core as core
        core.RESULTS_DIR = self.orig_results
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_wait_dlna_advance_reaches_playing(self):
        import playground.core as core
        run_id = "run_test_advance"
        run_dir = os.path.join(self.test_dir, run_id)
        os.makedirs(run_dir, exist_ok=True)
        events_path = os.path.join(run_dir, "events.jsonl")

        with open(events_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "telemetry", "ts": 100.0, "state": "PLAYING", "t": 0.0, "bytes_served": 1000}) + "\n")
            f.write(json.dumps({"type": "telemetry", "ts": 102.0, "state": "PLAYING", "t": 4.0, "bytes_served": 5000}) + "\n")
            f.write(json.dumps({"type": "telemetry", "ts": 112.0, "state": "PLAYING", "t": 14.5, "bytes_served": 15000}) + "\n")

        res = core.wait(run_id, until="playing", min_advance=10.0, timeout=1.0)
        self.assertEqual(res["state"], "playing")
        self.assertEqual(res["outcome"]["result"], "playing")
        self.assertGreaterEqual(res["outcome"]["metrics"]["t_advance"], 10.0)

    def test_wait_dlna_stalled_on_zero_position_45s(self):
        import playground.core as core
        run_id = "run_test_stalled"
        run_dir = os.path.join(self.test_dir, run_id)
        os.makedirs(run_dir, exist_ok=True)
        events_path = os.path.join(run_dir, "events.jsonl")

        with open(events_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "telemetry", "ts": 100.0, "state": "PLAYING", "t": 0.0, "bytes_served": 4590432}) + "\n")
            f.write(json.dumps({"type": "telemetry", "ts": 146.0, "state": "PLAYING", "t": 0.0, "bytes_served": 4590432}) + "\n")

        res = core.wait(run_id, until="stalled", timeout=1.0)
        self.assertEqual(res["state"], "stalled")
        self.assertEqual(res["outcome"]["result"], "stalled")
        self.assertIn("renderer PLAYING, position 0:00 for 46s, 4590432 bytes served", res["outcome"]["evidence"])

    def test_wait_dlna_failed_on_early_stopped(self):
        import playground.core as core
        run_id = "run_test_early_stop"
        run_dir = os.path.join(self.test_dir, run_id)
        os.makedirs(run_dir, exist_ok=True)
        events_path = os.path.join(run_dir, "events.jsonl")

        with open(events_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "telemetry", "ts": 100.0, "state": "TRANSITIONING", "t": 0.0, "bytes_served": 500}) + "\n")
            f.write(json.dumps({"type": "telemetry", "ts": 102.0, "state": "STOPPED", "t": 0.0, "bytes_served": 500}) + "\n")

        res = core.wait(run_id, until="failed", timeout=1.0)
        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["outcome"]["result"], "failed")
        self.assertIn("STOPPED", res["outcome"]["evidence"])


class TestDlnaDriftGuard(unittest.TestCase):
    def test_worker_imports_and_calls_dlna_paths(self):
        worker_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "playground", "worker.py")
        self.assertTrue(os.path.exists(worker_path))

        with open(worker_path, "r", encoding="utf-8") as f:
            content = f.read()

        # Must import DlnaDriver and _dlna_control_for from helper
        self.assertIn("from helper.streaming_lan_cast.drivers.dlna import", content)
        self.assertIn("DlnaDriver", content)
        self.assertIn("_dlna_control_for", content)

        # Must instantiate DlnaDriver
        self.assertIn("DlnaDriver(args.tv, control_url=control_url)", content)

        # Must call run_player_session with is_cast=False for DLNA
        self.assertIn("run_player_session(args, driver, session, is_cast=False)", content)


class TestXHlsToTs(unittest.TestCase):
    def test_accepts_logic(self):
        strat = XHlsToTs()
        self.assertFalse(strat.auto, "x-hls-to-ts must be pin-only (auto=False)")

        # HLS on DLNA -> True
        hls_src = Source(url="http://example.com/live.m3u8", protocol="hls")
        caps_dlna = DeviceCaps(transport="dlna")
        ok, why = strat.accepts(hls_src, caps_dlna)
        self.assertTrue(ok)
        self.assertIn("HLS copied into one TS stream", why)

        # Progressive file on DLNA -> False
        file_src = Source(url="http://example.com/video.mp4", protocol="file")
        ok_file, why_file = strat.accepts(file_src, caps_dlna)
        self.assertFalse(ok_file)
        self.assertIn("file", why_file)

        # HLS on Cast -> False
        caps_cast = DeviceCaps(transport="cast")
        ok_cast, why_cast = strat.accepts(hls_src, caps_cast)
        self.assertFalse(ok_cast)
        self.assertIn("not dlna", why_cast)

    def test_never_in_auto_plan(self):
        strat = XHlsToTs()
        hls_src = Source(
            url="http://example.com/live.m3u8",
            protocol="hls",
            renditions=[Rendition(url="http://example.com/live.m3u8", id="720p", height=720, vcodec="avc", acodec="aac", container="ts")],
        )
        caps_dlna = DeviceCaps(transport="dlna", can_hls=True, hls_vod=True)

        # Ensure strat is in registry
        if strat not in REGISTRY:
            REGISTRY.insert(0, strat)

        # Call select() with pin="" (auto mode)
        cands = select(hls_src, caps_dlna, pin="")
        cand_ids = [s.id for s, _, _ in cands]
        self.assertNotIn("x-hls-to-ts", cand_ids, "x-hls-to-ts must never be auto-picked")

    def test_ffmpeg_command_builder(self):
        cmd = ffmpeg_cmd("ffmpeg", "http://127.0.0.1:18200/live.m3u8", start_at=0.0)

        # Check critical flags are present
        self.assertIn("-allowed_extensions", cmd)
        self.assertIn("ALL", cmd)
        self.assertIn("-allowed_segment_extensions", cmd)
        self.assertIn("-extension_picky", cmd)
        self.assertIn("0", cmd)
        self.assertIn("http://127.0.0.1:18200/live.m3u8", cmd)
        self.assertIn("-map", cmd)
        self.assertIn("0:v:0", cmd)
        self.assertIn("-c", cmd)
        self.assertIn("copy", cmd)
        self.assertIn("-f", cmd)
        self.assertIn("mpegts", cmd)
        self.assertIn("pipe:1", cmd)

        # Headers must NEVER appear in ffmpeg argv
        for arg in cmd:
            self.assertFalse(arg.lower().startswith("-headers"), "headers must not appear in ffmpeg argv")
            self.assertFalse("authorization" in arg.lower())
            self.assertFalse("cookie" in arg.lower())

    def test_x_hls_to_ts_start_creates_valid_session(self):
        """Calling start() on XHlsToTs must instantiate MediaSession without TypeError."""
        import argparse
        from helper.streaming_lan_cast.strategies.base import StrategyContext

        strat = XHlsToTs()
        ctx = StrategyContext(
            args=argparse.Namespace(port=0, start_at=-1),
            ip="127.0.0.1",
            caps=DeviceCaps(transport="dlna"),
            tv="",
            hmap={},
            cleanups=[],
            src=Source(url="http://127.0.0.1:18200/live.m3u8", protocol="hls"),
            target="http://127.0.0.1:18200/live.m3u8",
            title="Test Stream",
        )
        session = strat.start(ctx)
        self.assertIsNotNone(session)
        self.assertEqual(session.strategy, "x-hls-to-ts")
        self.assertEqual(session.mime_type, "video/mp2t")
        self.assertIn("127.0.0.1", session.local_url)
        # Verify clean teardown of both servers
        session.cleanup()

    def test_raw_dlna_session_creation(self):
        """Building raw DLNA session in worker must instantiate MediaSession without TypeError."""
        from helper.streaming_lan_cast.core.session import MediaSession
        from helper.streaming_lan_cast.drivers.dlna import didl_vod

        raw_url = "http://127.0.0.1:18200/video.mp4"
        raw_mime = "video/mp4"
        raw_didl = didl_vod(raw_url, "Raw DLNA", raw_mime)

        session = MediaSession(
            local_url=raw_url,
            mime_type=raw_mime,
            meta=raw_didl,
            is_vod=True,
            strategy="raw-dlna",
            cleanups=[],
            title="Raw DLNA",
        )
        self.assertEqual(session.local_url, raw_url)
        self.assertEqual(session.mime_type, raw_mime)
        self.assertEqual(session.strategy, "raw-dlna")
        self.assertTrue(session.is_vod)


if __name__ == "__main__":
    unittest.main()
