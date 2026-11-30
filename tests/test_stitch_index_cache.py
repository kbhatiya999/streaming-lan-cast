import os
import tempfile
import unittest
from unittest import mock

from helper.streaming_lan_cast.servers import hls_stitch as hs


class StitchIndexCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"SLC_HOME": self.tmp.name})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_key_ignores_signed_query(self):
        a = hs._index_cache_file("https://cdn.example/v/init.mp4?hash=1&expires=2",
                                 ["https://cdn.example/v/seg-1.m4s?hash=1", "https://cdn.example/v/seg-2.m4s?hash=1"])
        b = hs._index_cache_file("https://cdn.example/v/init.mp4?hash=9&expires=8",
                                 ["https://cdn.example/v/seg-1.m4s?hash=9", "https://cdn.example/v/seg-2.m4s?hash=9"])
        c = hs._index_cache_file("https://cdn.example/w/init.mp4", ["https://cdn.example/w/seg-1.m4s"])
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_round_trip_and_count_mismatch(self):
        f = hs._index_cache_file("https://cdn.example/v/init.mp4", ["https://cdn.example/v/s1", "https://cdn.example/v/s2"])
        hs._save_index(f, [100, 200], [0, 9000])
        self.assertEqual(hs._load_index(f, 2), ([100, 200], [0, 9000]))
        self.assertIsNone(hs._load_index(f, 3))

    def test_expired_is_ignored(self):
        f = hs._index_cache_file("https://cdn.example/v/init.mp4", ["https://cdn.example/v/s1"])
        hs._save_index(f, [100], [0])
        old = os.path.getmtime(f) - hs._INDEX_TTL - 10
        os.utime(f, (old, old))
        self.assertIsNone(hs._load_index(f, 1))


if __name__ == "__main__":
    unittest.main()
