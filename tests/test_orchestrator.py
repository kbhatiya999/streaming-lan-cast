"""Unit tests for core/orchestrator: handoff path, resolver dispatch, alternates failover, and pin behavior."""

import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.core.orchestrator import cast_session
from helper.streaming_lan_cast.core.session import DeviceCaps, MediaSession
from helper.streaming_lan_cast.core.source import Auth, Rendition, Source, Timeline


class TestOrchestrator(unittest.TestCase):
    def _make_args(self, url="", media_url="", strategy="", quality="best"):
        args = MagicMock()
        args.url = url
        args.media_url = media_url
        args.strategy = strategy
        args.quality = quality
        args.title = "Test Media"
        args.source = ""
        args.source_obj = None
        args.handoff = {}
        args.fallback_media = ""
        args.dvr_media = ""
        args.add_header = []
        args.port = 8080
        args.cast = False
        args.tv = "Test TV"
        return args

    @patch("helper.streaming_lan_cast.resolvers.ResolverRegistry.resolve")
    @patch("helper.streaming_lan_cast.core.orchestrator.run_strategy")
    def test_handoff_path_uses_source_without_probing(self, mock_run, mock_resolve):
        """When control server supplies --source handoff, orchestrator casts it directly without resolver probing."""
        args = self._make_args()
        handed_src = Source(
            protocol="hls",
            url="https://cdn.example.com/master.m3u8",
            timeline=Timeline(kind="vod", duration=120.0),
            renditions=[Rendition(url="https://cdn.example.com/720p.m3u8", height=720, vcodec="avc", container="ts")],
            resolver="generic",
        )
        args.source_obj = handed_src
        args.handoff = {"rendition": "720p H.264 TS", "target": "https://cdn.example.com/720p.m3u8"}
        args.media_url = "https://cdn.example.com/720p.m3u8"

        mock_session = MediaSession(
            local_url="http://127.0.0.1:8080/live.m3u8",
            mime_type="application/x-mpegurl",
            title="Test Media",
            is_vod=True,
            duration=120.0,
        )
        mock_run.return_value = mock_session

        caps = DeviceCaps(can_hls=True)
        session = cast_session(args, "192.168.1.100", caps, tv="Living Room")

        self.assertIs(session, mock_session)
        mock_resolve.assert_not_called()
        mock_run.assert_called_once()
        ctx = mock_run.call_args[0][0]
        self.assertIs(ctx.src, handed_src)
        self.assertEqual(ctx.target, "https://cdn.example.com/720p.m3u8")

    @patch("helper.streaming_lan_cast.resolvers.ResolverRegistry.resolve")
    @patch("helper.streaming_lan_cast.core.orchestrator.run_strategy")
    def test_resolver_path_when_no_handoff(self, mock_run, mock_resolve):
        """When launched without handoff (direct CLI), orchestrator queries ResolverRegistry."""
        args = self._make_args(url="https://www.youtube.com/watch?v=123")
        resolved_src = Source(
            protocol="dash",
            url="https://www.youtube.com/watch?v=123",
            timeline=Timeline(kind="vod", duration=300.0),
            renditions=[Rendition(url="https://video.mp4", height=720, vcodec="avc", audio="separate", audio_url="https://audio.mp4")],
            resolver="youtube-vod",
            extras={"yt": {"dummy": True}},
        )
        mock_resolve.return_value = [resolved_src]

        mock_session = MediaSession(
            local_url="http://127.0.0.1:8080/manifest.mpd",
            mime_type="application/dash+xml",
            title="YouTube Video",
            is_vod=True,
            duration=300.0,
        )
        mock_run.return_value = mock_session

        caps = DeviceCaps(can_dash=True)
        session = cast_session(args, "192.168.1.100", caps, tv="Living Room")

        self.assertIs(session, mock_session)
        mock_resolve.assert_called_once_with(
            "https://www.youtube.com/watch?v=123",
            hmap={},
            caps=caps,
            quality="best",
            extra={"fallback_media": "", "dvr_media": "", "title": "Test Media"},
        )
        mock_run.assert_called_once()
        ctx = mock_run.call_args[0][0]
        self.assertIs(ctx.src, resolved_src)
        self.assertEqual(ctx.extras.get("yt"), {"dummy": True})

    @patch("helper.streaming_lan_cast.resolvers.ResolverRegistry.resolve")
    @patch("helper.streaming_lan_cast.core.orchestrator.run_strategy")
    def test_alternates_fallback_on_primary_failure(self, mock_run, mock_resolve):
        """In automatic mode, when primary source strategy start fails, alternates are tried in order."""
        args = self._make_args(url="https://youtube.com/watch?v=live123")
        primary = Source(
            protocol="hls",
            url="https://streamlink.resolved/live.m3u8",
            timeline=Timeline(kind="live", low_latency=True),
            resolver="youtube-live",
        )
        alternate = Source(
            protocol="hls",
            url="https://manifest.googlevideo.com/live/master.m3u8",
            timeline=Timeline(kind="live", low_latency=False),
            resolver="youtube-live-official",
        )
        primary.alternates = [alternate]
        mock_resolve.return_value = [primary]

        mock_alt_session = MediaSession(
            local_url="http://127.0.0.1:8080/alt.m3u8",
            mime_type="application/x-mpegurl",
            title="Official Live",
            is_vod=False,
        )
        # Primary fails to start (returns None), alternate succeeds
        mock_run.side_effect = [None, mock_alt_session]

        caps = DeviceCaps(can_hls=True)
        session = cast_session(args, "192.168.1.100", caps, tv="Living Room")

        self.assertIs(session, mock_alt_session)
        self.assertEqual(mock_run.call_count, 2)
        first_ctx = mock_run.call_args_list[0][0][0]
        second_ctx = mock_run.call_args_list[1][0][0]
        self.assertIs(first_ctx.src, primary)
        self.assertIs(second_ctx.src, alternate)

    @patch("helper.streaming_lan_cast.resolvers.ResolverRegistry.resolve")
    @patch("helper.streaming_lan_cast.core.orchestrator.run_strategy")
    def test_pinned_strategy_does_not_fallback_to_alternates(self, mock_run, mock_resolve):
        """When a strategy is pinned, failure must not fall back to alternates (pinned means pinned)."""
        args = self._make_args(url="https://youtube.com/watch?v=live123", strategy="proxied-hls")
        primary = Source(
            protocol="hls",
            url="https://streamlink.resolved/live.m3u8",
            timeline=Timeline(kind="live", low_latency=True),
            resolver="youtube-live",
        )
        alternate = Source(
            protocol="hls",
            url="https://manifest.googlevideo.com/live/master.m3u8",
            timeline=Timeline(kind="live", low_latency=False),
            resolver="youtube-live-official",
        )
        primary.alternates = [alternate]
        mock_resolve.return_value = [primary]

        # Pinned strategy fails
        mock_run.return_value = None

        caps = DeviceCaps(can_hls=True)
        session = cast_session(args, "192.168.1.100", caps, tv="Living Room")

        self.assertIsNone(session)
        # Must only call run_strategy once for primary; no alternate fallback
        self.assertEqual(mock_run.call_count, 1)
        ctx = mock_run.call_args[0][0]
        self.assertIs(ctx.src, primary)

    @patch("helper.streaming_lan_cast.resolvers.ResolverRegistry.resolve")
    @patch("helper.streaming_lan_cast.core.orchestrator.run_strategy")
    def test_pipe_fallback_when_resolvers_return_empty(self, mock_run, mock_resolve):
        """When resolvers find no stream, orchestrator falls back to pipe protocol."""
        args = self._make_args(url="https://obscure-site.example/page")
        mock_resolve.return_value = []

        mock_session = MediaSession(
            local_url="http://127.0.0.1:8080/live.ts",
            mime_type="video/mp2t",
            title="Piped Stream",
        )
        mock_run.return_value = mock_session

        caps = DeviceCaps()
        session = cast_session(args, "192.168.1.100", caps, tv="Living Room")

        self.assertIs(session, mock_session)
        mock_run.assert_called_once()
        ctx = mock_run.call_args[0][0]
        self.assertEqual(ctx.src.protocol, "pipe")
        self.assertEqual(ctx.src.resolver, "pipe")


    @patch("helper.streaming_lan_cast.media.probe.fetch_head")
    @patch("helper.streaming_lan_cast.core.orchestrator.run_strategy")
    def test_html_page_url_resolves_to_pipe_source(self, mock_run, mock_fetch_head):
        """When user casts an HTML page URL, probe classifies it as page, resolver returns [], and orchestrator falls back to pipe."""
        mock_fetch_head.return_value = ("text/html; charset=utf-8", b"<html><body>Vimeo Page</body></html>")
        args = self._make_args(url="https://vimeo.com/76979871")

        mock_session = MediaSession(
            local_url="http://127.0.0.1:8080/live.ts",
            mime_type="video/mp2t",
            title="Vimeo Stream",
        )
        mock_run.return_value = mock_session

        caps = DeviceCaps()
        session = cast_session(args, "192.168.1.100", caps, tv="Living Room")

        self.assertIs(session, mock_session)
        mock_run.assert_called_once()
        ctx = mock_run.call_args[0][0]
        self.assertEqual(ctx.src.protocol, "pipe")
        self.assertEqual(ctx.src.resolver, "pipe")

    @patch("helper.streaming_lan_cast.resolvers.ResolverRegistry.resolve")
    @patch("helper.streaming_lan_cast.core.orchestrator.run_strategy")
    def test_candidates_failure_triggers_universal_pipe_fallback(self, mock_run, mock_resolve):
        """When all candidate sources fail and nothing is pinned, orchestrator tries universal streamlink pipe fallback."""
        args = self._make_args(url="https://live.example/stream.m3u8")
        src = Source(protocol="hls", url="https://live.example/stream.m3u8", resolver="generic")
        mock_resolve.return_value = [src]

        mock_pipe_session = MediaSession(
            local_url="http://127.0.0.1:8080/live.ts",
            mime_type="video/mp2t",
            title="Piped Stream",
        )
        # Primary candidate fails, universal fallback pipe succeeds
        mock_run.side_effect = [None, mock_pipe_session]

        caps = DeviceCaps(can_hls=True)
        session = cast_session(args, "192.168.1.100", caps, tv="Living Room")

        self.assertIs(session, mock_pipe_session)
        self.assertEqual(mock_run.call_count, 2)
        pipe_ctx = mock_run.call_args_list[1][0][0]
        self.assertEqual(pipe_ctx.src.protocol, "pipe")
        self.assertEqual(pipe_ctx.src.resolver, "pipe")

    @patch("helper.streaming_lan_cast.core.session_record.write_session")
    @patch("helper.streaming_lan_cast.resolvers.ResolverRegistry.resolve")
    @patch("helper.streaming_lan_cast.core.orchestrator.run_strategy")
    def test_resolver_path_publishes_source_description(self, mock_run, mock_resolve, mock_write_session):
        """A session started via resolver query (no handoff) records the Source description in session.json."""
        args = self._make_args(url="https://twitch.tv/streamer")
        src = Source(
            protocol="hls",
            url="https://usher.ttv.lol/live/streamer.m3u8",
            timeline=Timeline(kind="live", low_latency=True, window_s=60.0),
            resolver="twitch",
        )
        mock_resolve.return_value = [src]

        mock_session = MediaSession(
            local_url="http://127.0.0.1:8080/live.m3u8",
            mime_type="application/x-mpegurl",
            title="Twitch Stream",
            is_vod=False,
        )
        mock_run.return_value = mock_session

        caps = DeviceCaps(can_hls=True)
        cast_session(args, "192.168.1.100", caps, tv="Living Room")

        mock_write_session.assert_called_once()
        kwargs = mock_write_session.call_args[1]
        self.assertEqual(kwargs["adapter"], "twitch")
        self.assertEqual(kwargs["source"], src.describe())
        self.assertEqual(kwargs["window_s"], 60.0)


if __name__ == "__main__":
    unittest.main()
