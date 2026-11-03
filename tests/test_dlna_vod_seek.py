"""Unit tests for DLNA on-demand HLS seeking, device capabilities, and WatchPolicy."""

import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.adapters.generic_hls import GenericHlsAdapter, _h264_sibling
from helper.streaming_lan_cast.core.profile import DeviceProfileRegistry, WatchPolicy
from helper.streaming_lan_cast.core.session import DeviceCaps, MediaSession
from helper.streaming_lan_cast.drivers.dlna import didl, didl_hls, didl_vod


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
        self.assertTrue(profile.can_dlna_hls_vod)
        self.assertTrue(profile.requires_segment_ranges)
        self.assertTrue(profile.needs_clean_url)
        # Quest 2 hardware lacks AV1 decoder
        self.assertNotIn("av1", profile.supported_codecs)
        self.assertIn("h264", profile.supported_codecs)
        self.assertEqual(profile.watch_policy, WatchPolicy.RELAXED_SEEKABLE)

    def test_device_profile_legacy_tv(self):
        profile = DeviceProfileRegistry.resolve(name="Generic Living Room TV")
        # Legacy TVs must not default to DLNA HLS VOD
        self.assertFalse(profile.can_dlna_hls_vod)
        self.assertEqual(profile.watch_policy, WatchPolicy.STRICT_LIVE)

    def test_device_caps_enrichment(self):
        profile = DeviceProfileRegistry.resolve(name="Oculus Quest")
        caps = DeviceCaps(profile=profile)
        self.assertTrue(caps.can_dlna_hls_vod)
        self.assertTrue(caps.requires_segment_ranges)
        self.assertEqual(caps.watch_policy, WatchPolicy.RELAXED_SEEKABLE)

    def test_generic_hls_can_handle_device_dispatch(self):
        adapter = GenericHlsAdapter()
        target = "https://cdn.example.com/stream.m3u8"

        # 1. Chromecast target: always handles HLS
        args_cast = MagicMock()
        args_cast.cast = True
        args_cast.media_url = target
        args_cast.url = ""
        self.assertTrue(adapter.can_handle(args_cast, target, {}))

        # 2. Oculus Quest target (DLNA): handles HLS VOD
        args_oculus = MagicMock()
        args_oculus.cast = False
        args_oculus.tv = "Meta Quest 2 (4XVR)"
        args_oculus.media_url = target
        args_oculus.url = ""
        self.assertTrue(adapter.can_handle(args_oculus, target, {}))

        # 3. Legacy DLNA TV target: returns False to fall back to Streamlink MPEG-TS pipe
        args_tv = MagicMock()
        args_tv.cast = False
        args_tv.tv = "Generic Smart TV"
        args_tv.media_url = target
        args_tv.url = ""
        args_tv.force_hls = False
        self.assertFalse(adapter.can_handle(args_tv, target, {}))

    def test_h264_sibling_url_rewriter(self):
        # Non-AV1 URL returns empty string immediately without probe
        self.assertEqual(_h264_sibling("https://cdn.com/1080.mp4.m3u8", {}), "")

        # Test URL containing .av1
        av1_url = "https://cdn.com/master/1080.av1.mp4.m3u8"
        # Mocking urlopen to verify probed sibling
        mock_response = MagicMock()
        mock_response.read.return_value = b"#EXTM3U\n#EXTINF:4.0,\nseg1.ts"
        mock_response.__enter__.return_value = mock_response

        with patch("urllib.request.urlopen", return_value=mock_response), \
             patch("helper.streaming_lan_cast.servers.transcode._hls_video_codec", return_value="h264"):
            sib = _h264_sibling(av1_url, {})
            self.assertEqual(sib, "https://cdn.com/master/1080.mp4.m3u8")


if __name__ == "__main__":
    unittest.main()
