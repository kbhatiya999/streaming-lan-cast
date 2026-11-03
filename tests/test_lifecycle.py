"""Unit tests for Application Lifecycle, config.ini auto-generation, and bootstrap coordination."""

import configparser
import os
import stat
import sys
import tempfile
import unittest

from helper.streaming_lan_cast.core.lifecycle import (
    AppLifecycle,
    ensure_app_dirs,
    ensure_auth_token,
    generate_default_config_file,
    rotate_logs_on_version_update,
)


class TestAppLifecycle(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = self.temp_dir.name
        self.token_dir = os.path.join(self.base_dir, ".streaming-lan-cast")
        self.log_dir = os.path.join(self.token_dir, "logs")
        self.config_path = os.path.join(self.token_dir, "config.ini")
        self.token_path = os.path.join(self.token_dir, "token")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_generate_default_config_file_creates_valid_ini(self):
        """Verifies that config.ini is created with all 4 standard sections and documented defaults."""
        self.assertFalse(os.path.exists(self.config_path))
        created = generate_default_config_file(self.config_path)
        self.assertTrue(created)
        self.assertTrue(os.path.exists(self.config_path))

        # Check permissions on POSIX
        if sys.platform != "win32":
            mode = os.stat(self.config_path).st_mode & 0o777
            self.assertEqual(mode, 0o600)

        # Parse and verify all sections and options
        cp = configparser.ConfigParser()
        cp.read(self.config_path, encoding="utf-8")

        self.assertTrue(cp.has_section("logging"))
        self.assertEqual(cp.get("logging", "level"), "INFO")
        self.assertEqual(cp.get("logging", "console"), "true")
        self.assertEqual(cp.get("logging", "max_bytes"), "10485760")
        self.assertEqual(cp.get("logging", "backup_count"), "1")

        self.assertTrue(cp.has_section("network"))
        self.assertEqual(cp.getint("network", "control_port"), 9988)
        self.assertEqual(cp.getint("network", "proxy_port"), 8088)
        self.assertEqual(cp.getint("network", "dmr_port"), 9197)
        self.assertEqual(cp.get("network", "bind_host"), "127.0.0.1")

        self.assertTrue(cp.has_section("playback"))
        self.assertEqual(cp.get("playback", "default_quality"), "best")
        self.assertEqual(cp.getint("playback", "live_edge"), 2)
        self.assertEqual(cp.getint("playback", "threads"), 3)
        self.assertEqual(cp.get("playback", "ringbuffer"), "8M")
        self.assertEqual(cp.get("playback", "low_latency"), "false")

        self.assertTrue(cp.has_section("device"))
        self.assertEqual(cp.get("device", "force_hls"), "false")
        self.assertEqual(cp.getint("device", "h264_max_height"), 1088)
        self.assertEqual(cp.get("device", "cast_app_id"), "C4B6F8FF")

    def test_generate_default_config_idempotency(self):
        """Existing config.ini with user customizations is never overwritten."""
        os.makedirs(self.token_dir, exist_ok=True)
        with open(self.config_path, "w", encoding="utf-8") as f:
            f.write("[network]\ncontrol_port = 7777\n")

        # Second call should not overwrite
        created = generate_default_config_file(self.config_path, overwrite=False)
        self.assertFalse(created)

        cp = configparser.ConfigParser()
        cp.read(self.config_path, encoding="utf-8")
        self.assertEqual(cp.getint("network", "control_port"), 7777)

    def test_ensure_app_dirs(self):
        """Verifies directory creation and mode 0700 permissions."""
        t_dir, l_dir = ensure_app_dirs(token_dir=self.token_dir, log_dir=self.log_dir)
        self.assertTrue(os.path.isdir(t_dir))
        self.assertTrue(os.path.isdir(l_dir))

        if sys.platform != "win32":
            t_mode = os.stat(t_dir).st_mode & 0o777
            l_mode = os.stat(l_dir).st_mode & 0o777
            self.assertEqual(t_mode, 0o700)
            self.assertEqual(l_mode, 0o700)

    def test_ensure_auth_token(self):
        """Verifies token generation, length, persistence, and 0600 permissions."""
        tok1, is_ok, detail = ensure_auth_token(token_file=self.token_path, token_dir=self.token_dir)
        self.assertTrue(is_ok)
        self.assertGreaterEqual(len(tok1), 32)
        self.assertTrue(os.path.exists(self.token_path))

        if sys.platform != "win32":
            f_mode = os.stat(self.token_path).st_mode & 0o777
            self.assertEqual(f_mode, 0o600)

        # Calling again reads the same token
        tok2, is_ok2, _ = ensure_auth_token(token_file=self.token_path, token_dir=self.token_dir)
        self.assertEqual(tok1, tok2)

    def test_rotate_logs_on_version_update(self):
        """Verifies log archiving when version differs."""
        log_file = os.path.join(self.log_dir, "daemon.log")
        os.makedirs(self.log_dir, exist_ok=True)

        with open(log_file, "w", encoding="utf-8") as f:
            f.write("2026-11-01 [1234] [INFO] [server] streaming-lan-cast daemon [0.4.0] started\n")

        rotated = rotate_logs_on_version_update(log_file, "0.5.17")
        self.assertTrue(rotated)
        self.assertTrue(os.path.exists(log_file + ".old"))
        self.assertFalse(os.path.exists(log_file))

    def test_full_bootstrap_lifecycle(self):
        """Verifies end-to-end bootstrap initializes settings, config, and logging."""
        settings = AppLifecycle.bootstrap(
            process_type="cli",
            config_file=self.config_path,
        )
        self.assertIsNotNone(settings)
        self.assertTrue(os.path.exists(self.config_path))
        self.assertEqual(settings.network.control_port, 9988)
        self.assertEqual(settings.logging.level, "INFO")


if __name__ == "__main__":
    unittest.main()
