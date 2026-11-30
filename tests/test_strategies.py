"""strategies/: each strategy says what it serves (accepts), the selector walks the registry, and run()
falls through or stays pinned."""

import unittest
from unittest import mock

from helper.streaming_lan_cast import strategies
from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.core.source import Auth, Rendition, Source, Timeline
from helper.streaming_lan_cast.strategies import StrategyContext, get, select

QUEST = DeviceCaps(model="4XVR", transport="dlna")
PIXEL = DeviceCaps(model="AirScreen", transport="cast")
CHROMECAST = DeviceCaps(model="Chromecast Ultra", transport="cast")


def _hls(kind="vod", container="ts", vcodec="avc", headers=None, n=1):
    rs = [Rendition(url=f"https://cdn/{i}.m3u8", height=720 - i, vcodec=vcodec, container=container) for i in range(n)]
    return Source(protocol="hls", url="https://cdn/master.m3u8", renditions=rs, timeline=Timeline(kind=kind, duration=60),
                  auth=Auth(headers=dict(headers or {})))


def _ids(src, caps, pin=""):
    from helper.streaming_lan_cast.config.loader import load_settings
    mock_settings = load_settings(overrides={"site_allow": {"cdn": ["measures", "reads-ahead"], "youtube": ["reads-ahead"]}})
    with mock.patch("helper.streaming_lan_cast.config.loader.get_settings", return_value=mock_settings):
        return [st.id for st, ok, why in select(src, caps, pin)]


class TestSelection(unittest.TestCase):
    def test_eporner_av1_fmp4_on_4xvr_is_stitched(self):
        self.assertEqual(_ids(_hls(container="fmp4", vcodec="av1"), QUEST)[0], "seekable-file")

    def test_eporner_av1_on_the_pixel_is_transcoded(self):
        with mock.patch("helper.streaming_lan_cast.strategies.transcode_h264._ffmpeg_bin", return_value="/x/ffmpeg"):
            ids = _ids(_hls(container="fmp4", vcodec="av1"), PIXEL)
        self.assertEqual(ids[0], "transcode-h264")
        self.assertIn("proxied-hls", ids)                 # falls through if the transcode can't start

    def test_h264_ts_vod_is_proxied_and_direct_is_pin_only(self):
        # 4XVR's HLS player stalls at 0:00 (2026-11-07): one TS stream first, the playlist as the fallback
        self.assertEqual(_ids(_hls(), QUEST), ["seekable-file", "hls-ts", "proxied-hls"])
        self.assertEqual(_ids(_hls(), QUEST, pin="direct-url"), ["direct-url"])

    def test_fmp4_on_chromecast_plays_the_playlist(self):
        ids = _ids(_hls(container="fmp4", vcodec="av1"), CHROMECAST)
        self.assertEqual(ids, ["proxied-hls"])            # Chromecast decodes AV1: no transcode, no stitching

    def test_youtube_vod_dash_on_cast_vs_dlna(self):
        src = Source(protocol="dash", url="https://youtube/watch", timeline=Timeline(kind="vod", duration=600),
                     renditions=[Rendition(url="v", container="mp4", vcodec="avc", audio="separate", audio_url="a")])
        self.assertEqual(_ids(src, CHROMECAST)[0], "dash-mpd")
        with mock.patch("helper.streaming_lan_cast.strategies.remux_hls._ffmpeg_bin", return_value="/x/ffmpeg"):
            self.assertEqual(_ids(src, QUEST), ["remux-hls"])

    def test_file_and_pipe(self):
        f = Source(protocol="file", url="https://cdn/v.mp4", renditions=[Rendition(url="https://cdn/v.mp4", container="mp4")])
        self.assertEqual(_ids(f, PIXEL), ["file-remux", "file-proxy"])
        self.assertEqual(_ids(f, QUEST), ["file-proxy"])  # clean-URL renderer: no ?vod=1 remux
        live = Source(protocol="pipe", url="https://site/live", timeline=Timeline(kind="live"))
        self.assertEqual(_ids(live, QUEST), ["live-pipe"])

    def test_dlna_without_hls_vod_routes_to_hls_ts(self):
        dlna_default = DeviceCaps(transport="dlna")
        self.assertEqual(_ids(_hls(kind="vod"), dlna_default), ["hls-ts"])
        self.assertEqual(_ids(_hls(kind="live"), dlna_default), ["hls-ts"])
        self.assertEqual(_ids(_hls(kind="live"), QUEST), ["hls-ts", "proxied-hls"])   # a live stream: no file
        # Quest has hls_vod=True and hls_prefer_ts=True -> hls-ts, then proxied-hls
        self.assertEqual(_ids(_hls(kind="vod"), QUEST), ["seekable-file", "hls-ts", "proxied-hls"])
        # force_hls overrides hls_vod=True -> proxied-hls
        dlna_forced = DeviceCaps(transport="dlna", hls_vod=True)
        self.assertEqual(_ids(_hls(kind="vod"), dlna_forced), ["proxied-hls"])

    def test_pinned_strategy_that_doesnt_apply_is_still_returned_flagged(self):
        from helper.streaming_lan_cast.config.loader import load_settings
        mock_settings = load_settings(overrides={"site_allow": {"cdn": ["measures"]}})
        with mock.patch("helper.streaming_lan_cast.config.loader.get_settings", return_value=mock_settings):
            [(st, ok, why)] = select(_hls(kind="live"), QUEST, pin="seekable-file")
        self.assertEqual(st.id, "seekable-file")
        self.assertFalse(ok)
        self.assertIn("live stream", why)


class TestRun(unittest.TestCase):
    def _ctx(self, src, caps):
        return StrategyContext(args=mock.Mock(port=8088, cast=False), ip="127.0.0.1", caps=caps, tv="", hmap={},
                               cleanups=[], src=src, target=src.url, title="t")

    def test_auto_falls_through_when_a_strategy_doesnt_start(self):
        src = Source(protocol="file", url="https://cdn/v.mp4", renditions=[Rendition(url="https://cdn/v.mp4", container="mp4")])
        sess = mock.Mock(strategy="")
        with mock.patch.object(get("file-remux"), "start", return_value=None), \
                mock.patch.object(get("file-proxy"), "start", return_value=sess):
            out = strategies.run(self._ctx(src, PIXEL))
        self.assertIs(out, sess)
        self.assertEqual(sess.strategy, "file-proxy")

    def test_pinned_means_no_fallback(self):
        src = _hls()
        with mock.patch.object(get("direct-url"), "start", side_effect=RuntimeError("boom")), \
                mock.patch.object(get("proxied-hls"), "start") as proxied:
            self.assertIsNone(strategies.run(self._ctx(src, QUEST), pin="direct-url"))
        proxied.assert_not_called()


class TestParams(unittest.TestCase):
    def test_declared_params_only_and_validated(self):
        st = get("stitched-mp4")
        ctx = StrategyContext(args=None, ip="", caps=QUEST, tv="", hmap={}, cleanups=[], src=_hls(), target="", title="",
                              params={"index": "none"})
        self.assertEqual(st.param(ctx, "index"), "none")
        ctx.params = {"index": "bogus"}
        self.assertEqual(st.param(ctx, "index"), "sidx")      # not a declared value -> the default
        with self.assertRaises(KeyError):
            st.param(ctx, "cache_segments")                   # never declared, never read


if __name__ == "__main__":
    unittest.main()
