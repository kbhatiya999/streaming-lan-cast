"""Unit tests for hostile input, malformed tags, and manifest parser resilience."""

import unittest

from helper.streaming_lan_cast.servers.manifest.ast import ManifestAST


class TestManifestResilience(unittest.TestCase):
    """Verifies that the ManifestAST engine does not crash or corrupt state on hostile/malformed inputs."""

    def test_html_captcha_rejection(self):
        """When an upstream proxy or CDN returns an HTML error or CAPTCHA challenge, it is marked invalid."""
        html_input = (
            "<!DOCTYPE html>\n"
            "<html lang='en'>\n"
            "<head><title>Just a moment... Attention Required! | Cloudflare</title></head>\n"
            "<body>\n"
            "  <div>Please complete the security check to access this stream.</div>\n"
            "  <form action='/verify' method='POST'>\n"
            "    <input type='hidden' name='token' value='xyz123'>\n"
            "  </form>\n"
            "</body>\n"
            "</html>"
        )
        ast = ManifestAST.from_string(html_input)
        self.assertFalse(ast.is_valid)
        self.assertEqual(len(ast.segments), 0)
        self.assertEqual(len(ast.variants), 0)
        self.assertEqual(ast.total_duration(), 0.0)

    def test_empty_string_manifest(self):
        """An empty string or whitespace-only manifest is safely recognized as invalid."""
        for empty in ("", "   \n\n\t  ", "\ufeff"):
            ast = ManifestAST.from_string(empty)
            self.assertFalse(ast.is_valid)
            self.assertEqual(len(ast.segments), 0)
            self.assertEqual(ast.total_duration(), 0.0)

    def test_missing_or_corrupted_extinf_duration(self):
        """Malformed or non-numeric #EXTINF durations fall back safely to target_duration without raising ValueError."""
        raw = (
            "#EXTM3U\n"
            "#EXT-X-TARGETDURATION:6\n"
            "#EXTINF:,\n"
            "segment1.ts\n"
            "#EXTINF:garbage_not_a_number,Live Stream\n"
            "segment2.ts\n"
            "#EXTINF:4.5,Valid\n"
            "segment3.ts\n"
        )
        ast = ManifestAST.from_string(raw)
        self.assertTrue(ast.is_valid)
        self.assertEqual(len(ast.segments), 3)

        # First two should fall back to target_duration (6.0)
        self.assertEqual(ast.segments[0].duration, 6.0)
        self.assertEqual(ast.segments[1].duration, 6.0)
        # Third segment parsed normal float
        self.assertEqual(ast.segments[2].duration, 4.5)
        self.assertEqual(ast.total_duration(), 16.5)

    def test_zero_duration_vod_manifest(self):
        """A VOD manifest with 0 segments returns total_duration() 0.0 without divide-by-zero errors."""
        raw = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            "#EXT-X-TARGETDURATION:5\n"
            "#EXT-X-PLAYLIST-TYPE:VOD\n"
            "#EXT-X-ENDLIST\n"
        )
        ast = ManifestAST.from_string(raw)
        self.assertTrue(ast.is_valid)
        self.assertTrue(ast.is_vod)
        self.assertEqual(len(ast.segments), 0)
        self.assertEqual(ast.total_duration(), 0.0)

    def test_malformed_variant_attributes(self):
        """Master playlist variants with malformed BANDWIDTH or RESOLUTION parse gracefully."""
        raw = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=not_an_int,RESOLUTION=no_delimiter\n"
            "variant1.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720,FRAME-RATE=59.94\n"
            "variant2.m3u8\n"
        )
        ast = ManifestAST.from_string(raw)
        self.assertTrue(ast.is_valid)
        self.assertTrue(ast.is_master)
        self.assertEqual(len(ast.variants), 2)

        # Variant 1: defaults for malformed attrs
        self.assertEqual(ast.variants[0].bandwidth, 0)
        self.assertEqual(ast.variants[0].height, 0)
        self.assertEqual(ast.variants[0].uri, "variant1.m3u8")

        # Variant 2: correctly parsed
        self.assertEqual(ast.variants[1].bandwidth, 1500000)
        self.assertEqual(ast.variants[1].height, 720)
        self.assertEqual(ast.variants[1].fps, 60)
        self.assertEqual(ast.variants[1].quality, "720p60")

    def test_manifest_roundtrip_with_arbitrary_metadata_tags(self):
        """Arbitrary HLS tags (e.g. PROGRAM-DATE-TIME, DATERANGE) are preserved across AST parsing."""
        raw = (
            "#EXTM3U\n"
            "#EXT-X-TARGETDURATION:4\n"
            "#EXT-X-PROGRAM-DATE-TIME:2026-11-03T12:00:00.000Z\n"
            "#EXTINF:4.0,\n"
            "seg0.ts\n"
        )
        ast = ManifestAST.from_string(raw)
        self.assertTrue(ast.is_valid)
        tag_names = [t.name for t in ast.tags]
        self.assertIn("EXT-X-PROGRAM-DATE-TIME", tag_names)
        serialized = ast.serialize()
        self.assertIn("#EXT-X-PROGRAM-DATE-TIME:2026-11-03T12:00:00.000Z", serialized)
        self.assertIn("seg0.ts", serialized)


if __name__ == "__main__":
    unittest.main()
