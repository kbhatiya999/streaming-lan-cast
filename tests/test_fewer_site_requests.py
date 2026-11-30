"""Requests a browser player wouldn't make are gone: repeated playlist reads, guessed playlist names,
streamlink visiting pages it has no plugin for."""
import unittest
from unittest import mock

from helper.streaming_lan_cast.media import probe as P
from helper.streaming_lan_cast.utils import process as proc

MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000,RESOLUTION=640x360\nlow.m3u8\n"
LIVE = "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\nseg1.ts\n"


class _Resp:
    def __init__(self, body, status=200):
        self.status_code, self.headers, self._b = status, {}, body.encode()

    def read(self, n=-1):
        return self._b

    def close(self):
        pass


class PlaylistReuseTests(unittest.TestCase):
    def setUp(self):
        P._reuse.clear()

    def _fetcher(self, body):
        f = mock.Mock()
        f.fetch.return_value = _Resp(body)
        return f

    def test_master_is_read_once(self):
        f = self._fetcher(MASTER)
        with mock.patch.object(P, "playlist_fetcher", return_value=f):
            self.assertEqual(P.fetch_playlist("https://cdn.example/m.m3u8", {}), MASTER)
            self.assertEqual(P.fetch_playlist("https://cdn.example/m.m3u8", {}), MASTER)
        self.assertEqual(f.fetch.call_count, 1)

    def test_live_playlist_is_read_every_time(self):
        f = self._fetcher(LIVE)
        with mock.patch.object(P, "playlist_fetcher", return_value=f):
            P.fetch_playlist("https://cdn.example/live.m3u8", {})
            P.fetch_playlist("https://cdn.example/live.m3u8", {})
        self.assertEqual(f.fetch.call_count, 2)


class NoGuessingTests(unittest.TestCase):
    def setUp(self):
        P._reuse.clear()

    def test_no_guessed_names_by_default(self):
        asked = []

        def fake(u, h, timeout=3):
            asked.append(u)
            return LIVE
        with mock.patch.object(P, "fetch_playlist", side_effect=fake), \
                mock.patch.object(P, "_guessing_allowed", return_value=False):
            P.resolve_sniffed_master(["https://cdn.example/a/b/chunklist_x_video.m3u8"], {})
        self.assertEqual(asked, ["https://cdn.example/a/b/chunklist_x_video.m3u8"])

    def test_guessing_when_turned_on(self):
        asked = []

        def fake(u, h, timeout=3):
            asked.append(u)
            return LIVE
        with mock.patch.object(P, "fetch_playlist", side_effect=fake), \
                mock.patch.object(P, "_guessing_allowed", return_value=True):
            P.resolve_sniffed_master(["https://cdn.example/a/b/chunklist_x_video.m3u8"], {})
        self.assertGreater(len(asked), 1)


class StreamlinkPluginGateTests(unittest.TestCase):
    def setUp(self):
        proc._plugin_seen.clear()

    def test_check_is_offline_flag_and_cached(self):
        with mock.patch.object(proc.subprocess, "run", return_value=mock.Mock(returncode=1)) as run:
            self.assertFalse(proc.streamlink_has_plugin("https://www.eporner.com/video-a/"))
            self.assertFalse(proc.streamlink_has_plugin("https://www.eporner.com/video-b/"))
        self.assertEqual(run.call_count, 1)
        self.assertIn("--can-handle-url-no-redirect", run.call_args[0][0])

    def test_no_plugin_means_no_streamlink_run(self):
        from helper.streaming_lan_cast.core import engine
        from helper.streaming_lan_cast.control import qualities
        with mock.patch.object(engine, "streamlink_has_plugin", return_value=False), \
                mock.patch.object(engine.subprocess, "run") as run:
            self.assertEqual(engine._resolve_hls_url("https://www.eporner.com/video-a/", "best", {}), "")
            self.assertTrue(engine.probe_stream("https://www.eporner.com/video-a/").ok)
        run.assert_not_called()
        qualities._meta_cache.clear()
        with mock.patch.object(qualities, "streamlink_has_plugin", return_value=False), \
                mock.patch.object(qualities.subprocess, "run") as run:
            self.assertEqual(qualities.stream_meta("https://www.eporner.com/video-a/")["qualities"], [])
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
