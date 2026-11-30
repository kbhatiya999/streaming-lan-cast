"""Resume points: casting the same page again picks up where its video was."""
import os
import shutil
import tempfile
import unittest

from helper.streaming_lan_cast.control import resume as R


class TestResumePoints(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="slc-resume-")
        self._env = os.environ.get("SLC_HOME")
        os.environ["SLC_HOME"] = self.home

    def tearDown(self):
        if self._env is None:
            os.environ.pop("SLC_HOME", None)
        else:
            os.environ["SLC_HOME"] = self._env
        shutil.rmtree(self.home, ignore_errors=True)

    def test_point_is_kept_per_page_ignoring_the_fragment(self):
        R.note("https://site.example/v/1#ref=x", 754.2, 2100, force=True)
        self.assertEqual(R.point("https://site.example/v/1"), 754.2)
        self.assertIsNone(R.point("https://site.example/v/2"))

    def test_start_and_end_are_not_kept(self):
        R.note("https://site.example/v/1", 12, 2100, force=True)
        self.assertIsNone(R.point("https://site.example/v/1"))
        R.note("https://site.example/v/1", 900, 2100, force=True)
        R.note("https://site.example/v/1", 2080, 2100, force=True)     # finished: forgotten
        self.assertIsNone(R.point("https://site.example/v/1"))

    def test_writes_are_throttled(self):
        R.note("https://site.example/v/1", 100, 0, force=True)
        R.note("https://site.example/v/1", 200, 0)                      # within 10 s: not written
        self.assertEqual(R.point("https://site.example/v/1"), 100)


if __name__ == "__main__":
    unittest.main()
