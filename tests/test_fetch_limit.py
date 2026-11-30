"""A playlist fetch that lands on a video file must stop at once (vrporn 6K MP4 with stitched-mp4 pinned)."""

import argparse
import unittest
from unittest import mock

from helper.streaming_lan_cast.core.pacer import NullPacer
from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.core.source import Source
from helper.streaming_lan_cast.servers.fetch import FetchClient, FetchError, FetchResponse
from helper.streaming_lan_cast.strategies.base import StrategyContext
from helper.streaming_lan_cast.strategies.stitched_mp4 import StitchedMp4


def _resp(body, headers=None):
    return FetchResponse(200, headers or {}, body)


class TestFetchBytesLimit(unittest.TestCase):
    def test_declared_length_over_limit_refused_without_reading(self):
        c = FetchClient(NullPacer())
        with mock.patch.object(c, "fetch", return_value=_resp(b"", {"Content-Length": "6000000000",
                                                                    "Content-Type": "video/mp4"})):
            with self.assertRaises(FetchError) as cm:
                c.fetch_bytes("http://x/v.mp4", max_bytes=1024)
        self.assertIn("video/mp4", cm.exception.reason)

    def test_undeclared_body_cut_at_limit(self):
        c = FetchClient(NullPacer())
        with mock.patch.object(c, "fetch", return_value=_resp(b"\0" * 300_000)):
            with self.assertRaises(FetchError):
                c.fetch_bytes("http://x/v.mp4", max_bytes=100_000)

    def test_small_body_and_no_limit_unchanged(self):
        c = FetchClient(NullPacer())
        with mock.patch.object(c, "fetch", return_value=_resp(b"#EXTM3U\n")):
            self.assertEqual(c.fetch_bytes("http://x/a.m3u8", max_bytes=1024), b"#EXTM3U\n")
        with mock.patch.object(c, "fetch", return_value=_resp(b"\0" * 5000)):
            self.assertEqual(len(c.fetch_bytes("http://x/a")), 5000)


class TestStitchedPinnedOnFile(unittest.TestCase):
    def test_pinned_on_progressive_file_returns_none_without_fetching(self):
        ctx = StrategyContext(args=argparse.Namespace(port=0), ip="127.0.0.1", caps=DeviceCaps(transport="dlna"),
                              tv="", hmap={}, cleanups=[], title="t",
                              src=Source(url="http://x/Full_6K.mp4", protocol="file"),
                              target="http://x/Full_6K.mp4")
        with mock.patch.object(FetchClient, "fetch") as f:
            self.assertIsNone(StitchedMp4().start(ctx))
        f.assert_not_called()


if __name__ == "__main__":
    unittest.main()
