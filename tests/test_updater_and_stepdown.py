"""Tests for v0.6.0 features: self-updater engine, /settings, /update, and quality step-down."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.config import (
    HELPER_VERSION,
    PROXY_LINK_FILE,
)
from helper.streaming_lan_cast.control import updater
from helper.streaming_lan_cast.control.server import _lower_quality


class TestUpdaterAndStepDown(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="slc-test-update-")
        self._orig_token_dir = updater.TOKEN_DIR
        self._orig_settings_file = updater.SETTINGS_FILE
        self._orig_update_dir = updater.UPDATE_DIR
        self._orig_update_state = updater.UPDATE_STATE

        updater.TOKEN_DIR = self.test_dir
        updater.SETTINGS_FILE = os.path.join(self.test_dir, "settings.json")
        updater.UPDATE_DIR = os.path.join(self.test_dir, "update")
        updater.UPDATE_STATE = os.path.join(updater.UPDATE_DIR, "state.json")

    def tearDown(self):
        updater.TOKEN_DIR = self._orig_token_dir
        updater.SETTINGS_FILE = self._orig_settings_file
        updater.UPDATE_DIR = self._orig_update_dir
        updater.UPDATE_STATE = self._orig_update_state
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_version_is_0_6_0(self):
        self.assertEqual(HELPER_VERSION, "0.6.0")

    def test_auto_update_settings_round_trip(self):
        # Default is False
        self.assertFalse(updater.get_auto_update_setting())

        updater.set_auto_update_setting(True)
        self.assertTrue(updater.get_auto_update_setting())

        updater.set_auto_update_setting(False)
        self.assertFalse(updater.get_auto_update_setting())

    def test_update_state_summary(self):
        updater.set_auto_update_setting(False)
        st = updater.get_update_state()
        self.assertEqual(st["auto_update"], False)
        self.assertIn("latest", st)
        self.assertIn("min_ext", st)

    def test_lower_quality_from_ladder(self):
        # When ladder is present, step down from cur height
        snap = {
            "quality": "1080p",
            "ladder": {"1080": "https://cdn.example/1080.m3u8", "720": "https://cdn.example/720.m3u8", "480": "https://cdn.example/480.m3u8"},
            "url": "https://example.com/watch",
        }
        to_q, to_url, from_q = _lower_quality(snap)
        self.assertEqual(to_q, "720p")
        self.assertEqual(to_url, "https://cdn.example/720.m3u8")
        self.assertEqual(from_q, "1080p")

        # Step down from lowest quality in ladder gives ("", "", "480p")
        snap_lowest = {
            "quality": "480p",
            "ladder": {"1080": "https://cdn.example/1080.m3u8", "720": "https://cdn.example/720.m3u8", "480": "https://cdn.example/480.m3u8"},
            "url": "https://example.com/watch",
        }
        to_q, to_url, from_q = _lower_quality(snap_lowest)
        self.assertEqual(to_q, "")
        self.assertEqual(to_url, "")
        self.assertEqual(from_q, "480p")

    def test_lower_quality_fixed_media(self):
        # A fixed media url cannot step down
        snap = {
            "quality": "best",
            "media_url": "https://cdn.example/video.mp4",
            "url": "https://example.com/watch",
        }
        to_q, to_url, from_q = _lower_quality(snap)
        self.assertEqual(to_q, "")
        self.assertEqual(to_url, "")
        self.assertEqual(from_q, "best")


if __name__ == "__main__":
    unittest.main()
