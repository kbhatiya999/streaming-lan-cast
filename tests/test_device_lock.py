"""Device lock: once locked, the helper refuses casts and re-casts to any other device."""
import os
import shutil
import tempfile
import unittest

from helper.streaming_lan_cast.control import device_lock as DL


class TestDeviceLock(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="slc-lock-")
        self._env = os.environ.get("SLC_HOME")
        os.environ["SLC_HOME"] = self.home

    def tearDown(self):
        try:
            DL.clear_lock()
        except Exception:
            pass
        if self._env is None:
            os.environ.pop("SLC_HOME", None)
        else:
            os.environ["SLC_HOME"] = self._env
        shutil.rmtree(self.home, ignore_errors=True)

    def test_unlocked_allows_any_device(self):
        self.assertIsNone(DL.get_lock())
        self.assertIsNone(DL.refuse("192.168.50.62"))

    def test_locked_refuses_other_devices_and_survives_restart(self):
        DL.set_lock("192.168.50.62", "Oculus Quest2_4XVR")
        self.assertIsNone(DL.refuse("192.168.50.62"))
        why = DL.refuse("192.168.50.52")
        self.assertIn("locked to Oculus Quest2_4XVR", why)
        self.assertTrue(os.path.exists(os.path.join(self.home, "device_lock.json")))   # a restart reads it back
        self.assertEqual(DL.get_lock()["host"], "192.168.50.62")

    def test_unlock(self):
        DL.set_lock("192.168.50.62", "Quest")
        DL.clear_lock()
        self.assertIsNone(DL.refuse("192.168.50.52"))

    def test_empty_host_cannot_be_locked(self):
        with self.assertRaises(ValueError):
            DL.set_lock("")


if __name__ == "__main__":
    unittest.main()
