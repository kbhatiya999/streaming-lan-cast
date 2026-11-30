"""Tests for cast failure logging, state persistence, and direct retry mechanisms."""

import json
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.control.server import serve_control
from helper.streaming_lan_cast.core.session_record import (
    load_failed_cast,
    load_last_cast,
    save_failed_cast,
    save_last_cast,
)


class TestFailedCastLoggingAndRetry(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.last_cast_file = os.path.join(self.tmp_dir, "last_cast.json")
        self.failed_cast_file = os.path.join(self.tmp_dir, "failed_cast.json")
        self.patch_last = patch("helper.streaming_lan_cast.core.session_record.LAST_CAST_FILE", self.last_cast_file)
        self.patch_failed = patch("helper.streaming_lan_cast.core.session_record.FAILED_CAST_FILE", self.failed_cast_file)
        self.patch_last.start()
        self.patch_failed.start()

    def tearDown(self):
        self.patch_last.stop()
        self.patch_failed.stop()
        for f in (self.last_cast_file, self.failed_cast_file):
            if os.path.exists(f):
                try:
                    os.remove(f)
                except OSError:
                    pass
        try:
            os.rmdir(self.tmp_dir)
        except OSError:
            pass

    def test_save_and_load_last_cast(self):
        sample = {
            "time": time.time(),
            "url": "https://example.com/watch?v=123",
            "device": "192.168.1.23",
            "name": "Oculus Quest2_4XVR",
            "title": "Sample VR Video",
            "quality": "best",
            "media": "https://cdn.example.com/video.mp4",
            "strategy": "seekable-file",
            "profile": "quest2",
            "headers": {"User-Agent": "Mozilla/5.0", "Referer": "https://example.com"},
            "items": [{"title": "Part 1", "url": "https://example.com/1"}],
        }
        save_last_cast(sample)
        loaded = load_last_cast()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["url"], sample["url"])
        self.assertEqual(loaded["device"], sample["device"])
        self.assertEqual(loaded["headers"], sample["headers"])
        self.assertEqual(len(loaded["items"]), 1)

    def test_save_and_load_failed_cast(self):
        sample = {
            "time": time.time(),
            "url": "https://example.com/failed",
            "device": "192.168.1.23",
            "title": "Failed Stream",
            "media": "https://cdn.example.com/unsupported.m3u8",
        }
        save_failed_cast(sample, reason="hls-fmp4-rejected", error="4XVR demuxer stalled on fMP4")
        loaded = load_failed_cast()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["status"], "failed")
        self.assertEqual(loaded["reason"], "hls-fmp4-rejected")
        self.assertEqual(loaded["error"], "4XVR demuxer stalled on fMP4")
        self.assertIn("failed_at_iso", loaded)
        self.assertIn("test-cast.py --last-failed", loaded["reproduce_cmd"])

    def _get_server_handler_class(self):
        handler_cls = None

        def fake_server_init(addr, handler):
            nonlocal handler_cls
            handler_cls = handler
            server = MagicMock()
            server.__enter__.return_value = server
            server.serve_forever.side_effect = lambda: None
            return server

        with patch("helper.streaming_lan_cast.control.server.ThreadingHTTPServer", side_effect=fake_server_init), \
             patch("signal.signal"), \
             patch("threading.current_thread", return_value=MagicMock()), \
             patch("threading.Thread"), \
             patch("helper.streaming_lan_cast.control.server.AppLifecycle.bootstrap"), \
             patch("helper.streaming_lan_cast.control.server.load_or_create_token", return_value="test_token"), \
             patch("helper.streaming_lan_cast.control.server.load_cast_state", return_value={}), \
             patch("helper.streaming_lan_cast.control.server.log"):
            serve_control(port=0)

        return handler_cls

    def test_cast_rejection_records_failed_cast(self):
        handler_cls = self._get_server_handler_class()
        self.assertIsNotNone(handler_cls)

        handler = MagicMock()
        json_output = []
        handler._json = lambda obj, code=200: json_output.append((code, obj))

        with patch("helper.streaming_lan_cast.control.server.save_failed_cast") as mock_save_failed:
            handler_cls._cast(handler, {"url": ["not-a-valid-url"], "device": ["192.168.1.23"]})
            self.assertEqual(len(json_output), 1)
            code, resp = json_output[0]
            self.assertFalse(resp.get("ok"))
            self.assertIn("invalid URL", resp.get("error"))
            mock_save_failed.assert_called_once()
            self.assertEqual(mock_save_failed.call_args[1].get("reason"), "invalid-url")

    def test_retry_cast_reinvokes_cast_with_stored_params(self):
        handler_cls = self._get_server_handler_class()
        self.assertIsNotNone(handler_cls)

        handler = MagicMock()
        handler._cast = MagicMock()
        handler._json = MagicMock()

        stored_mock = {
            "url": "https://example.com/test",
            "device": "192.168.1.23",
            "name": "Oculus Quest2",
            "title": "Retry Test Video",
            "quality": "best",
            "media": "https://cdn.example.com/video.mp4",
            "strategy": "seekable-file",
            "profile": "quest2",
            "headers": {"Referer": "https://example.com"},
            "items": [{"title": "Track 1", "url": "https://example.com/t1"}],
        }

        with patch("helper.streaming_lan_cast.control.server.load_failed_cast", return_value=stored_mock):
            handler_cls._retry_cast(handler, {})
            handler._cast.assert_called_once()
            called_q = handler._cast.call_args[0][0]
            self.assertEqual(called_q["url"], ["https://example.com/test"])
            self.assertEqual(called_q["device"], ["192.168.1.23"])
            self.assertEqual(called_q["media"], ["https://cdn.example.com/video.mp4"])
            self.assertIn("Track 1", called_q["items"][0])

    def test_cast_last_returns_stored_data(self):
        handler_cls = self._get_server_handler_class()
        self.assertIsNotNone(handler_cls)

        handler = MagicMock()
        json_output = []
        handler._json = lambda obj, code=200: json_output.append((code, obj))

        with patch("helper.streaming_lan_cast.control.server.load_last_cast", return_value={"url": "https://example.com/last"}), \
             patch("helper.streaming_lan_cast.control.server.load_failed_cast", return_value={"url": "https://example.com/failed", "reason": "timeout"}):
            handler_cls._cast_last(handler, {})
            self.assertEqual(len(json_output), 1)
            code, resp = json_output[0]
            self.assertTrue(resp.get("ok"))
            self.assertEqual(resp["last_cast"]["url"], "https://example.com/last")
            self.assertEqual(resp["failed_cast"]["reason"], "timeout")


if __name__ == "__main__":
    unittest.main()
