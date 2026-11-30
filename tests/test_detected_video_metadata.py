"""Tests for detected video quality badges (6K, 5K, etc.), duration discovery, and trailer filtering."""

import json
import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.media.probe import infer_quality_from_url
from helper.streaming_lan_cast.core.engine import _quality_rank


class TestQualityInferenceAndRanking(unittest.TestCase):
    def test_infer_6k_and_5k_vr_urls(self):
        # 6K URLs
        u6k = "https://paidvideos.vrporn.com/media/Full_6K.mp4?secure=abc123xyz"
        self.assertEqual(infer_quality_from_url(u6k), 3160)

        u6k_res = "https://cdn.vrporn.com/6144x3160/video.mp4"
        self.assertEqual(infer_quality_from_url(u6k_res), 3160)

        u6k_token = "https://cdn.example.com/video_6k_180_lr.mp4"
        self.assertEqual(infer_quality_from_url(u6k_token), 3160)

        # 5K URLs
        u5k = "https://paidvideos.vrporn.com/media/Full_5K.mp4?secure=abc123xyz"
        self.assertEqual(infer_quality_from_url(u5k), 2880)

        u5k_res = "https://cdn.vrporn.com/5760x2880/video.mp4"
        self.assertEqual(infer_quality_from_url(u5k_res), 2880)

    def test_infer_standard_qualities(self):
        self.assertEqual(infer_quality_from_url("https://cdn.example.com/clip_8k.mp4"), 4320)
        self.assertEqual(infer_quality_from_url("https://cdn.example.com/video_4k.mp4"), 2160)
        self.assertEqual(infer_quality_from_url("https://cdn.example.com/clip_2160p.mp4"), 2160)
        self.assertEqual(infer_quality_from_url("https://cdn.example.com/stream_1440p.mp4"), 1440)
        self.assertEqual(infer_quality_from_url("https://cdn.example.com/video_1080p.mp4"), 1080)
        self.assertEqual(infer_quality_from_url("https://cdn.example.com/video_720p.mp4"), 720)
        self.assertEqual(infer_quality_from_url("https://cdn.example.com/video_480p.mp4"), 480)

    def test_quality_ranking_order(self):
        qualities = ["720p", "6K", "480p", "8K", "1080p", "5K", "4K", "360p"]
        sorted_quals = sorted(qualities, key=_quality_rank, reverse=True)
        self.assertEqual(sorted_quals, ["8K", "6K", "5K", "4K", "1080p", "720p", "480p", "360p"])

    def test_quality_rank_case_and_formatting(self):
        self.assertEqual(_quality_rank("8k")[0], 4320)
        self.assertEqual(_quality_rank("6k")[0], 3160)
        self.assertEqual(_quality_rank("5k")[0], 2880)
        self.assertEqual(_quality_rank("4k")[0], 2160)
        self.assertEqual(_quality_rank("1080p")[0], 1080)
        self.assertEqual(_quality_rank("720p")[0], 720)


class TestDescribeEndpointEnhancements(unittest.TestCase):
    def test_mvhd_atom_parsing(self):
        # Construct synthetic MP4 header with mvhd box (timescale=1000, duration=1506000 -> 1506.0s / 25:06)
        # mvhd box: [4 bytes size][4 bytes 'mvhd'][1 byte version=0][3 bytes flags=0]
        # [4 bytes creation][4 bytes modification][4 bytes timescale][4 bytes duration]
        mvhd_payload = (
            b"\x00\x00\x00\x6c"  # length = 108
            b"mvhd"              # box type
            b"\x00"              # version 0
            b"\x00\x00\x00"      # flags
            b"\x00\x00\x00\x00"  # creation_time (4 bytes, pos+8..12)
            b"\x00\x00\x00\x00"  # modification_time (4 bytes, pos+12..16)
            b"\x00\x00\x03\xe8"          # timescale = 1000
            + (1506000).to_bytes(4, "big")  # duration = 1506000 (1506.0s = 25m 06s)
        )
        data = b"\x00" * 32 + mvhd_payload + b"\x00" * 100

        pos = data.find(b"mvhd")
        self.assertGreaterEqual(pos, 4)
        version = data[pos + 4]
        self.assertEqual(version, 0)
        ts = int.from_bytes(data[pos + 16:pos + 20], "big")
        dur = int.from_bytes(data[pos + 20:pos + 24], "big")
        self.assertEqual(ts, 1000)
        self.assertEqual(dur, 1506000)
        self.assertEqual(round(dur / ts, 1), 1506.0)


    def test_describe_file_response_with_size_and_dur(self):
        from helper.streaming_lan_cast.control.qualities import describe_stream
        from helper.streaming_lan_cast.core.source import Source, Rendition, Timeline

        mock_src = Source(
            protocol="file",
            url="https://paidvideos.vrporn.com/media/Full_6K.mp4?secure=123",
            castable=True,
            renditions=[Rendition(url="https://paidvideos.vrporn.com/media/Full_6K.mp4", height=3160, id="6K")],
            timeline=Timeline(kind="vod", duration=0.0)
        )

        mock_resp = MagicMock()
        mock_resp.status_code = 206
        mock_resp.headers = {"Content-Range": "bytes 0-8191/9027845120"}  # ~8.4 GB
        mvhd_payload = (
            b"\x00" * 32
            + b"\x00\x00\x00\x6c"
            + b"mvhd\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
            + b"\x00\x00\x03\xe8"
            + (1506000).to_bytes(4, "big")
            + b"\x00" * 100
        )
        mock_resp.read.return_value = mvhd_payload

        with patch("helper.streaming_lan_cast.media.probe.probe", return_value=mock_src):
            with patch("helper.streaming_lan_cast.media.probe.playlist_fetcher") as mock_pf:
                mock_pf.return_value.fetch.return_value = mock_resp
                res = describe_stream("https://paidvideos.vrporn.com/media/Full_6K.mp4?secure=123", {})

        self.assertTrue(res.get("ok"))
        self.assertEqual(res.get("protocol"), "file")
        self.assertEqual(res.get("res"), "6K")
        self.assertEqual(res.get("size"), 9027845120)
        self.assertEqual(res.get("duration"), 1506.0)


if __name__ == "__main__":
    unittest.main()
