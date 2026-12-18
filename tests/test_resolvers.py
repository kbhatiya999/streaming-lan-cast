"""Unit tests for Site Resolvers (Generic, Twitch, Kick, YouTube) and ResolverRegistry."""

import json
import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.core.source import Source
from helper.streaming_lan_cast.resolvers import (
    GenericResolver,
    KickResolver,
    ResolverRegistry,
    TwitchResolver,
    YouTubeResolver,
)


class TestResolverRegistry(unittest.TestCase):
    def test_resolver_selection_by_domain(self):
        r_yt = ResolverRegistry.find_resolver("https://www.youtube.com/watch?v=123")
        self.assertEqual(r_yt.name, "youtube")

        r_short_yt = ResolverRegistry.find_resolver("https://youtu.be/123")
        self.assertEqual(r_short_yt.name, "youtube")

        r_tw = ResolverRegistry.find_resolver("https://twitch.tv/streamer")
        self.assertEqual(r_tw.name, "twitch")

        r_kick = ResolverRegistry.find_resolver("https://kick.com/channel")
        self.assertEqual(r_kick.name, "kick")

        r_gen = ResolverRegistry.find_resolver("https://cdn.example.com/live.m3u8")
        self.assertEqual(r_gen.name, "generic")


class TestTwitchAndKickResolvers(unittest.TestCase):
    @patch("helper.streaming_lan_cast.media.probe.fetch_playlist")
    @patch("helper.streaming_lan_cast.core.engine._resolve_hls_url")
    def test_twitch_resolver(self, mock_resolve_hls, mock_fetch_pl):
        mock_resolve_hls.return_value = "https://usher.ttv.lol/live/streamer.m3u8"
        mock_fetch_pl.return_value = "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\nseg0.ts\n"

        resolver = TwitchResolver()
        sources = resolver.resolve("https://twitch.tv/streamer", hmap={"User-Agent": "TestUA"})

        self.assertEqual(len(sources), 1)
        src = sources[0]
        self.assertEqual(src.protocol, "hls")
        self.assertEqual(src.url, "https://usher.ttv.lol/live/streamer.m3u8")
        self.assertTrue(src.is_live)
        self.assertEqual(src.resolver, "twitch")

        # Twitch VOD URL resolves as bounded VOD with duration, not hardcoded live
        mock_fetch_pl.return_value = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\ns0.ts\n#EXTINF:6,\ns1.ts\n#EXT-X-ENDLIST\n"
        vod_sources = resolver.resolve("https://www.twitch.tv/videos/123456", hmap={"User-Agent": "TestUA"})
        self.assertEqual(len(vod_sources), 1)
        self.assertTrue(vod_sources[0].is_vod)
        self.assertEqual(vod_sources[0].timeline.duration, 12.0)

        # Unreadable Twitch VOD playlist resolves as unknown (never bogus live)
        mock_fetch_pl.return_value = None
        unk_sources = resolver.resolve("https://www.twitch.tv/videos/123456", hmap={"User-Agent": "TestUA"})
        self.assertEqual(unk_sources[0].timeline.kind, "unknown")

    @patch("helper.streaming_lan_cast.media.probe.fetch_playlist")
    @patch("helper.streaming_lan_cast.core.engine._resolve_hls_url")
    def test_kick_resolver_with_dvr_and_fallbacks(self, mock_resolve_hls, mock_fetch_pl):
        mock_resolve_hls.return_value = "https://fa72378.kick.com/master.m3u8"
        mock_fetch_pl.return_value = "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\nseg0.ts\n"

        extra = {
            "dvr_media": json.dumps(["https://kick.com/dvr.m3u8"]),
            "fallback_media": json.dumps(["https://kick.com/backup.m3u8"]),
        }

        resolver = KickResolver()
        sources = resolver.resolve("https://kick.com/streamer", extra=extra)

        self.assertEqual(len(sources), 1)
        src = sources[0]
        self.assertEqual(src.protocol, "hls")
        self.assertEqual(src.url, "https://fa72378.kick.com/master.m3u8")
        self.assertTrue(src.is_live)
        self.assertEqual(src.dvr_urls, ["https://kick.com/dvr.m3u8"])
        self.assertEqual(len(src.alternates), 1)
        self.assertEqual(src.alternates[0].url, "https://kick.com/backup.m3u8")

        # Kick VOD URL classifies as bounded VOD
        mock_fetch_pl.return_value = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\ns0.ts\n#EXTINF:4,\ns1.ts\n#EXT-X-ENDLIST\n"
        vod_sources = resolver.resolve("https://kick.com/streamer/videos/vod-1", extra={})
        self.assertTrue(vod_sources[0].is_vod)
        self.assertEqual(vod_sources[0].timeline.duration, 8.0)


class TestYouTubeResolver(unittest.TestCase):
    @patch("helper.streaming_lan_cast.resolvers.youtube._resolve_youtube")
    @patch("helper.streaming_lan_cast.core.engine._resolve_hls_url")
    def test_youtube_live_resolution(self, mock_resolve_hls, mock_resolve_yt):
        mock_resolve_yt.return_value = {
            "kind": "live",
            "hls_url": "https://manifest.googlevideo.com/api/manifest/hls_live/master.m3u8",
            "title": "Live Broadcast",
        }
        mock_resolve_hls.return_value = "https://streamlink.resolved/live.m3u8"

        resolver = YouTubeResolver()
        sources = resolver.resolve("https://youtube.com/watch?v=live123")

        self.assertEqual(len(sources), 1)
        src = sources[0]
        self.assertEqual(src.protocol, "hls")
        # Streamlink resolved is primary because it has proven reliability on Cast
        self.assertEqual(src.url, "https://streamlink.resolved/live.m3u8")
        self.assertTrue(src.is_live)
        self.assertTrue(src.timeline.low_latency)
        # Official master is secondary alternate
        self.assertEqual(len(src.alternates), 1)
        self.assertEqual(src.alternates[0].url, "https://manifest.googlevideo.com/api/manifest/hls_live/master.m3u8")

    @patch("helper.streaming_lan_cast.resolvers.youtube._resolve_youtube")
    def test_youtube_vod_dash_resolution(self, mock_resolve_yt):
        mock_resolve_yt.return_value = {
            "kind": "vod",
            "video": "https://rr.googlevideo.com/videoplayback?v=1",
            "audio": "https://rr.googlevideo.com/videoplayback?a=1",
            "v": {"format_id": "137", "vcodec": "avc1.640028", "height": 1080},
            "a": {"format_id": "140", "acodec": "mp4a.40.2"},
            "title": "Recorded Video",
            "duration": 600.0,
        }

        resolver = YouTubeResolver()
        sources = resolver.resolve("https://youtube.com/watch?v=vod123")

        self.assertEqual(len(sources), 1)
        src = sources[0]
        self.assertEqual(src.protocol, "dash")
        r = src.renditions[0]
        self.assertEqual(r.url, "https://rr.googlevideo.com/videoplayback?v=1")
        self.assertEqual(r.audio_url, "https://rr.googlevideo.com/videoplayback?a=1")
        self.assertEqual((r.vcodec, r.acodec, r.height, r.id), ("avc", "aac", 1080, "itag:137"))
        self.assertEqual(r.audio, "separate")
        self.assertTrue(src.is_vod)
        self.assertEqual(src.timeline.duration, 600.0)
        self.assertIsNotNone(src.downloader)


class TestGenericResolver(unittest.TestCase):
    @patch("helper.streaming_lan_cast.media.probe.fetch_playlist")
    def test_generic_resolver_hls(self, mock_fetch):
        mock_fetch.return_value = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\ns1.ts\n#EXTINF:6,\ns2.ts\n#EXT-X-ENDLIST\n"

        resolver = GenericResolver()
        sources = resolver.resolve("https://cdn.example.com/video.m3u8")

        self.assertEqual(len(sources), 1)
        src = sources[0]
        self.assertEqual(src.protocol, "hls")
        self.assertEqual(src.url, "https://cdn.example.com/video.m3u8")
        self.assertTrue(src.is_vod)
        self.assertEqual(src.timeline.duration, 12.0)
        self.assertEqual(src.container, "ts")

    @patch("helper.streaming_lan_cast.media.probe.fetch_head")
    def test_generic_resolver_html_page_returns_empty_list(self, mock_fetch_head):
        mock_fetch_head.return_value = ("text/html; charset=utf-8", b"<html><body>video</body></html>")
        resolver = GenericResolver()
        sources = resolver.resolve("https://vimeo.com/76979871")
        self.assertEqual(sources, [])

    @patch("helper.streaming_lan_cast.media.probe.classify_url")
    def test_generic_resolver_file(self, mock_classify):
        mock_classify.return_value = ("file", True, "mp4", False)

        resolver = GenericResolver()
        sources = resolver.resolve("https://cdn.example.com/movie.mp4")

        self.assertEqual(len(sources), 1)
        src = sources[0]
        self.assertEqual(src.protocol, "file")
        self.assertEqual(src.url, "https://cdn.example.com/movie.mp4")
        self.assertTrue(src.is_vod)


if __name__ == "__main__":
    unittest.main()
