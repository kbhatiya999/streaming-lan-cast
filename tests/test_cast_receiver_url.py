"""The Cast receiver picks BUFFERED (full length, seekable) from vod=1 in the url, not from the LOAD."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "helper"))

from streaming_lan_cast.drivers.cast import _receiver_url


class TestReceiverUrl(unittest.TestCase):
    def test_recording_is_tagged_vod(self):
        self.assertEqual(_receiver_url("http://h/a.mp4", "BUFFERED", True), "http://h/a.mp4?vod=1&guard=1")

    def test_live_is_not_tagged(self):
        self.assertEqual(_receiver_url("http://h/live.m3u8?ll=1", "LIVE", True), "http://h/live.m3u8?ll=1&guard=1")

    def test_tags_are_not_repeated(self):
        url = "http://h/a.m3u8?vod=1&guard=1"
        self.assertEqual(_receiver_url(url, "BUFFERED", True), url)


if __name__ == "__main__":
    unittest.main()
