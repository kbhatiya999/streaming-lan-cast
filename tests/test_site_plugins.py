"""Unit tests for SitePlugin and SiteRegistry architecture."""

import unittest
from helper.streaming_lan_cast.sites import (
    AstalaPlugin,
    FaphousePlugin,
    GenericSitePlugin,
    KickPlugin,
    SitePlugin,
    SiteRegistry,
    YouTubePlugin,
)


class TestSitePlugins(unittest.TestCase):
    def test_registry_resolution(self):
        self.assertIsInstance(SiteRegistry.resolve("https://kick.com/streamer"), KickPlugin)
        self.assertIsInstance(SiteRegistry.resolve("https://www.youtube.com/watch?v=123"), YouTubePlugin)
        self.assertIsInstance(SiteRegistry.resolve("https://youtu.be/123"), YouTubePlugin)
        self.assertIsInstance(SiteRegistry.resolve("https://astalavr.com/video/1"), AstalaPlugin)
        self.assertIsInstance(SiteRegistry.resolve("https://faphouse.com/video/2"), FaphousePlugin)
        self.assertIsInstance(SiteRegistry.resolve("https://example.com/playlist.m3u8"), GenericSitePlugin)

    def test_astala_deobfuscation(self):
        plugin = SiteRegistry.get("astala")
        raw = "https://cdn.astalavr.com/video.mp4?token=abcdef123456"
        deob = plugin.deobfuscate_url(raw)
        self.assertTrue(deob.startswith("https://cdn.astalavr.com/video.mp4?token="))
        # Non-astala should pass through
        other = "https://example.com/video.mp4?token=123"
        self.assertEqual(plugin.deobfuscate_url(other), other)

    def test_youtube_site_allow(self):
        plugin = SiteRegistry.get("youtube")
        self.assertIn("reads-ahead", plugin.default_site_allow)
        self.assertIn("downloads", plugin.default_site_allow)

    def test_generic_site_allow(self):
        plugin = SiteRegistry.get("generic")
        self.assertEqual(plugin.default_site_allow, ["player"])


if __name__ == "__main__":
    unittest.main()
