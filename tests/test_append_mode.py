"""Tests for Appended Mode: virtual multi-source concatenating playlist engine."""

import json
import os
import unittest
import urllib.parse
from unittest.mock import MagicMock, patch

from streaming_lan_cast.core.playlist import (
    AppendedPlaylist,
    PlaylistItem,
    PlaylistSegment,
    parse_hls_manifest_segments,
)
from streaming_lan_cast.control.state import CastStateManager
from streaming_lan_cast.core.enums import TransportProtocol


class TestAppendedPlaylist(unittest.TestCase):
    """Unit tests for the AppendedPlaylist data structures and manifest generator."""

    def test_single_item(self):
        pl = AppendedPlaylist()
        it0 = PlaylistItem(
            url="https://site-a.com/video1.m3u8",
            media_url="https://cdn-a.com/stream1.m3u8",
            title="Video 1",
            duration=3600.0,
            headers={"Referer": "https://site-a.com"},
        )
        idx = pl.append(it0)
        self.assertEqual(idx, 0)
        self.assertEqual(pl.count, 1)
        self.assertEqual(pl.total_duration, 3600.0)
        self.assertEqual(it0.start_time, 0.0)
        self.assertEqual(it0.end_time, 3600.0)

    def test_multi_item_timeline_and_durations(self):
        pl = AppendedPlaylist()
        # Item 0: 1 hour (3600s)
        pl.append(PlaylistItem(title="Video 1", duration=3600.0))
        # Item 1: 1 hour (3600s)
        pl.append(PlaylistItem(title="Video 2", duration=3600.0))
        # Item 2: 30 minutes (1800s)
        pl.append(PlaylistItem(title="Video 3", duration=1800.0))

        self.assertEqual(pl.count, 3)
        self.assertEqual(pl.total_duration, 9000.0)  # 2.5 hours

        self.assertEqual(pl.items[0].start_time, 0.0)
        self.assertEqual(pl.items[0].end_time, 3600.0)

        self.assertEqual(pl.items[1].start_time, 3600.0)
        self.assertEqual(pl.items[1].end_time, 7200.0)

        self.assertEqual(pl.items[2].start_time, 7200.0)
        self.assertEqual(pl.items[2].end_time, 9000.0)

    def test_boundary_seeking_and_local_offset_mapping(self):
        pl = AppendedPlaylist()
        pl.append(PlaylistItem(title="Video 1", duration=3600.0))
        pl.append(PlaylistItem(title="Video 2", duration=3600.0))
        pl.append(PlaylistItem(title="Video 3", duration=1800.0))

        # At start
        it, offset = pl.get_item_at(0.0)
        self.assertEqual(it.title, "Video 1")
        self.assertEqual(offset, 0.0)

        # Midway through Video 1 (30 minutes in)
        it, offset = pl.get_item_at(1800.0)
        self.assertEqual(it.title, "Video 1")
        self.assertEqual(offset, 1800.0)

        # Right before boundary of Video 1
        it, offset = pl.get_item_at(3599.9)
        self.assertEqual(it.title, "Video 1")
        self.assertAlmostEqual(offset, 3599.9, places=1)

        # Exact boundary between Video 1 and Video 2
        it, offset = pl.get_item_at(3600.0)
        self.assertEqual(it.title, "Video 2")
        self.assertEqual(offset, 0.0)

        # Seeking across boundary into Video 2 (1 hour 15 minutes = 4500s)
        it, offset = pl.get_item_at(4500.0)
        self.assertEqual(it.title, "Video 2")
        self.assertEqual(offset, 900.0)  # 15 minutes into Video 2

        # Seeking into Video 3 (2 hours 5 minutes = 7500s)
        it, offset = pl.get_item_at(7500.0)
        self.assertEqual(it.title, "Video 3")
        self.assertEqual(offset, 300.0)  # 5 minutes into Video 3

        # Clamped past the end
        it, offset = pl.get_item_at(12000.0)
        self.assertEqual(it.title, "Video 3")
        self.assertEqual(offset, 1800.0)  # clamped to Video 3 duration

    def test_large_scale_100_videos(self):
        """User requirement: 'say 100s of videos from different sources and all become seekable as a single video'."""
        pl = AppendedPlaylist()
        # Add 100 videos with alternating 600s (10m) and 1200s (20m) durations
        expected_total = 0.0
        for i in range(100):
            dur = 600.0 if (i % 2 == 0) else 1200.0
            expected_total += dur
            pl.append(PlaylistItem(
                title=f"Episode {i+1}",
                url=f"https://source-{i%5}.com/ep_{i+1}",
                duration=dur,
                headers={"Referer": f"https://source-{i%5}.com"},
            ))

        self.assertEqual(pl.count, 100)
        self.assertEqual(pl.total_duration, expected_total)

        # Verify binary search lookup across random points
        # Point in Episode 50 (index 49)
        ep49 = pl.items[49]
        mid_ep49 = ep49.start_time + 150.0
        it, local_t = pl.get_item_at(mid_ep49)
        self.assertEqual(it.title, "Episode 50")
        self.assertEqual(it.index, 49)
        self.assertEqual(local_t, 150.0)

        # Boundary of last episode (index 99)
        ep100 = pl.items[99]
        it, local_t = pl.get_item_at(ep100.start_time + 45.0)
        self.assertEqual(it.title, "Episode 100")
        self.assertEqual(local_t, 45.0)

    def test_hls_manifest_generation_with_discontinuities(self):
        pl = AppendedPlaylist()
        it0 = PlaylistItem(
            title="Part 1",
            duration=12.0,
            segments=[
                PlaylistSegment(url="https://cdn1.com/seg0.ts", duration=6.0),
                PlaylistSegment(url="https://cdn1.com/seg1.ts", duration=6.0),
            ]
        )
        it1 = PlaylistItem(
            title="Part 2",
            duration=12.0,
            segments=[
                PlaylistSegment(url="https://cdn2.com/seg0.ts", duration=6.0),
                PlaylistSegment(url="https://cdn2.com/seg1.ts", duration=6.0),
            ]
        )
        pl.append(it0)
        pl.append(it1)

        manifest = pl.generate_hls_manifest(base_proxy_url="http://127.0.0.1:8088")
        self.assertIn("#EXTM3U", manifest)
        self.assertIn("#EXT-X-VERSION:3", manifest)
        self.assertIn("#EXT-X-PLAYLIST-TYPE:EVENT", manifest)

        # Verify discontinuity tag separates the two parts
        self.assertIn("#EXT-X-DISCONTINUITY", manifest)
        lines = manifest.splitlines()

        # Part 1 segments appear before discontinuity
        disc_index = lines.index("#EXT-X-DISCONTINUITY")
        part1_seg_lines = [i for i, ln in enumerate(lines) if "item/0/seg" in ln]
        part2_seg_lines = [i for i, ln in enumerate(lines) if "item/1/seg" in ln]

        self.assertTrue(all(idx < disc_index for idx in part1_seg_lines))
        self.assertTrue(all(idx > disc_index for idx in part2_seg_lines))
        self.assertIn("#EXT-X-ENDLIST", manifest)

    def test_hls_manifest_encryption_and_init_handling(self):
        pl = AppendedPlaylist()
        # Item 0 has AES-128
        it0 = PlaylistItem(
            title="Encrypted Item",
            duration=6.0,
            segments=[
                PlaylistSegment(url="https://cdn.com/seg0.ts", duration=6.0, method="AES-128", key_url="https://cdn.com/key.bin"),
            ]
        )
        # Item 1 is unencrypted with fMP4 init
        it1 = PlaylistItem(
            title="fMP4 Item",
            duration=6.0,
            init_url="https://cdn.com/init.mp4",
            segments=[
                PlaylistSegment(url="https://cdn.com/seg1.m4s", duration=6.0),
            ]
        )
        pl.append(it0)
        pl.append(it1)

        manifest = pl.generate_hls_manifest("")
        self.assertIn("#EXT-X-VERSION:6", manifest)
        self.assertIn('#EXT-X-KEY:METHOD=AES-128,URI="/item/0/key"', manifest)
        self.assertIn("#EXT-X-DISCONTINUITY", manifest)
        self.assertIn('#EXT-X-MAP:URI="/item/1/init.mp4"', manifest)
        self.assertIn('#EXT-X-KEY:METHOD=NONE', manifest)


class TestParseHlsManifestSegments(unittest.TestCase):
    """Tests parsing raw media playlists into PlaylistSegment objects."""

    def test_parse_segments(self):
        sample = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:100
#EXTINF:6.000,
segment100.ts
#EXTINF:5.200,
segment101.ts
#EXT-X-ENDLIST
"""
        init_url, segs = parse_hls_manifest_segments(sample, "https://cdn.example.com/live/")
        self.assertEqual(init_url, "")
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0].url, "https://cdn.example.com/live/segment100.ts")
        self.assertEqual(segs[0].duration, 6.0)
        self.assertEqual(segs[1].url, "https://cdn.example.com/live/segment101.ts")
        self.assertEqual(segs[1].duration, 5.2)

    def test_parse_fmp4_init(self):
        sample = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-MAP:URI="init.mp4"
#EXTINF:4.000,
chunk1.m4s
"""
        init_url, segs = parse_hls_manifest_segments(sample, "https://cdn.example.com/hls/")
        self.assertEqual(init_url, "https://cdn.example.com/hls/init.mp4")
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0].url, "https://cdn.example.com/hls/chunk1.m4s")


class TestCastStateManagerAppend(unittest.TestCase):
    """Tests CastStateManager playlist synchronization and state snapshotting."""

    def test_update_session_initializes_playlist(self):
        mgr = CastStateManager()
        mgr.update_session(
            url="https://site.com/video1",
            device="192.168.1.50",
            name="Living Room TV",
            title="Video 1",
            duration=3600.0,
        )
        self.assertEqual(mgr.playlist.count, 1)
        self.assertEqual(mgr.state.duration, 3600.0)
        self.assertEqual(mgr.state.playlist_count, 1)
        snap = mgr.state.to_snap()
        self.assertEqual(snap["duration"], 3600.0)
        self.assertEqual(snap["playlist_count"], 1)

    def test_append_item_updates_timeline_duration(self):
        mgr = CastStateManager()
        mgr.update_session(
            url="https://site.com/video1",
            title="Movie Part 1",
            duration=3600.0,
        )
        # Append second video
        it2 = PlaylistItem(
            url="https://site2.com/video2",
            title="Movie Part 2",
            duration=3600.0,
        )
        idx = mgr.append_item(it2)
        self.assertEqual(idx, 1)
        self.assertEqual(mgr.playlist.count, 2)
        self.assertEqual(mgr.state.duration, 7200.0)  # 2 hours combined
        self.assertEqual(mgr.state.playlist_count, 2)
        self.assertIn("(+1 more)", mgr.state.title)

        snap = mgr.state.to_snap()
        self.assertEqual(snap["duration"], 7200.0)
        self.assertEqual(snap["playlist_count"], 2)
        self.assertEqual(len(snap["playlist"]), 2)

    def test_reset_clears_playlist(self):
        mgr = CastStateManager()
        mgr.update_session(url="https://site.com/video1", duration=3600.0)
        mgr.append_item(PlaylistItem(url="https://site.com/video2", duration=1800.0))
        self.assertEqual(mgr.playlist.count, 2)

        mgr.reset()
        self.assertEqual(mgr.playlist.count, 0)
        self.assertEqual(mgr.state.duration, 0.0)
        self.assertEqual(mgr.state.playlist_count, 1)
        self.assertEqual(mgr.state.playlist, [])


class TestHlsProxyAppend(unittest.TestCase):
    """Integration test for make_hls_proxy handling dynamic /append requests and concatenated manifests."""

    def setUp(self):
        from streaming_lan_cast.config import PLAYLIST_FILE
        if os.path.exists(PLAYLIST_FILE):
            try:
                os.remove(PLAYLIST_FILE)
            except OSError:
                pass

    def tearDown(self):
        from streaming_lan_cast.config import PLAYLIST_FILE
        if os.path.exists(PLAYLIST_FILE):
            try:
                os.remove(PLAYLIST_FILE)
            except OSError:
                pass

    def test_proxy_dynamic_append_manifest_and_segments(self):
        import io
        from streaming_lan_cast.servers.hls_proxy import make_hls_proxy

        sample_manifest = """#EXTM3U
#EXT-X-VERSION:3
#EXTINF:6.0,
seg0.ts
#EXTINF:6.0,
seg1.ts
#EXT-X-ENDLIST
"""
        mock_pacer = MagicMock()
        mock_pacer.is_null = True

        handler_cls = make_hls_proxy(
            "https://cdn.example.com/stream.m3u8",
            {"Referer": "https://example.com"},
            tv="192.168.1.50",
            pacer=mock_pacer,
        )

        handler = handler_cls.__new__(handler_cls)
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = {}
        handler.requestline = "GET /live.m3u8 HTTP/1.1"
        handler.request_version = "HTTP/1.1"
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.wfile = io.BytesIO()

        # Simulate first GET /live.m3u8 with initial manifest
        handler._serve_m3u8(sample_manifest, "https://cdn.example.com/")

        # Now simulate POST /append with second video item (duration 12.0s, 2 segments)
        handler.path = "/append"
        append_data = {
            "url": "https://second-site.com/video2",
            "media_url": "https://cdn2.example.com/part2.m3u8",
            "title": "Part 2",
            "duration": 12.0,
            "headers": {"Referer": "https://second-site.com"},
            "segments": [
                {"url": "https://cdn2.example.com/p2_seg0.ts", "duration": 6.0},
                {"url": "https://cdn2.example.com/p2_seg1.ts", "duration": 6.0},
            ],
        }
        body_bytes = json.dumps(append_data).encode("utf-8")
        handler.headers = {"Content-Length": str(len(body_bytes))}
        handler.rfile = io.BytesIO(body_bytes)
        handler.wfile = io.BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()

        handler.do_POST()
        handler.send_response.assert_called_with(200)

        # Now simulate subsequent GET /live.m3u8: must contain concatenated playlist with discontinuity
        handler.wfile = io.BytesIO()
        handler.path = "/live.m3u8?mode=append"
        handler._serve_m3u8(sample_manifest, "https://cdn.example.com/")
        output_manifest = handler.wfile.getvalue().decode("utf-8")

        self.assertIn("#EXT-X-DISCONTINUITY", output_manifest)
        self.assertIn("/item/0/seg/0", output_manifest)
        self.assertIn("/item/1/seg/0", output_manifest)
        self.assertIn("#EXT-X-ENDLIST", output_manifest)


class TestControlServerAppend(unittest.TestCase):
    """Integration test for the control server /append endpoint and state synchronization."""

    def test_control_server_append_to_active_cast(self):
        state_mgr = CastStateManager()
        state_mgr.reset()
        state_mgr.update_session(
            url="https://site-a.com/ep1",
            device="192.168.1.100",
            name="Test TV",
            title="Episode 1",
            duration=3600.0,
        )
        state_mgr.state.alive = True

        new_item = PlaylistItem(
            index=1,
            url="https://site-b.com/ep2",
            media_url="https://site-b.com/ep2",
            title="Episode 2",
            duration=3600.0,
        )
        idx = state_mgr.append_item(new_item)

        self.assertEqual(idx, 1)
        self.assertEqual(state_mgr.playlist.count, 2)
        self.assertEqual(state_mgr.state.duration, 7200.0)
        self.assertIn("(+1 more)", state_mgr.state.title)

        # Check snap
        snap = state_mgr.state.to_snap()
        self.assertEqual(snap["duration"], 7200.0)
        self.assertEqual(snap["playlist_count"], 2)
        self.assertEqual(len(snap["playlist"]), 2)


class TestVirtualChapters(unittest.TestCase):
    """Test QuickTime/Nero chapter injection into MP4 init fragments for 4XVR."""

    def test_chpl_box_generation_and_moov_injection(self):
        import struct
        from streaming_lan_cast.servers.hls_stitch import build_chpl_box, inject_chapters_into_moov

        chapters = [
            (0.0, "Taxi Driver"),
            (1105.0, "Pure Taboo"),
        ]
        udta_box = build_chpl_box(chapters)
        self.assertTrue(udta_box.startswith(struct.pack(">I4s", len(udta_box), b"udta")))
        self.assertIn(b"chpl", udta_box)
        self.assertIn(b"Taxi Driver", udta_box)
        self.assertIn(b"Pure Taboo", udta_box)

        # Mock ftyp and moov
        ftyp = struct.pack(">I4s", 16, b"ftyp") + b"isom\x00\x00\x02\x00"
        moov_inner = b"mvhd_test_payload"
        moov = struct.pack(">I4s", 8 + len(moov_inner), b"moov") + moov_inner
        trailing = b"sidx_mock_data"
        init = ftyp + moov + trailing

        injected = inject_chapters_into_moov(init, chapters)
        self.assertEqual(len(injected), len(init) + len(udta_box))
        self.assertTrue(injected.startswith(ftyp))
        self.assertTrue(injected.endswith(trailing))
        self.assertIn(b"chpl", injected)


if __name__ == "__main__":
    unittest.main()
