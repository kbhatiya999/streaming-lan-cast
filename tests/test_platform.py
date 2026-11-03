"""Unit tests for Platform Abstraction Layer (core/platform.py)."""

import os
import stat
import sys
import tempfile
import unittest

from helper.streaming_lan_cast.core.platform import (
    BasePlatformHandler,
    DarwinPlatformHandler,
    LinuxPlatformHandler,
    PLATFORM,
    WindowsPlatformHandler,
    get_platform_handler,
)


class TestPlatformAbstraction(unittest.TestCase):
    def test_current_platform_handler(self):
        """Verifies current platform detection and contract."""
        self.assertIsInstance(PLATFORM, BasePlatformHandler)
        if sys.platform == "darwin":
            self.assertEqual(PLATFORM.name, "darwin")
            self.assertIsInstance(PLATFORM, DarwinPlatformHandler)
        elif sys.platform.startswith("linux"):
            self.assertEqual(PLATFORM.name, "linux")
            self.assertIsInstance(PLATFORM, LinuxPlatformHandler)
        elif os.name == "nt" or sys.platform == "win32":
            self.assertEqual(PLATFORM.name, "windows")
            self.assertIsInstance(PLATFORM, WindowsPlatformHandler)

    def test_process_alive_and_cmdline(self):
        """Verifies alive check and cmdline retrieval for current process."""
        my_pid = os.getpid()
        self.assertTrue(PLATFORM.is_process_alive(my_pid))
        self.assertFalse(PLATFORM.is_process_alive(99999999))

        cmdline = PLATFORM.get_process_cmdline(my_pid)
        self.assertTrue(len(cmdline) > 0)
        self.assertIn("python", cmdline.lower())

    def test_secure_file_permissions(self):
        """Verifies file permission hardening."""
        with tempfile.NamedTemporaryFile() as tf:
            ok, detail = PLATFORM.secure_file_permissions(tf.name)
            self.assertTrue(ok)
            if PLATFORM.name in ("darwin", "linux"):
                mode = os.stat(tf.name).st_mode & 0o777
                self.assertEqual(mode, 0o600)
                self.assertIn("owner-only", detail)

    def test_detached_subprocess_kwargs(self):
        """Verifies detached kwargs per platform."""
        darwin = DarwinPlatformHandler()
        self.assertEqual(darwin.get_detached_subprocess_kwargs(), {"start_new_session": True})

        linux = LinuxPlatformHandler()
        self.assertEqual(linux.get_detached_subprocess_kwargs(), {"start_new_session": True})

        windows = WindowsPlatformHandler()
        win_kw = windows.get_detached_subprocess_kwargs()
        self.assertIn("creationflags", win_kw)
        self.assertTrue(win_kw["creationflags"] & 0x00000008)

    def test_windows_pythonw_executable(self):
        """Verifies pythonw lookup on Windows handler."""
        windows = WindowsPlatformHandler()
        exe = windows.get_python_gui_executable()
        self.assertTrue(len(exe) > 0)


if __name__ == "__main__":
    unittest.main()
