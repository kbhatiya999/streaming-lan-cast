"""Unit tests for the Manifest AST engine (ast, rewriter, variants, crypto)."""

import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.servers.manifest import (
    HlsSegment,
    HlsTag,
    HlsVariant,
    KeyCache,
    ManifestAST,
    absolutize_mpd,
    codec_family,
    extract_query_param,
    fetch_key,
    master_url_candidates,
    mpd_filter_height,
    mpd_video_heights,
    parse_key_tag,
    parse_master_variants,
    prefer_h264_codec,
    rewrite_key_tag,
    rewrite_manifest,
)


SAMPLE_MEDIA_PLAYLIST = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:100
#EXT-X-KEY:METHOD=AES-128,URI="https://auth.stream.com/key.bin",IV=0x12345678
#EXTINF:6.0,
segment_100.ts?token=abc+def==
#EXTINF:5.5,
segment_101.ts?token=ghi+jkl==
#EXT-X-ENDLIST
"""

SAMPLE_MASTER_PLAYLIST = """#EXTM3U
#EXT-X-VERSION:4
#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720,FRAME-RATE=30.000,CODECS="avc1.4d401f,mp4a.40.2"
720p/prog_index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720,FRAME-RATE=30.000,CODECS="av01.0.08M.08,mp4a.40.2"
720p_av1/prog_index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1920x1080,FRAME-RATE=60.000,CODECS="avc1.64002a,mp4a.40.2"
1080p/prog_index.m3u8
"""


class TestManifestAST(unittest.TestCase):
    def test_media_playlist_ast(self):
        ast = ManifestAST.from_string(SAMPLE_MEDIA_PLAYLIST)
        self.assertFalse(ast.is_master)
        self.assertTrue(ast.is_vod)
        self.assertEqual(ast.target_duration, 6.0)
        self.assertEqual(ast.media_sequence, 100)
        self.assertEqual(len(ast.segments), 2)

        s0 = ast.segments[0]
        self.assertEqual(s0.uri, "segment_100.ts?token=abc+def==")
        self.assertEqual(s0.duration, 6.0)
        self.assertEqual(s0.sequence_number, 100)
        self.assertIsNotNone(s0.key_tag)
        self.assertEqual(s0.key_tag.attrs.get("METHOD"), "AES-128")

        s1 = ast.segments[1]
        self.assertEqual(s1.uri, "segment_101.ts?token=ghi+jkl==")
        self.assertEqual(s1.duration, 5.5)
        self.assertEqual(s1.sequence_number, 101)

        self.assertAlmostEqual(ast.total_duration(), 11.5)

    def test_master_playlist_ast(self):
        ast = ManifestAST.from_string(SAMPLE_MASTER_PLAYLIST)
        self.assertTrue(ast.is_master)
        self.assertEqual(len(ast.variants), 3)

        v_top = ast.variants[2]
        self.assertEqual(v_top.height, 1080)
        self.assertEqual(v_top.fps, 60)
        self.assertEqual(v_top.quality, "1080p60")
        self.assertEqual(v_top.vcodec, "h264")

    def test_tag_parsing(self):
        tag = HlsTag.parse_line('#EXT-X-KEY:METHOD=AES-128,URI="https://keys/1.bin",IV=0x01')
        self.assertEqual(tag.name, "EXT-X-KEY")
        self.assertEqual(tag.attrs["METHOD"], "AES-128")
        self.assertEqual(tag.attrs["URI"], "https://keys/1.bin")
        self.assertEqual(tag.attrs["IV"], "0x01")


class TestManifestRewriter(unittest.TestCase):
    def test_rewrite_manifest(self):
        base = "https://cdn.stream.com/live/"
        rewritten = rewrite_manifest(SAMPLE_MEDIA_PLAYLIST, base)

        # Check segments are proxied
        self.assertIn("/p?u=https%3A%2F%2Fcdn.stream.com%2Flive%2Fsegment_100.ts%3Ftoken%3Dabc%2Bdef%3D%3D", rewritten)
        # Check key URI is proxied
        self.assertIn('URI="/p?u=https%3A%2F%2Fauth.stream.com%2Fkey.bin"', rewritten)

    def test_extract_query_param(self):
        path = "/p?u=https%3A//test.com/seg.ts&token=abc+def/123=="
        # Standard parse_qs turns + into space; extract_query_param must preserve +
        tokens = extract_query_param(path, "token")
        self.assertEqual(tokens, ["abc+def/123=="])

    def test_absolutize_mpd(self):
        mpd = '<MPD><Period><AdaptationSet><Representation id="1"/></AdaptationSet></Period></MPD>'
        abs_mpd = absolutize_mpd(mpd, "https://dash.example.com/manifest.mpd")
        self.assertIn("<BaseURL>https://dash.example.com/manifest.mpd</BaseURL>", abs_mpd)


class TestManifestVariants(unittest.TestCase):
    def test_codec_family(self):
        self.assertEqual(codec_family("avc1.4d401f,mp4a.40.2"), "h264")
        self.assertEqual(codec_family("hvc1.1.6.L93.B0"), "hevc")
        self.assertEqual(codec_family("av01.0.08M.08"), "av1")
        self.assertEqual(codec_family("vp09.00.50.08"), "vp9")
        self.assertEqual(codec_family("mp4a.40.2"), "")

    def test_parse_master_variants_h264_preference(self):
        variants = parse_master_variants("https://cdn.example.com/master.m3u8", SAMPLE_MASTER_PLAYLIST)
        # 720p has two renditions: H.264 (1200k) and AV1 (1500k).
        # H.264 should be preferred despite lower bitrate because _VCODEC_ORDER ranks h264 > av1 for receivers!
        v720 = [v for v in variants if v["height"] == 720][0]
        self.assertEqual(v720["vcodec"], "h264")
        self.assertEqual(v720["url"], "https://cdn.example.com/720p/prog_index.m3u8")

    def test_prefer_h264_codec_url_and_dict(self):
        url = "https://cdn.com/stream.m3u8?codec=av1&res=1080"
        self.assertEqual(prefer_h264_codec(url), "https://cdn.com/stream.m3u8?codec=h264&res=1080")

        ladder = {
            720: "https://cdn.com/720.m3u8?codec=av1",
            1080: "https://cdn.com/1080.m3u8?codec=av1",
        }
        pick = prefer_h264_codec(ladder, "1080p")
        self.assertEqual(pick["height"], 1080)
        self.assertEqual(pick["url"], "https://cdn.com/1080.m3u8?codec=h264")


class TestManifestCrypto(unittest.TestCase):
    def test_parse_and_rewrite_key_tag(self):
        raw_tag = '#EXT-X-KEY:METHOD=AES-128,URI="key.php?id=99",IV=0x01'
        attrs = parse_key_tag(raw_tag)
        self.assertIsNotNone(attrs)
        self.assertEqual(attrs["METHOD"], "AES-128")
        self.assertEqual(attrs["URI"], "key.php?id=99")

        rewritten = rewrite_key_tag(raw_tag, "https://secure.example.com/hls/")
        self.assertIn('URI="/p?u=https%3A%2F%2Fsecure.example.com%2Fhls%2Fkey.php%3Fid%3D99"', rewritten)

    def test_key_cache(self):
        cache = KeyCache(ttl=10.0)
        self.assertIsNone(cache.get("https://keys/1.bin"))

        key_bytes = b"1234567890abcdef"
        cache.put("https://keys/1.bin", key_bytes)
        self.assertEqual(cache.get("https://keys/1.bin"), key_bytes)

        cache.clear()
        self.assertIsNone(cache.get("https://keys/1.bin"))


if __name__ == "__main__":
    unittest.main()
