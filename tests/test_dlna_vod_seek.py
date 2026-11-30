"""Unit tests for DLNA on-demand HLS seeking, device capabilities, and WatchPolicy."""

import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.core.orchestrator import cast_session
from helper.streaming_lan_cast.core.profile import DeviceProfileRegistry, WatchPolicy
from helper.streaming_lan_cast.core.session import DeviceCaps, MediaSession
from helper.streaming_lan_cast.core.source import Rendition, Source, Timeline
from helper.streaming_lan_cast.drivers.dlna import didl, didl_hls, didl_vod
from helper.streaming_lan_cast.strategies import select


class TestDlnaVodSeek(unittest.TestCase):
    """Test suite for on-demand HLS DLNA playback, DIDL metadata, and device intelligence."""

    def test_didl_hls_metadata_format(self):
        url = "http://192.168.1.50:8088/live.m3u8?vod=1"
        title = "Inception (2010)"
        xml = didl_hls(url, title)

        self.assertIn("<dc:title>Inception (2010)</dc:title>", xml)
        self.assertIn("<upnp:class>object.item.videoItem</upnp:class>", xml)
        self.assertIn('protocolInfo="http-get:*:application/vnd.apple.mpegurl:*"', xml)
        self.assertIn(url, xml)

    def test_watch_policy_presets(self):
        live = WatchPolicy.STRICT_LIVE
        self.assertFalse(live.allow_external_pause)
        self.assertNotIn("PAUSED_PLAYBACK", live.active_states)
        self.assertEqual(live.dropout_patience_seconds, 6.0)

        seekable = WatchPolicy.RELAXED_SEEKABLE
        self.assertTrue(seekable.allow_external_pause)
        self.assertIn("PAUSED_PLAYBACK", seekable.active_states)
        self.assertEqual(seekable.dropout_patience_seconds, 16.0)

    def test_device_profile_oculus_4xvr(self):
        profile = DeviceProfileRegistry.resolve(name="Meta Quest 2 (4XVR)")
        self.assertEqual(profile.name, "Oculus Quest (4XVR / VR Player)")
        self.assertTrue(profile.hls_vod)
        self.assertTrue(profile.requires_segment_ranges)
        self.assertTrue(profile.needs_clean_url)
        # Quest 2 hardware lacks AV1 decoder
        self.assertIn("av1", profile.vcodecs)   # 4XVR plays AV1
        self.assertIn("avc", profile.vcodecs)
        self.assertEqual(profile.watch_policy, WatchPolicy.RELAXED_SEEKABLE)

    def test_device_profile_legacy_tv(self):
        profile = DeviceProfileRegistry.resolve(name="Generic Living Room TV")
        # Legacy TVs must not default to DLNA HLS VOD
        self.assertFalse(profile.hls_vod)
        self.assertEqual(profile.watch_policy, WatchPolicy.STRICT_LIVE)

    def test_device_caps_enrichment(self):
        profile = DeviceProfileRegistry.resolve(name="Oculus Quest")
        caps = DeviceCaps(profile=profile)
        self.assertTrue(caps.hls_vod)
        self.assertTrue(caps.requires_segment_ranges)
        self.assertEqual(caps.watch_policy, WatchPolicy.RELAXED_SEEKABLE)

    def test_generic_hls_device_dispatch(self):
        target = "https://cdn.example.com/stream.m3u8"
        src = Source(protocol="hls", url=target, timeline=Timeline(kind="vod"))

        # 1. Chromecast target: always handles HLS
        caps_cast = DeviceCaps(transport="cast", can_hls=True)
        self.assertIn("proxied-hls", [st.id for st, ok, why in select(src, caps_cast)])

        # 2. Oculus Quest target (DLNA): handles HLS VOD
        profile_oculus = DeviceProfileRegistry.resolve(name="Meta Quest 2 (4XVR)")
        caps_oculus = DeviceCaps(profile=profile_oculus, transport="dlna")
        self.assertTrue(caps_oculus.hls_vod)
        self.assertIn("proxied-hls", [st.id for st, ok, why in select(src, caps_oculus)])

        # 3. Legacy DLNA TV target: returns False to fall back to Streamlink MPEG-TS pipe
        profile_tv = DeviceProfileRegistry.resolve(name="Generic Smart TV")
        caps_tv = DeviceCaps(profile=profile_tv, transport="dlna")
        self.assertFalse(caps_tv.hls_vod)
        self.assertNotIn("proxied-hls", [st.id for st, ok, why in select(src, caps_tv)])

    @patch("helper.streaming_lan_cast.config.loader.get_settings")
    @patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch_bytes")
    @patch("helper.streaming_lan_cast.servers.hls_stitch.StitchedSegmentIndex.probe_and_build")
    @patch("helper.streaming_lan_cast.servers.hls_stitch.make_stitched_mp4_server")
    def test_generic_hls_prepares_stitched_mp4_for_4xvr_fmp4(
        self,
        mock_make_server,
        mock_probe_and_build,
        mock_fetch_bytes,
        mock_get_settings,
    ):
        """When an fMP4 playlist is prepared for 4XVR (which chokes on fMP4 playlists),

        orchestrator must synthesize a virtual /video.mp4 StitchedMp4 presentation.
        """
        from helper.streaming_lan_cast.config.loader import load_settings
        mock_get_settings.return_value = load_settings(overrides={"site_allow": {"cdn.example.com": ["measures"]}})
        fmp4_m3u8 = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:7\n"
            "#EXT-X-TARGETDURATION:4\n"
            "#EXT-X-MAP:URI=\"init.mp4\"\n"
            "#EXTINF:4.0,\n"
            "seg0.m4s\n"
            "#EXTINF:4.0,\n"
            "seg1.m4s\n"
            "#EXT-X-ENDLIST\n"
        ).encode("utf-8")
        mock_fetch_bytes.return_value = fmp4_m3u8

        mock_httpd = MagicMock()
        mock_make_server.return_value = (mock_httpd, "http://192.168.1.100:8088/video.mp4")

        profile = DeviceProfileRegistry.resolve(name="4XVR")
        caps = DeviceCaps(profile=profile, transport="dlna")
        self.assertFalse(caps.hls_fmp4)
        self.assertTrue(caps.file_fmp4)

        args = MagicMock()
        args.quality = "best"
        args.cast = False
        args.media_url = "https://cdn.example.com/playlist.m3u8"
        args.url = ""
        args.title = "AV1 Video"
        args.source_obj = Source(protocol="hls", url=args.media_url, timeline=Timeline(kind="vod"),
                                 renditions=[Rendition(url=args.media_url, container="fmp4", vcodec="av1")])
        args.handoff = {}
        args.strategy = ""
        args.port = 8088
        args.tv = "192.168.1.50"
        args.source = ""
        args.add_header = []

        session = cast_session(args, ip="192.168.1.100", caps=caps, tv=args.tv)

        self.assertEqual(session.local_url, "http://192.168.1.100:8088/video.mp4")
        self.assertEqual(session.mime_type, "video/mp4")
        self.assertTrue(session.is_vod)
        mock_make_server.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class TestQualityCap(unittest.TestCase):
    def test_airscreen_is_capped_at_720p(self):
        from helper.streaming_lan_cast.core.profile import DeviceProfileRegistry
        self.assertEqual(DeviceProfileRegistry.resolve(model="AirScreen").max_height, 720)
        self.assertEqual(DeviceProfileRegistry.resolve(name="Oculus Quest (4XVR / VR Player)").max_height, 0)
