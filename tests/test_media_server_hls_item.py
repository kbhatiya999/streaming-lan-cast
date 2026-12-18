"""A queued HLS video reaches a DLNA renderer through this server only: segments unwrapped, one TS."""

import os
import unittest
import urllib.request
from unittest.mock import patch

os.environ.setdefault("SLC_VPN_ONLY", "0")

from helper.streaming_lan_cast.servers import media_server as ms
from helper.streaming_lan_cast.servers.fetch import FetchResponse

PNG = (b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR" + bytes(17)
       + bytes(4) + b"IEND" + bytes(4))
TS = (b"\x47" + bytes(187)) * 8
PLAYLIST = b"#EXTM3U\n#EXTINF:4,\nhttps://img.example/a.image\n#EXT-X-ENDLIST\n"
ITEM = {"title": "One", "duration": 4, "media": "https://site.example/v/index.m3u8"}


def _fetch(url, *a, **kw):
    if url.endswith(".m3u8"):
        return FetchResponse(200, {"Content-Type": "application/vnd.apple.mpegurl"}, PLAYLIST)
    return FetchResponse(200, {"Content-Type": "image/png"}, PNG + TS)


class TestHlsItem(unittest.TestCase):
    def setUp(self):
        for p in (patch.object(ms, "get_queue_items", return_value=[ITEM]),
                  patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=_fetch)):
            p.start()
            self.addCleanup(p.stop)
        self.server = ms.start_media_server(host_ip="127.0.0.1", port=43933)
        self.addCleanup(ms.stop_media_server)

    def _get(self, path, method="GET"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.server.port}{path}", method=method)
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.headers, r.read()

    def test_the_item_is_offered_as_mpeg_ts(self):
        hdrs, _ = self._get("/media/0/stream.mp4", method="HEAD")
        self.assertEqual(hdrs.get("Content-Type"), "video/mp2t")

    def test_ffmpeg_reads_local_unwrapped_segments(self):
        _, playlist = self._get("/media/0/index-0a1b2c3d.m3u8")
        self.assertIn(b"/media/0/hseg/0.ts", playlist)
        self.assertNotIn(b"img.example", playlist)
        _, segment = self._get("/media/0/hseg/0.ts")
        self.assertEqual(segment, TS)


if __name__ == "__main__":
    unittest.main()
