"""Tests for Queue / Multi-Video cast mode."""

import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from streaming_lan_cast.config import PLAYLIST_FILE
from streaming_lan_cast.control.state import CastStateManager
from streaming_lan_cast.core.playlist import AppendedPlaylist, PlaylistItem, PlaylistSegment


class TestQueueCastMode(unittest.TestCase):
    """Test Queue multi-video assembly and state initialization."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.orig_playlist_file = PLAYLIST_FILE

    def tearDown(self):
        if os.path.exists(PLAYLIST_FILE):
            try:
                os.remove(PLAYLIST_FILE)
            except OSError:
                pass

    def test_playlist_file_creation_and_state_mgr_queue(self):
        items = [
            {
                "url": "https://site.com/video1",
                "media": "https://site.com/v1.mp4",
                "title": "Scene 1",
                "duration": 1800.0,
                "headers": {"Referer": "https://site.com"},
            },
            {
                "url": "https://site2.com/video2",
                "media": "https://site2.com/v2.mp4",
                "title": "Scene 2",
                "duration": 2400.0,
                "headers": {"Referer": "https://site2.com"},
            },
            {
                "url": "https://site3.com/video3",
                "media": "https://site3.com/v3.mp4",
                "title": "Scene 3",
                "duration": 3600.0,
                "headers": {"Referer": "https://site3.com"},
            },
        ]

        # Simulate writing PLAYLIST_FILE as server._cast does
        with open(PLAYLIST_FILE, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        self.assertTrue(os.path.exists(PLAYLIST_FILE))

        # Verify CastStateManager parses queue items correctly
        mgr = CastStateManager()
        mgr.playlist = AppendedPlaylist()
        for idx, it in enumerate(items):
            mgr.playlist.append(PlaylistItem(
                index=idx,
                url=it["url"],
                media_url=it["media"],
                title=it["title"],
                duration=it["duration"],
                headers=it["headers"],
            ))
        mgr.state.duration = mgr.playlist.total_duration
        mgr.state.playlist_count = mgr.playlist.count
        mgr.state.playlist = mgr.playlist.to_snap()

        self.assertEqual(mgr.state.playlist_count, 3)
        self.assertEqual(mgr.state.duration, 7800.0)  # 1800 + 2400 + 3600 = 7800s (2h 10m)

        # Verify seeking across video boundaries in queue
        # t = 1000s -> Scene 1 at offset 1000s
        item, offset = mgr.playlist.get_item_at(1000.0)
        self.assertEqual(item.title, "Scene 1")
        self.assertEqual(offset, 1000.0)

        # t = 2000s -> Scene 2 at offset 200s (2000 - 1800)
        item, offset = mgr.playlist.get_item_at(2000.0)
        self.assertEqual(item.title, "Scene 2")
        self.assertEqual(offset, 200.0)

        # t = 5000s -> Scene 3 at offset 800s (5000 - 4200)
        item, offset = mgr.playlist.get_item_at(5000.0)
        self.assertEqual(item.title, "Scene 3")
        self.assertEqual(offset, 800.0)

    def test_hls_proxy_preload_queue_playlist(self):
        import io
        from streaming_lan_cast.servers.hls_proxy import make_hls_proxy

        # Prepare 2 items in PLAYLIST_FILE
        items = [
            {
                "url": "https://site.com/video1",
                "media": "https://site.com/v1.m3u8",
                "title": "Queue Item 1",
                "duration": 12.0,
                "headers": {"Origin": "https://site.com"},
            },
            {
                "url": "https://site2.com/video2",
                "media": "https://site2.com/v2.m3u8",
                "title": "Queue Item 2",
                "duration": 18.0,
                "headers": {"Origin": "https://site2.com"},
            },
        ]
        with open(PLAYLIST_FILE, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        sample_manifest1 = """#EXTM3U
#EXT-X-VERSION:3
#EXTINF:6.000,
seg0.ts
#EXTINF:6.000,
seg1.ts
#EXT-X-ENDLIST"""

        sample_manifest2 = """#EXTM3U
#EXT-X-VERSION:3
#EXTINF:6.000,
part2_seg0.ts
#EXTINF:6.000,
part2_seg1.ts
#EXTINF:6.000,
part2_seg2.ts
#EXT-X-ENDLIST"""

        def mock_fetch(url, *args, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            if "v1.m3u8" in url:
                resp.read.return_value = sample_manifest1.encode("utf-8")
            elif "v2.m3u8" in url:
                resp.read.return_value = sample_manifest2.encode("utf-8")
            elif "seg0.ts" in url or "part2" in url:
                resp.headers = {"Content-Type": "video/mp2t", "Content-Length": "100"}
                resp.iter_content.return_value = [b"MPEG-TS-MOCK-BYTES"]
            else:
                resp.read.return_value = b""
            return resp

        with patch("streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch):
            handler_cls = make_hls_proxy("https://site.com/v1.m3u8", {})
            handler = handler_cls.__new__(handler_cls)
            handler.wfile = io.BytesIO()
            handler.client_address = ("127.0.0.1", 50000)
            handler.headers = {}
            handler.command = "GET"
            handler.request_version = "HTTP/1.1"
            handler.requestline = "GET /live.m3u8 HTTP/1.1"
            handler.send_response = MagicMock()
            handler.send_header = MagicMock()
            handler.end_headers = MagicMock()

            # Request /live.m3u8 (discrete track 0)
            handler.path = "/live.m3u8"
            handler.do_GET()

            manifest_out = handler.wfile.getvalue().decode("utf-8")
            self.assertIn("#EXTM3U", manifest_out)
            self.assertIn("/item/0/seg/0", manifest_out)
            self.assertIn("/item/0/seg/1", manifest_out)
            self.assertIn("#EXT-X-ENDLIST", manifest_out)

            # Request /track/1/live.m3u8 (discrete track 1)
            handler.wfile = io.BytesIO()
            handler.path = "/track/1/live.m3u8"
            handler.do_GET()
            t1_manifest = handler.wfile.getvalue().decode("utf-8")
            self.assertIn("#EXTM3U", t1_manifest)
            self.assertIn("/item/1/seg/0", t1_manifest)
            self.assertIn("/item/1/seg/1", t1_manifest)
            self.assertIn("/item/1/seg/2", t1_manifest)
            self.assertIn("#EXT-X-ENDLIST", t1_manifest)

            # Request concatenated /live.m3u8?concat=1
            handler.wfile = io.BytesIO()
            handler.path = "/live.m3u8?concat=1"
            handler.do_GET()
            concat_out = handler.wfile.getvalue().decode("utf-8")
            self.assertIn("#EXT-X-DISCONTINUITY", concat_out)

            # Request segment from Queue Item 1
            handler.wfile = io.BytesIO()
            handler.path = "/item/1/seg/0"
            handler.do_GET()
            seg_out = handler.wfile.getvalue()
            self.assertEqual(seg_out, b"MPEG-TS-MOCK-BYTES")

    def test_queue_item_page_url_resolution(self):
        """Verify that an item with only a page URL (e.g. YouTube) is resolved via ResolverRegistry."""
        from streaming_lan_cast.core.source import Source, Rendition
        from streaming_lan_cast.servers.hls_proxy import make_hls_proxy

        # Item 0 has direct m3u8, Item 1 has only a page URL (e.g. youtube video)
        items = [
            {
                "url": "https://site.com/video1",
                "media": "https://site.com/v1.m3u8",
                "title": "Item 1",
                "duration": 6.0,
            },
            {
                "url": "https://www.youtube.com/watch?v=mock123",
                "media": "",
                "title": "YouTube Video",
                "duration": 6.0,
            },
        ]
        with open(PLAYLIST_FILE, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        sample_manifest = """#EXTM3U
#EXT-X-VERSION:3
#EXTINF:6.000,
seg0.ts
#EXT-X-ENDLIST"""

        mock_yt_source = Source(
            protocol="hls",
            url="https://manifest.googlevideo.com/yt.m3u8",
            renditions=[Rendition(url="https://manifest.googlevideo.com/yt.m3u8", height=1080, id="1080p")],
            castable=True,
        )

        def mock_fetch(url, *args, **kwargs):
            resp = MagicMock()
            resp.status_code = 200
            resp.read.return_value = sample_manifest.encode("utf-8")
            return resp

        with patch("streaming_lan_cast.resolvers.ResolverRegistry.resolve", return_value=[mock_yt_source]) as mock_resolve:
            with patch("streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch):
                handler_cls = make_hls_proxy("https://site.com/v1.m3u8", {})
                self.assertTrue(mock_resolve.called)

    def test_infer_quality_from_url_and_resolve_qualities(self):
        """Verify that direct files have quality inferred and exposed in /qualities."""
        from streaming_lan_cast.media.probe import infer_quality_from_url
        from streaming_lan_cast.control.qualities import resolve_qualities

        self.assertEqual(infer_quality_from_url("https://site.com/vr_4k.mp4"), 2160)
        self.assertEqual(infer_quality_from_url("https://site.com/video_1080p.mp4"), 1080)
        self.assertEqual(infer_quality_from_url("https://site.com/video_720.mp4"), 720)
        self.assertEqual(infer_quality_from_url("https://site.com/3840x2160_clip.mp4"), 2160)
        self.assertEqual(infer_quality_from_url("https://site.com/1920x1080.mp4"), 1080)
        self.assertEqual(infer_quality_from_url("https://site.com/video_8k.mp4"), 4320)
        self.assertIsNone(infer_quality_from_url("https://site.com/video.mp4"))

        # Multi-variant CDN URLs: must not get tricked by 426x240 prefix token!
        cdn_1080 = "https://video-am.flixcdn.com/qEoxxlj1DLDeXwP18zqU7w%3D%3D,1795845600/media=hls4/multi=426x240:240,854x480:480,1280x720:720,1400x1080:1080/vr/vr3141/format/1080.av1.mp4.m3u8"
        cdn_720 = "https://video-am.flixcdn.com/cQFdxbV9l_9lPAMm2LJUxQ%3D%3D,1795845600/media=hls4/multi=426x240:240,854x480:480,1280x720:720,1400x1080:1080/1t/1tVpuB/format/720.av1.mp4.m3u8"
        self.assertEqual(infer_quality_from_url(cdn_1080), 1080)
        self.assertEqual(infer_quality_from_url(cdn_720), 720)

        # Test resolve_qualities with sniffed direct file URLs
        raw_urls = json.dumps(["https://site.com/clip_4k.mp4", "https://site.com/clip_1080p.mp4"])
        res = resolve_qualities(raw_urls=raw_urls)
        self.assertTrue(res["ok"])
        self.assertIn("2160p", res["qualities"])
        self.assertIn("1080p", res["qualities"])
        self.assertEqual(len(res["renditions"]), 2)
        self.assertEqual(res["renditions"][0]["height"], 2160)
        self.assertEqual(res["renditions"][1]["height"], 1080)

        # Test multi-variant ladder discovery in resolve_qualities
        res_multi = resolve_qualities(raw_urls=json.dumps([cdn_1080]))
        self.assertTrue(res_multi["ok"])
        self.assertEqual(res_multi["qualities"][0], "1080p")
        self.assertEqual(res_multi["qualities"][:4], ["1080p", "720p", "480p", "240p"])

    def test_file_vod_multi_track_routing(self):
        """Verify that make_file_vod_handler cleanly routes /track/1/video.mp4 to Track 1."""
        import io
        from streaming_lan_cast.servers.file_vod import make_file_vod_handler

        items = [
            {"media": "https://cdn.example.com/movie1.mp4", "headers": {"Referer": "https://site1.com"}},
            {"media": "https://cdn.example.com/movie2.mp4", "headers": {"Referer": "https://site2.com"}},
        ]
        handler_cls = make_file_vod_handler(items[0]["media"], items[0]["headers"], items=items)

        mock_responses = {
            "movie1.mp4": b"TRACK_0_HEADER_DATA_12345",
            "movie2.mp4": b"TRACK_1_HEADER_DATA_67890",
        }

        def mock_fetch(url, *args, **kwargs):
            resp = MagicMock()
            resp.status_code = 206 if "range_header" in kwargs else 200
            for name, payload in mock_responses.items():
                if name in url:
                    resp.headers = {"Content-Range": f"bytes 0-0/{len(payload)}", "Content-Type": "video/mp4"}
                    resp.iter_content = lambda chunk_size=262144: [payload]
                    return resp
            resp.headers = {"Content-Range": "bytes 0-0/100", "Content-Type": "video/mp4"}
            resp.iter_content = lambda chunk_size=262144: [b"MOCK"]
            return resp

        with patch("streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch):
            # Test request for Track 0
            h0 = handler_cls.__new__(handler_cls)
            h0.client_address = ("127.0.0.1", 12345)
            h0.command = "GET"
            h0.path = "/video.mp4"
            h0.requestline = "GET /video.mp4 HTTP/1.1"
            h0.request_version = "HTTP/1.1"
            h0.headers = {"Range": "bytes=0-24"}
            h0.send_response = MagicMock()
            h0.send_header = MagicMock()
            h0.end_headers = MagicMock()
            h0.wfile = io.BytesIO()

            h0.do_GET()
            self.assertEqual(h0.wfile.getvalue(), b"TRACK_0_HEADER_DATA_12345")

            # Test request for Track 1
            h1 = handler_cls.__new__(handler_cls)
            h1.client_address = ("127.0.0.1", 12345)
            h1.command = "GET"
            h1.path = "/track/1/video.mp4"
            h1.requestline = "GET /track/1/video.mp4 HTTP/1.1"
            h1.request_version = "HTTP/1.1"
            h1.headers = {"Range": "bytes=0-24"}
            h1.send_response = MagicMock()
            h1.send_header = MagicMock()
            h1.end_headers = MagicMock()
            h1.wfile = io.BytesIO()

            h1.do_GET()
            self.assertEqual(h1.wfile.getvalue(), b"TRACK_1_HEADER_DATA_67890")

    def test_large_queue_immediate_startup_and_async_preload(self):
        """Verify that a large queue (e.g. 50 items) initializes Item 0 immediately (<0.2s)
        and preloads remaining items in the background without blocking startup."""
        import time
        from streaming_lan_cast.servers.hls_proxy import make_hls_proxy

        items = [
            {
                "url": f"https://site.com/video{i}",
                "media": f"https://site.com/v{i}.m3u8",
                "title": f"Video #{i}",
                "duration": 60.0,
                "segments": [
                    {"url": f"https://site.com/v{i}_s0.ts", "duration": 6.0},
                    {"url": f"https://site.com/v{i}_s1.ts", "duration": 6.0},
                ],
            }
            for i in range(50)
        ]
        with open(PLAYLIST_FILE, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f)

        t0 = time.monotonic()
        handler_cls = make_hls_proxy("https://site.com/v0.m3u8", {})
        dt = time.monotonic() - t0

        # Must return almost instantly (< 0.5s) even with 50 videos
        self.assertLess(dt, 0.5)

        # Create handler instance and simulate request for live.m3u8
        import io
        handler = handler_cls.__new__(handler_cls)
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {}
        handler.requestline = "GET /live.m3u8 HTTP/1.1"
        handler.request_version = "HTTP/1.1"
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.wfile = io.BytesIO()

        # Item 0 must be present in the manifest immediately
        sample_manifest = "#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:6.000,\nseg0.ts\n#EXT-X-ENDLIST"
        handler._serve_m3u8(sample_manifest, "https://site.com/")
        manifest0 = handler.wfile.getvalue().decode("utf-8")
        self.assertIn("/item/0/seg/0", manifest0)

        # Give background thread up to 2 seconds to finish preloading all 50 items
        for _ in range(20):
            handler.wfile = io.BytesIO()
            handler.path = "/track/49/live.m3u8"
            handler.do_GET()
            manifest_cur = handler.wfile.getvalue().decode("utf-8")
            if "/item/49/seg/0" in manifest_cur:
                break
            time.sleep(0.1)

        manifest_final = handler.wfile.getvalue().decode("utf-8")
        self.assertIn("/item/49/seg/0", manifest_final)
        self.assertIn("#EXT-X-ENDLIST", manifest_final)


class TestPlaylistTrackNavigation(unittest.TestCase):
    """Test DLNA SetNextAVTransportURI and native track navigation."""

    @patch("streaming_lan_cast.drivers.dlna.soap")
    def test_dlna_set_next_and_navigation(self, mock_soap):
        from streaming_lan_cast.drivers.dlna import set_next, next_track, prev_track, track_position_info
        mock_soap.return_value = "<xml></xml>"

        # 1. Test set_next
        ctrl_url = "http://192.168.1.50:4000/action"
        ok = set_next(ctrl_url, "http://192.168.1.15:8080/vid2.mp4", "Track 2", meta="<DIDL>Track2</DIDL>")
        self.assertTrue(ok)
        mock_soap.assert_called_with(
            ctrl_url,
            "SetNextAVTransportURI",
            '<InstanceID>0</InstanceID><NextURI>http://192.168.1.15:8080/vid2.mp4</NextURI><NextURIMetaData>&lt;DIDL&gt;Track2&lt;/DIDL&gt;</NextURIMetaData>'
        )

        # 2. Test next_track
        ok_next = next_track(ctrl_url)
        self.assertTrue(ok_next)
        mock_soap.assert_called_with(ctrl_url, "Next", "<InstanceID>0</InstanceID>")

        # 3. Test prev_track
        ok_prev = prev_track(ctrl_url)
        self.assertTrue(ok_prev)
        mock_soap.assert_called_with(ctrl_url, "Previous", "<InstanceID>0</InstanceID>")

        # 4. Test track_position_info parsing
        mock_soap.return_value = (
            "<u:GetPositionInfoResponse>"
            "<Track>2</Track>"
            "<TrackDuration>00:15:30</TrackDuration>"
            "<RelTime>00:03:45</RelTime>"
            "<TrackURI>http://192.168.1.15:8080/vid2.mp4</TrackURI>"
            "</u:GetPositionInfoResponse>"
        )
        info = track_position_info(ctrl_url)
        self.assertIsNotNone(info)
        self.assertEqual(info["track"], 2)
        self.assertEqual(info["dur"], "00:15:30")
        self.assertEqual(info["rel"], "00:03:45")
        self.assertEqual(info["uri"], "http://192.168.1.15:8080/vid2.mp4")

    @patch("streaming_lan_cast.core.session_record.read_session", return_value={})
    def test_state_mgr_track_navigation_and_staging(self, _mock_sess):
        mgr = CastStateManager()
        mgr.state.url = "http://site.com/v1"
        mgr.state.title = "Video 1"
        mgr.state.device = "192.168.1.50"

        # Item 0 in playlist
        item0 = PlaylistItem(index=0, url="http://site.com/v1", media_url="http://media.com/v1.mp4", title="Video 1")
        mgr.playlist.append(item0)

        # Mock player with set_next, next_track, prev_track
        mock_player = MagicMock()
        mock_player.next_track.return_value = MagicMock(ok=True)
        mock_player.prev_track.return_value = MagicMock(ok=True)
        mock_player.set_next.return_value = MagicMock(ok=True)
        mgr.set_player(mock_player)

        # 1. Append Item 1
        item1 = PlaylistItem(index=1, url="http://site.com/v2", media_url="http://media.com/v2.mp4", title="Video 2")
        idx1 = mgr.append_item(item1)
        self.assertEqual(idx1, 1)
        # Because current_track is 0, appending idx=1 must trigger set_next!
        self.assertEqual(mock_player.set_next.call_args[0][:2], ("http://media.com/v2.mp4", "Video 2"))

        # 2. Append Item 2
        item2 = PlaylistItem(index=2, url="http://site.com/v3", media_url="http://media.com/v3.mp4", title="Video 3")
        idx2 = mgr.append_item(item2)
        self.assertEqual(idx2, 2)

        # 3. Next track -> should advance to index 1 and stage index 2
        res = mgr.next_track()
        self.assertTrue(res.ok)
        self.assertEqual(mgr.state.current_track, 1)
        self.assertEqual(mgr.state.current_track_title, "Video 2")
        mock_player.next_track.assert_called_once()
        self.assertEqual(mock_player.set_next.call_args[0][:2], ("http://media.com/v3.mp4", "Video 3"))

        # 4. Prev track -> should go back to index 0 and stage index 1
        res_prev = mgr.prev_track()
        self.assertTrue(res_prev.ok)
        self.assertEqual(mgr.state.current_track, 0)
        mock_player.prev_track.assert_called_once()
        self.assertEqual(mock_player.set_next.call_args[0][:2], ("http://media.com/v2.mp4", "Video 2"))

    @patch("streaming_lan_cast.drivers.dlna.set_and_play")
    @patch("streaming_lan_cast.drivers.dlna.set_next")
    @patch("streaming_lan_cast.core.session_record.read_session")
    def test_dlna_player_explicit_transition_and_track_target_formats(self, mock_read_session, mock_set_next, mock_set_and_play):
        """Verify that when a DlnaPlayer is active, next_track and prev_track directly invoke
        set_and_play with the correct MP4 or HLS track URL and DIDL metadata."""
        from streaming_lan_cast.drivers.player import DlnaPlayer

        # 1. Test stitched MP4 session
        mock_read_session.return_value = {
            "local_url": "http://192.168.1.15:43901/video.mp4",
            "strategy": "stitched-mp4",
        }

        mgr = CastStateManager()
        mgr.state.url = "http://site.com/v1"
        item0 = PlaylistItem(index=0, url="http://site.com/v1", media_url="http://media.com/v1.m3u8", title="Movie 1", duration=600.0)
        item1 = PlaylistItem(index=1, url="http://site.com/v2", media_url="http://media.com/v2.m3u8", title="Movie 2", duration=800.0)
        mgr.playlist.append(item0)
        mgr.playlist.append(item1)

        dlna_player = DlnaPlayer(tv="192.168.1.23", control_url="http://192.168.1.23:44815/avt")
        mgr.set_player(dlna_player)

        # Calling next_track() must use set_and_play with /track/1/video.mp4 and DIDL VOD video/mp4!
        res_next = mgr.next_track()
        self.assertTrue(res_next.ok)
        self.assertEqual(mgr.state.current_track, 1)
        self.assertEqual(mgr.state.current_track_title, "Movie 2")
        mock_set_and_play.assert_called_once()
        call_args = mock_set_and_play.call_args
        self.assertEqual(call_args[0][0], "http://192.168.1.23:44815/avt")
        self.assertEqual(call_args[0][1], "http://192.168.1.15:43901/track/1/video.mp4")
        self.assertEqual(call_args[0][2], "Movie 2")
        self.assertIn("video/mp4", call_args[1]["meta"])
        self.assertIn("DLNA.ORG_OP=01", call_args[1]["meta"])

        # Calling prev_track() must return to track 0 and invoke set_and_play with /track/0/video.mp4
        mock_set_and_play.reset_mock()
        res_prev = mgr.prev_track()
        self.assertTrue(res_prev.ok)
        self.assertEqual(mgr.state.current_track, 0)
        self.assertEqual(mgr.state.current_track_title, "Movie 1")
        mock_set_and_play.assert_called_once()
        call_args_prev = mock_set_and_play.call_args
        self.assertEqual(call_args_prev[0][1], "http://192.168.1.15:43901/track/0/video.mp4")
        self.assertIn("video/mp4", call_args_prev[1]["meta"])

        # 2. Test HLS proxy session
        mock_set_and_play.reset_mock()
        mock_read_session.return_value = {
            "local_url": "http://192.168.1.15:43901/live.m3u8",
            "strategy": "proxied-hls",
        }
        res_hls_next = mgr.next_track()
        self.assertTrue(res_hls_next.ok)
        call_args_hls = mock_set_and_play.call_args
        self.assertEqual(call_args_hls[0][1], "http://192.168.1.15:43901/track/1/live.m3u8")
        self.assertIn("application/vnd.apple.mpegurl", call_args_hls[1]["meta"])

    def test_queue_mode_in_session_state(self):
        """Verify queue_mode is properly tracked and reflected in CastSessionState."""
        from streaming_lan_cast.control.state import CastStateManager
        from streaming_lan_cast.core.playlist import AppendedPlaylist, PlaylistItem

        mgr = CastStateManager()
        self.assertEqual(mgr.state.queue_mode, "playlist")

        # In append mode
        mgr.state.queue_mode = "append"
        snap = mgr.state.to_snap()
        self.assertEqual(snap.get("queue_mode"), "append")
        d = mgr.state.to_dict()
        self.assertEqual(d.get("queue_mode"), "append")

        # Reset clears back to playlist
        mgr.state.reset()
        self.assertEqual(mgr.state.queue_mode, "playlist")

    def test_cast_player_track_navigation_and_jump(self):
        """Verify CastStateManager.next_track/prev_track/jump_track support CastPlayer via
        PROXY_CTL_FILE when proxy is alive, relaunch_fn for non-track strategies, and
        CastPlayer.play_track when reconnecting without proxy_alive."""
        import tempfile
        from streaming_lan_cast.core.enums import TransportProtocol
        from streaming_lan_cast.drivers.player import CastPlayer

        with tempfile.TemporaryDirectory() as td:
            ctl_path = os.path.join(td, "proxy_ctl.json")
            mgr = CastStateManager()
            mgr.state.kind = TransportProtocol.CAST
            mgr.state.url = "http://site.com/v1"
            mgr.state.strategy = "file-proxy"
            mgr.playlist.append(PlaylistItem(index=0, url="http://site.com/v1", media_url="http://media.com/v1.mp4", title="Clip 1", duration=120.0))
            mgr.playlist.append(PlaylistItem(index=1, url="http://site.com/v2", media_url="http://media.com/v2.mp4", title="Clip 2", duration=240.0))

            cp = CastPlayer(tv="192.168.1.13", name="Hallway")
            mgr.set_player(cp)

            with patch("streaming_lan_cast.control.state.PROXY_CTL_FILE", ctl_path), \
                 patch("streaming_lan_cast.control.state.proxy_alive", return_value=True), \
                 patch("streaming_lan_cast.core.session_record.read_session", return_value={"local_url": "http://192.168.1.15:8088/abc/clip.mp4", "strategy": "file-proxy"}), \
                 patch("streaming_lan_cast.core.session_record.write_session"):
                res_n = mgr.next_track()
                self.assertTrue(res_n.ok)
                self.assertEqual(mgr.state.current_track, 1)
                self.assertEqual(mgr.state.current_track_title, "Clip 2")
                with open(ctl_path, "r", encoding="utf-8") as cf:
                    ctl = json.load(cf)
                self.assertEqual(ctl.get("go"), "track")
                self.assertEqual(ctl.get("index"), 1)
                self.assertEqual(ctl.get("url"), "http://192.168.1.15:8088/track/1/video.mp4")

                res_p = mgr.prev_track()
                self.assertTrue(res_p.ok)
                self.assertEqual(mgr.state.current_track, 0)
                with open(ctl_path, "r", encoding="utf-8") as cf:
                    ctl2 = json.load(cf)
                self.assertEqual(ctl2.get("index"), 0)
                self.assertEqual(ctl2.get("url"), "http://192.168.1.15:8088/track/0/video.mp4")

            # When strategy is non-track-capable (e.g. remux-hls), jump_track invokes relaunch_fn
            relaunched = []
            mgr.state.strategy = "remux-hls"
            with patch("streaming_lan_cast.control.state.proxy_alive", return_value=True), \
                 patch("streaming_lan_cast.core.session_record.read_session", return_value={"local_url": "http://192.168.1.15:8088/out.m3u8", "strategy": "remux-hls"}), \
                 patch("streaming_lan_cast.core.session_record.write_session"):
                res_j = mgr.jump_track(1, relaunch_fn=lambda it, idx: relaunched.append((it.title, idx)))
                self.assertTrue(res_j.ok)
                self.assertEqual(relaunched, [("Clip 2", 1)])

            # When mc is None and proxy is down, CastPlayer.play_track connects cleanly instead of crashing
            cp2 = CastPlayer(tv="192.168.1.13", name="Hallway")
            mock_mc = MagicMock()
            def _fake_conn(timeout=15):
                cp2.driver.cc = MagicMock(app_id="C4B6F8FF")
                cp2.driver.mc = mock_mc
            with patch.object(cp2.driver, "connect", side_effect=_fake_conn) as m_conn, \
                 patch.object(cp2.driver, "launch_app") as m_launch:
                res_pt = cp2.play_track("http://192.168.1.15:8088/track/1/video.mp4", "Clip 2")
                self.assertTrue(res_pt.ok)
                m_conn.assert_called_once()
                m_launch.assert_called_once()
                mock_mc.play_media.assert_called_once()

    def test_cast_driver_auto_advances_and_handles_ctl_track_switch(self):
        """Verify CastDriver.monitor auto-advances on FINISHED and switches track via PROXY_CTL_FILE."""
        import tempfile
        from types import SimpleNamespace
        from streaming_lan_cast.core.session import MediaSession
        from streaming_lan_cast.drivers.cast import CastDriver, _CAST_RECEIVER_APP

        with tempfile.TemporaryDirectory() as td:
            ctl_path = os.path.join(td, "ctl.json")
            pl_path = os.path.join(td, "playlist.json")
            items = [
                {"url": "http://site.com/1", "media": "http://cdn/1.mp4", "title": "First Video", "duration": 120.0},
                {"url": "http://site.com/2", "media": "http://cdn/2.mp4", "title": "Second Video", "duration": 180.0},
            ]
            with open(pl_path, "w", encoding="utf-8") as f:
                json.dump({"items": items, "mode": "playlist"}, f)

            sess = MediaSession(
                local_url="http://192.168.1.15:8088/abc/first.mp4",
                mime_type="video/mp4",
                title="First Video",
                is_vod=True,
                strategy="file-proxy",
            )
            sess.playlist_items = items

            drv = CastDriver("192.168.1.13", name="Hallway")
            drv.base_url = "http://192.168.1.15:8088"
            drv.playlist_items = items
            drv.mode = "playlist"
            drv.cc = MagicMock()
            drv.cc.app_id = _CAST_RECEIVER_APP
            drv.cc.socket_client = MagicMock(is_connected=True)
            drv.mc = MagicMock()
            drv.slc = MagicMock()
            drv.slc.last = {"state": "playing", "t": 119.0, "buf": 0.0, "stalls": 0, "ver": "1.58"}

            play_urls = []
            def _rec_play(url, ct, **kw):
                play_urls.append(url)
            drv.mc.play_media.side_effect = _rec_play

            tick = {"n": 0}
            fake_now = {"t": 100.0}
            def _advance_sleep(_sec):
                fake_now["t"] += 1.0
                tick["n"] += 1
                if tick["n"] == 5:
                    # Simulate Video 1 finished on Chromecast
                    drv.slc.last = {"state": "idle", "t": 0.0, "buf": 0.0, "stalls": 0, "ver": "1.58"}
                    drv.mc.status = MagicMock(idle_reason="FINISHED", player_state="IDLE", stream_type="BUFFERED")
                elif tick["n"] == 9:
                    # Write manual Prev track command via PROXY_CTL_FILE
                    with open(ctl_path, "w", encoding="utf-8") as cf:
                        json.dump({"go": "track", "index": 0, "url": "http://192.168.1.15:8088/track/0/video.mp4", "title": "First Video", "mime": "video/mp4"}, cf)
                elif tick["n"] == 14:
                    # Exit monitor cleanly after observing both auto-advance & manual switch
                    drv.cc.app_id = None

            with patch("streaming_lan_cast.drivers.cast.PROXY_CTL_FILE", ctl_path), \
                 patch("streaming_lan_cast.drivers.cast.PLAYLIST_FILE", pl_path), \
                 patch("streaming_lan_cast.drivers.cast.write_session"), \
                 patch("streaming_lan_cast.drivers.cast.time.sleep", side_effect=_advance_sleep), \
                 patch("streaming_lan_cast.drivers.cast.time.monotonic", side_effect=lambda: fake_now["t"]):
                drv.monitor(sess, args=SimpleNamespace(meta=False, others=True))

            self.assertEqual(drv.current_track, 0)
            self.assertTrue(any("/track/1/video.mp4" in u for u in play_urls), f"Expected /track/1/video.mp4 in {play_urls}")
            self.assertTrue(any("/track/0/video.mp4" in u for u in play_urls), f"Expected /track/0/video.mp4 in {play_urls}")

    def test_cast_driver_follows_the_tv_remote_queue_keys(self):
        """A qjump from the receiver (channel keys on the TV remote) moves one track, and not past the ends."""
        import tempfile
        from types import SimpleNamespace
        from streaming_lan_cast.core.session import MediaSession
        from streaming_lan_cast.drivers.cast import CastDriver, _CAST_RECEIVER_APP

        with tempfile.TemporaryDirectory() as td:
            ctl_path = os.path.join(td, "ctl.json")
            pl_path = os.path.join(td, "playlist.json")
            items = [
                {"url": "http://site.com/1", "media": "http://cdn/1.mp4", "title": "First Video", "duration": 120.0},
                {"url": "http://site.com/2", "media": "http://cdn/2.mp4", "title": "Second Video", "duration": 180.0},
            ]
            with open(pl_path, "w", encoding="utf-8") as f:
                json.dump({"items": items, "mode": "playlist"}, f)

            sess = MediaSession(
                local_url="http://192.168.1.15:8088/abc/first.mp4",
                mime_type="video/mp4",
                title="First Video",
                is_vod=True,
                strategy="file-proxy",
            )
            sess.playlist_items = items

            drv = CastDriver("192.168.1.13", name="Hallway")
            drv.base_url = "http://192.168.1.15:8088"
            drv.playlist_items = items
            drv.mode = "playlist"
            drv.cc = MagicMock()
            drv.cc.app_id = _CAST_RECEIVER_APP
            drv.cc.socket_client = MagicMock(is_connected=True)
            drv.mc = MagicMock()
            drv.slc = MagicMock()
            drv.slc.last = {"state": "playing", "t": 119.0, "buf": 0.0, "stalls": 0, "ver": "1.58"}

            play_urls = []
            def _rec_play(url, ct, **kw):
                play_urls.append(url)
            drv.mc.play_media.side_effect = _rec_play

            drv.slc.jump = 0
            seen = []
            tick = {"n": 0}
            fake_now = {"t": 100.0}
            def _advance_sleep(_sec):
                fake_now["t"] += 1.0
                tick["n"] += 1
                if tick["n"] == 5:
                    drv.slc.jump = 1
                elif tick["n"] == 13:
                    seen.append(drv.current_track)
                    drv.slc.jump = 1        # already on the last track
                elif tick["n"] == 21:
                    drv.slc.jump = -1
                elif tick["n"] == 30:
                    drv.cc.app_id = None

            with patch("streaming_lan_cast.drivers.cast.PROXY_CTL_FILE", ctl_path), \
                 patch("streaming_lan_cast.drivers.cast.PLAYLIST_FILE", pl_path), \
                 patch("streaming_lan_cast.drivers.cast.write_session"), \
                 patch("streaming_lan_cast.drivers.cast.time.sleep", side_effect=_advance_sleep), \
                 patch("streaming_lan_cast.drivers.cast.time.monotonic", side_effect=lambda: fake_now["t"]):
                drv.monitor(sess, args=SimpleNamespace(meta=False, others=True))

            self.assertEqual(seen, [1])
            self.assertEqual(drv.current_track, 0)
            self.assertEqual([u.split("/track/")[1][0] for u in play_urls], ["1", "0"])

    def test_file_vod_post_append_routes_new_track(self):
        """Verify make_file_vod_handler handles POST /append and serves GET /track/1/video.mp4."""
        import io
        from streaming_lan_cast.servers.file_vod import make_file_vod_handler

        def mock_fetch(url, *args, **kwargs):
            m = MagicMock()
            if "v1.mp4" in url:
                data = b"SECOND_VIDEO_BYTES_123456"
            else:
                data = b"FIRST_VIDEO_BYTES_0000000"
            m.status_code = 206
            m.headers = {"Content-Range": f"bytes 0-24/{len(data)}", "Content-Type": "video/mp4"}
            m.iter_content.return_value = [data]
            return m

        with patch("streaming_lan_cast.servers.file_vod.FetchClient.fetch", side_effect=mock_fetch):
            handler_cls = make_file_vod_handler("http://cdn.com/v0.mp4", {}, tv="127.0.0.1")

            payload = json.dumps({
                "url": "http://site.com/v1",
                "media_url": "http://cdn.com/v1.mp4",
                "title": "Appended Track 2",
                "duration": 300.0,
            }).encode("utf-8")

            hp = handler_cls.__new__(handler_cls)
            hp.client_address = ("127.0.0.1", 12345)
            hp.command = "POST"
            hp.path = "/append"
            hp.headers = {"Content-Length": str(len(payload))}
            hp.rfile = io.BytesIO(payload)
            hp.send_response = MagicMock()
            hp.send_header = MagicMock()
            hp.end_headers = MagicMock()
            hp.wfile = io.BytesIO()
            hp.do_POST()
            hp.send_response.assert_called_with(200)
            post_body = json.loads(hp.wfile.getvalue().decode("utf-8"))
            self.assertTrue(post_body.get("ok"))
            self.assertEqual(post_body.get("index"), 1)

            hg = handler_cls.__new__(handler_cls)
            hg.client_address = ("127.0.0.1", 12345)
            hg.command = "GET"
            hg.path = "/track/1/video.mp4"
            hg.requestline = "GET /track/1/video.mp4 HTTP/1.1"
            hg.request_version = "HTTP/1.1"
            hg.headers = {"Range": "bytes=0-24"}
            hg.send_response = MagicMock()
            hg.send_header = MagicMock()
            hg.end_headers = MagicMock()
            hg.wfile = io.BytesIO()
            hg.do_GET()
            self.assertEqual(hg.wfile.getvalue(), b"SECOND_VIDEO_BYTES_123456")

    def test_receiver_url_tags_vod_and_preserves_query_params(self):
        """Verify _receiver_url adds vod=1 for BUFFERED streams without clobbering LIVE or existing params."""
        from streaming_lan_cast.drivers.cast import _receiver_url

        self.assertEqual(
            _receiver_url("http://192.168.1.15:8088/video.mp4", "BUFFERED", True),
            "http://192.168.1.15:8088/video.mp4?vod=1&guard=1",
        )
        self.assertEqual(
            _receiver_url("http://192.168.1.15:8088/live.m3u8?ll=1", "LIVE", False),
            "http://192.168.1.15:8088/live.m3u8?ll=1",
        )
        self.assertEqual(
            _receiver_url("http://192.168.1.15:8088/track/1/video.mp4?ts=1&vod=1", "BUFFERED", True),
            "http://192.168.1.15:8088/track/1/video.mp4?ts=1&vod=1&guard=1",
        )

    def test_cast_driver_queue_insert_tv_sync_and_live_append(self):
        """Verify play() sends TYPE_QUEUE_INSERT with vod=1+contentUrl, monitor syncs TV track switches and live appends."""
        from types import SimpleNamespace
        from streaming_lan_cast.drivers.cast import CastDriver, _CAST_RECEIVER_APP
        from streaming_lan_cast.core.session import MediaSession

        with tempfile.TemporaryDirectory() as td:
            pl_path = os.path.join(td, "playlist.json")
            ctl_path = os.path.join(td, "proxy_ctl.json")
            items = [
                {"title": "V1", "url": "https://site.test/1", "media_url": "https://cdn.test/1.mp4", "duration": 100.0},
                {"title": "V2", "url": "https://site.test/2", "media_url": "https://cdn.test/2.mp4", "duration": 200.0},
                {"title": "V3", "url": "https://site.test/3", "media_url": "https://cdn.test/3.mp4", "duration": 300.0},
            ]
            with open(pl_path, "w", encoding="utf-8") as f:
                json.dump({"items": items, "mode": "playlist"}, f)

            sess = MediaSession(
                local_url="http://192.168.1.15:8088/track/0/video.mp4",
                mime_type="video/mp4",
                title="V1",
                is_vod=True,
                strategy="file-proxy",
            )
            sess.playlist_items = items

            drv = CastDriver("192.168.1.13", name="Hallway")
            drv.cc = MagicMock()
            drv.cc.app_id = _CAST_RECEIVER_APP
            drv.cc.socket_client = MagicMock(is_connected=True)
            drv.mc = MagicMock()
            drv.mc.status = MagicMock(
                media_session_id=77,
                supported_media_commands=12303 | 64 | 128,
                content_id="http://192.168.1.15:8088/track/0/video.mp4?vod=1&guard=1",
                player_state="PLAYING",
                idle_reason=None,
                stream_type="BUFFERED",
            )
            drv.slc = MagicMock()
            drv.slc.last = {"state": "playing", "t": 10.0, "buf": 5.0, "stalls": 0, "ver": "1.58"}

            sent_msgs = []
            drv.mc.send_message.side_effect = lambda msg, **kw: sent_msgs.append(msg)

            with patch("streaming_lan_cast.drivers.cast.PLAYLIST_FILE", pl_path):
                drv.play(sess, args=SimpleNamespace(meta=False, others=False, start_at=-1))

            self.assertEqual(drv.mc.play_media.call_count, 1)
            load_url = drv.mc.play_media.call_args[0][0]
            self.assertIn("vod=1", load_url)
            self.assertIn("guard=1", load_url)
            self.assertEqual(drv.mc.play_media.call_args[1].get("media_info"), {"contentUrl": load_url})

            self.assertEqual(len(sent_msgs), 1)
            q_ins = sent_msgs[0]
            self.assertEqual(q_ins["type"], "QUEUE_INSERT")
            self.assertEqual(q_ins["mediaSessionId"], 77)
            self.assertEqual(len(q_ins["items"]), 2)
            self.assertIn("/track/1/video.mp4", q_ins["items"][0]["media"]["contentId"])
            self.assertEqual(q_ins["items"][0]["media"]["contentId"], q_ins["items"][0]["media"]["contentUrl"])
            self.assertIn("vod=1", q_ins["items"][0]["media"]["contentUrl"])
            self.assertEqual(q_ins["items"][0]["media"]["streamType"], "BUFFERED")
            self.assertEqual(q_ins["items"][0]["media"]["metadata"]["title"], "V2")
            self.assertIn("/track/2/video.mp4", q_ins["items"][1]["media"]["contentUrl"])
            self.assertEqual(q_ins["items"][1]["media"]["metadata"]["title"], "V3")

            tick = {"n": 0}
            fake_now = {"t": 10.0}
            session_updates = []

            def _tick_sleep(_sec):
                fake_now["t"] += 1.0
                tick["n"] += 1
                if tick["n"] == 3:
                    # Simulate user pressing Next on TV remote -> receiver reports track/1
                    drv.mc.status.content_id = "http://192.168.1.15:8088/track/1/video.mp4?vod=1&guard=1"
                elif tick["n"] == 6:
                    # Simulate appending a 4th item to playlist mid-cast
                    items.append({"title": "V4", "url": "https://site.test/4", "media_url": "https://cdn.test/4.mp4", "duration": 400.0})
                    with open(pl_path, "w", encoding="utf-8") as f:
                        json.dump({"items": items, "mode": "playlist"}, f)
                elif tick["n"] == 10:
                    drv.cc.app_id = None

            with patch("streaming_lan_cast.drivers.cast.PROXY_CTL_FILE", ctl_path), \
                 patch("streaming_lan_cast.drivers.cast.PLAYLIST_FILE", pl_path), \
                 patch("streaming_lan_cast.drivers.cast.write_session", side_effect=lambda **kw: session_updates.append(kw)), \
                 patch("streaming_lan_cast.drivers.cast.time.sleep", side_effect=_tick_sleep), \
                 patch("streaming_lan_cast.drivers.cast.time.monotonic", side_effect=lambda: fake_now["t"]):
                drv.monitor(sess, args=SimpleNamespace(meta=False, others=False))

            self.assertEqual(drv.current_track, 1)
            self.assertTrue(
                any(u.get("current_track") == 1 and u.get("current_title") == "V2" and u.get("duration") == 200.0
                    for u in session_updates),
                f"Expected TV track sync in {session_updates}",
            )
            self.assertEqual(len(sent_msgs), 2, f"Expected live append QUEUE_INSERT, got {sent_msgs}")
            self.assertEqual(sent_msgs[1]["type"], "QUEUE_INSERT")
            self.assertEqual(len(sent_msgs[1]["items"]), 1)
            self.assertIn("/track/3/video.mp4", sent_msgs[1]["items"][0]["media"]["contentUrl"])
            self.assertEqual(sent_msgs[1]["items"][0]["media"]["metadata"]["title"], "V4")

    def test_control_server_track_nav_endpoints_return_200(self):
        """Verify POST /next, /prev, and /playlist/jump return 200 JSON without NameError."""
        import http.server
        import threading
        import urllib.request
        from streaming_lan_cast.control import server as srv_mod
        from streaming_lan_cast.control.state import CastStateManager
        from streaming_lan_cast.core.models import TransportProtocol
        from streaming_lan_cast.drivers.player import CastPlayer

        with tempfile.TemporaryDirectory() as td:
            token = "track-nav-test-token"
            ctl_file = os.path.join(td, "proxy_ctl.json")
            holder = {"httpd": None, "port": 0, "mgr": None}
            ready = threading.Event()
            real_http_server = http.server.ThreadingHTTPServer
            orig_serve = real_http_server.serve_forever
            orig_mgr_cls = CastStateManager

            def _make_mgr(*a, **kw):
                mgr = orig_mgr_cls(*a, **kw)
                mgr.update_session(
                    url="https://example.test/1",
                    device="127.0.0.1",
                    name="Hallway",
                    title="Track One",
                    kind=TransportProtocol.CAST,
                    media_url="https://cdn.test/1.mp4",
                    strategy="file-proxy",
                    duration=100.0,
                )
                mgr.append_item(PlaylistItem(
                    index=1,
                    url="https://example.test/2",
                    media_url="https://cdn.test/2.mp4",
                    title="Track Two",
                    duration=200.0,
                ))
                mgr.state.queue_mode = "playlist"
                mgr.set_player(CastPlayer("127.0.0.1"))
                holder["mgr"] = mgr
                return mgr

            def _capture_server(addr, handler_cls):
                holder["httpd"] = real_http_server(("127.0.0.1", 0), handler_cls)
                holder["port"] = holder["httpd"].server_address[1]
                return holder["httpd"]

            def _wrapped_serve(self_srv, *a, **kw):
                ready.set()
                return orig_serve(self_srv, *a, **kw)

            patches = [
                patch.object(srv_mod, "CastStateManager", side_effect=_make_mgr),
                patch("streaming_lan_cast.control.state.PROXY_CTL_FILE", ctl_file),
                patch("streaming_lan_cast.control.state.proxy_alive", return_value=True),
                patch("streaming_lan_cast.control.state.save_cast_state"),
                patch("streaming_lan_cast.core.session_record.read_session", return_value={
                    "local_url": "http://127.0.0.1:8088/track/0/video.mp4",
                    "strategy": "file-proxy",
                }),
                patch.object(srv_mod, "ThreadingHTTPServer", side_effect=_capture_server),
                patch.object(srv_mod.AppLifecycle, "bootstrap"),
                patch.object(srv_mod, "load_or_create_token", return_value=token),
                patch.object(srv_mod, "load_cast_state", return_value={}),
                patch.object(srv_mod, "note_update_outcome"),
                patch("streaming_lan_cast.servers.media_server.start_media_server"),
                patch("streaming_lan_cast.servers.media_server.stop_media_server"),
                patch.object(srv_mod, "update_check_loop"),
                patch.object(srv_mod, "_refresh_ytdlp_loop"),
                patch.object(srv_mod, "_refresh_devices"),
                patch.object(srv_mod, "log"),
                patch.object(real_http_server, "serve_forever", _wrapped_serve),
            ]
            started = []
            t = None
            try:
                for p in patches:
                    p.start()
                    started.append(p)
                t = threading.Thread(target=lambda: srv_mod.serve_control(port=0), daemon=True)
                t.start()
                self.assertTrue(ready.wait(timeout=5.0), "Control server failed to start")

                def _call(path):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{holder['port']}{path}",
                        data=b"{}",
                        method="POST",
                        headers={"X-LanCast-Token": token, "Content-Type": "application/json"},
                    )
                    with urllib.request.urlopen(req, timeout=3.0) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))

                st1, d1 = _call("/playlist/jump?index=1")
                self.assertEqual(st1, 200)
                self.assertTrue(d1["ok"])
                self.assertEqual(d1["current_track"], 1)
                self.assertEqual(d1["title"], "Track Two")

                st2, d2 = _call("/prev")
                self.assertEqual(st2, 200)
                self.assertTrue(d2["ok"])
                self.assertEqual(d2["current_track"], 0)
                self.assertEqual(d2["title"], "Track One")

                st3, d3 = _call("/next")
                self.assertEqual(st3, 200)
                self.assertTrue(d3["ok"])
                self.assertEqual(d3["current_track"], 1)
                self.assertEqual(d3["title"], "Track Two")
            finally:
                if holder["httpd"] is not None:
                    holder["httpd"].shutdown()
                    holder["httpd"].server_close()
                if t is not None:
                    t.join(timeout=3.0)
                for p in reversed(started):
                    p.stop()


if __name__ == "__main__":
    unittest.main()
