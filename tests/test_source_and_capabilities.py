"""Unit tests for Source descriptions and granular device profile capabilities."""

import unittest

from helper.streaming_lan_cast.core.profile import DeviceProfileRegistry
from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.core.source import Auth, Rendition, Source, Timeline


class TestSourceModels(unittest.TestCase):
    def test_live_hls_source(self):
        src = Source(protocol="hls", url="https://example.com/live.m3u8",
                     renditions=[Rendition(url="https://example.com/live.m3u8", container="ts")],
                     timeline=Timeline(kind="live", low_latency=True, window_s=30),
                     dvr_urls=["https://example.com/dvr.m3u8"])
        self.assertTrue(src.is_live)
        self.assertFalse(src.is_vod)
        self.assertEqual(src.container, "ts")
        self.assertTrue(src.timeline.low_latency)
        self.assertFalse(src.is_master)

    def test_master_renditions_carry_cross_protocol_facts(self):
        src = Source(protocol="hls", url="https://example.com/master.m3u8", renditions=[
            Rendition(url="a", height=2160, fps=60, vcodec="av1", container="fmp4"),
            Rendition(url="b", height=720, fps=60, vcodec="av1", container="fmp4"),
        ], timeline=Timeline(kind="vod", duration=6460))
        self.assertTrue(src.is_vod and src.is_master)
        self.assertEqual(src.container, "fmp4")
        self.assertEqual(src.vcodecs, {"av1"})
        self.assertEqual(src.renditions[1].quality, "720p60")
        self.assertEqual(src.renditions[1].label, "720p60 AV1 fMP4")

    def test_mixed_containers_are_not_one_container(self):
        src = Source(renditions=[Rendition(container="ts"), Rendition(container="fmp4")])
        self.assertEqual(src.container, "")

    def test_unknown_timeline_is_neither_live_nor_vod(self):
        src = Source(timeline=Timeline(kind="unknown"))
        self.assertFalse(src.is_live)
        self.assertFalse(src.is_vod)

    def test_dash_with_separate_audio(self):
        src = Source(protocol="dash", renditions=[
            Rendition(url="v.mp4", audio="separate", audio_url="a.m4a", vcodec="avc", height=1080,
                      index_ranges={"video": "0-740"}, id="itag:137")])
        self.assertTrue(src.separate_audio)
        self.assertEqual(src.renditions[0].id, "itag:137")

    def test_round_trip_through_json(self):
        src = Source(protocol="hls", url="https://x/m.m3u8",
                     renditions=[Rendition(url="https://x/720.m3u8", height=720, vcodec="avc", container="ts")],
                     timeline=Timeline(kind="live", window_s=30), auth=Auth(headers={"Referer": "r"}, ip_bound=True),
                     alternates=[Source(url="https://x/alt.m3u8")], refresh=lambda: None)
        back = Source.from_dict(src.to_dict())
        self.assertEqual(back.to_dict(), src.to_dict())
        self.assertIsNone(back.refresh)          # hooks aren't serialised; the worker rebuilds them

    def test_source_refresh_hook(self):
        calls = []
        src = Source(url="https://example.com/initial.m3u8",
                     refresh=lambda: calls.append(1) or Source(url="https://example.com/fresh.m3u8"))
        self.assertEqual(src.refresh().url, "https://example.com/fresh.m3u8")
        self.assertEqual(len(calls), 1)


class TestGranularDeviceCapabilities(unittest.TestCase):
    def test_quest_4xvr_profile_capabilities(self):
        prof = DeviceProfileRegistry.resolve(model="4XVR", name="Oculus Quest 2")
        self.assertEqual(prof.name, "Oculus Quest (4XVR / VR Player)")
        # 4XVR parser cannot handle fMP4 playlists (#EXT-X-MAP)
        self.assertFalse(prof.hls_fmp4)
        # 4XVR can play direct CDN URLs for TS playlists
        self.assertTrue(prof.direct_url)
        # 4XVR can play raw concatenated fMP4 files (stitched MP4)
        self.assertTrue(prof.file_fmp4)
        # 4XVR requests segments in 1 MiB slices
        self.assertEqual(prof.range_slice_bytes, 1048576)
        # 4XVR decodes AV1 natively
        self.assertIn("av1", prof.vcodecs)
        self.assertTrue(prof.needs_clean_url)

    def test_chromecast_profile_capabilities(self):
        prof = DeviceProfileRegistry.resolve(model="Chromecast Ultra")
        self.assertTrue(prof.hls_fmp4)
        self.assertTrue(prof.direct_url)
        self.assertTrue(prof.file_fmp4)

    def test_device_caps_inheritance_from_profile(self):
        prof = DeviceProfileRegistry.resolve(model="4XVR")
        caps = DeviceCaps(profile=prof)
        self.assertFalse(caps.hls_fmp4)
        self.assertTrue(caps.direct_url)
        self.assertTrue(caps.file_fmp4)
        self.assertEqual(caps.range_slice_bytes, 1048576)
        self.assertTrue(caps.needs_clean_url)


if __name__ == "__main__":
    unittest.main()
