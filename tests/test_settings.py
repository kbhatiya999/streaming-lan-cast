"""Unit tests for the typed AppSettings models, layered loader, and precedence resolution."""

from dataclasses import FrozenInstanceError
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from helper.streaming_lan_cast.config import (
    AppSettings,
    DeviceSettings,
    LoggingSettings,
    NetworkSettings,
    PlaybackSettings,
    coerce_bool,
    coerce_int,
    get_settings,
    load_settings,
    reload_settings,
)


class TestSettings(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="slc_settings_test_")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_default_settings(self):
        """Verifies clean factory defaults."""
        settings = load_settings(ini_path="/nonexistent/config.ini")
        self.assertEqual(settings.logging.level, "INFO")
        self.assertEqual(settings.logging.subsystems, {})
        self.assertEqual(settings.network.control_port, 9988)
        self.assertEqual(settings.network.proxy_port, 8088)
        self.assertEqual(settings.playback.default_quality, "best")
        self.assertEqual(settings.playback.live_edge, 2)
        self.assertFalse(settings.playback.low_latency)
        self.assertEqual(settings.device.h264_max_height, 1088)
        self.assertFalse(settings.device.force_hls)
        self.assertEqual(settings.helper_version, "0.5.17")

    def test_config_ini_parsing(self):
        """Verifies parsing all sections from config.ini."""
        ini_path = os.path.join(self.test_dir, "config.ini")
        with open(ini_path, "w", encoding="utf-8") as f:
            f.write("""[logging]
level = DEBUG
cast = DEBUG
pipeline = WARNING

[network]
control_port = 9999
proxy_port = 8888

[playback]
quality = 720p60
live_edge = 1
low_latency = true

[device]
profile = quest2
force_hls = true
h264_max_height = 2160
""")
        settings = load_settings(ini_path=ini_path)
        self.assertEqual(settings.logging.level, "DEBUG")
        self.assertEqual(settings.logging.subsystems.get("cast"), "DEBUG")
        self.assertEqual(settings.logging.subsystems.get("pipeline"), "WARNING")
        self.assertEqual(settings.network.control_port, 9999)
        self.assertEqual(settings.network.proxy_port, 8888)
        self.assertEqual(settings.playback.default_quality, "720p60")
        self.assertEqual(settings.playback.live_edge, 1)
        self.assertTrue(settings.playback.low_latency)
        self.assertEqual(settings.device.profile, "quest2")
        self.assertTrue(settings.device.force_hls)
        self.assertEqual(settings.device.h264_max_height, 2160)

    def test_env_var_precedence_over_ini(self):
        """Verifies environment variables override config.ini."""
        ini_path = os.path.join(self.test_dir, "config.ini")
        with open(ini_path, "w", encoding="utf-8") as f:
            f.write("""[network]
control_port = 9999
[logging]
level = DEBUG
""")
        with patch.dict(os.environ, {"SLC_CONTROL_PORT": "7777", "SLC_LOG_LEVEL": "WARNING"}):
            settings = load_settings(ini_path=ini_path)
            self.assertEqual(settings.network.control_port, 7777)
            self.assertEqual(settings.logging.level, "WARNING")

    def test_manual_overrides_precedence(self):
        """Verifies programmatic / CLI overrides override both env and ini."""
        ini_path = os.path.join(self.test_dir, "config.ini")
        with open(ini_path, "w", encoding="utf-8") as f:
            f.write("""[network]
control_port = 9999
""")
        with patch.dict(os.environ, {"SLC_CONTROL_PORT": "7777"}):
            settings = load_settings(
                ini_path=ini_path,
                overrides={"network.control_port": 6666},
            )
            self.assertEqual(settings.network.control_port, 6666)

    def test_immutability(self):
        """Verifies settings instances are frozen and cannot be mutated."""
        settings = load_settings()
        with self.assertRaises(FrozenInstanceError):
            settings.network.control_port = 1234  # type: ignore

    def test_type_coercion_helpers(self):
        """Verifies boolean and integer coercion."""
        self.assertTrue(coerce_bool("true"))
        self.assertTrue(coerce_bool("YES"))
        self.assertTrue(coerce_bool("1"))
        self.assertTrue(coerce_bool("on"))
        self.assertFalse(coerce_bool("false"))
        self.assertFalse(coerce_bool("0"))
        self.assertFalse(coerce_bool("off"))
        self.assertFalse(coerce_bool("invalid", default=False))
        self.assertTrue(coerce_bool("invalid", default=True))

        self.assertEqual(coerce_int("1234"), 1234)
        self.assertEqual(coerce_int("-5"), -5)
        self.assertEqual(coerce_int("bad", default=42), 42)


if __name__ == "__main__":
    unittest.main()
