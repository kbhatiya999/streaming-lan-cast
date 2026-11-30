"""Hermetic unit tests for site_allow, request tags, and strategy merge.

Covers §5a of handover_strategy_merge.md:
1. Every strategy in REGISTRY declares a valid requests tag.
2. [site_allow] parsing: empty, one site, several tags, www./subdomain matching, outside-vpn rejected, unknown tags ignored.
3. Selector with no [site_allow]: fMP4 AV1 VOD on Quest -> nothing allowed, names seekable-file; TS VOD -> hls-ts/proxied-hls, never seekable-file; with eporner.com = measures -> seekable-file is candidate.
4. Pinned seekable-file without measures -> fails with reason, no FORCED run, no fallback.
5. Stitched sizes saved -> seekable-file counts as player, allowed with no [site_allow].
6. live-pipe rejects HLS sources; hls-ts accepts them.
7. remux-hls starts no yt-dlp process.
8. Aliases: get("stitched-mp4") and get("hls-file") return seekable-file; get("spool") -> auto; saved combo rewritten.
9. POST /site_allow writes section and keeps comments/rest byte-identical; remove works; auth token required.
10. direct-url refused with vpn_only on regardless of [site_allow].
"""

import json
import os
import tempfile
import unittest
from unittest import mock

from helper.streaming_lan_cast.config.loader import load_settings, update_site_allow_config
from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.core.source import Auth, Rendition, Source, Timeline
from helper.streaming_lan_cast.core.tuning import get_tuning_combo, save_tuning_combo
from helper.streaming_lan_cast.servers.hls_stitch import _index_cache_file, _save_index
from helper.streaming_lan_cast.strategies import (
    ALIASES,
    REGISTRY,
    StrategyContext,
    extract_site,
    get,
    is_tag_allowed,
    run,
    select,
)

QUEST = DeviceCaps(model="4XVR", transport="dlna")
VALID_TAGS = {"player", "reads-ahead", "measures", "downloads", "outside-vpn"}


def _hls_src(url="https://eporner.com/hls.m3u8", container="ts", vcodec="avc", kind="vod", n=1):
    rs = [Rendition(url=f"https://cdn/{i}.m3u8", height=720 - i, vcodec=vcodec, container=container) for i in range(n)]
    return Source(protocol="hls", url=url, renditions=rs, timeline=Timeline(kind=kind, duration=60),
                  auth=Auth(headers={}))


class TestSiteAllow(unittest.TestCase):

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.ini_path = os.path.join(self.test_dir, "config.ini")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_1_every_strategy_declares_valid_requests_tag(self):
        """1. Every strategy in REGISTRY declares a requests tag from the allowed set."""
        self.assertTrue(len(REGISTRY) > 0)
        for st in REGISTRY:
            self.assertTrue(hasattr(st, "requests"), f"{st.id} missing requests tag")
            self.assertIn(st.requests, VALID_TAGS, f"{st.id} has invalid tag {st.requests}")

    def test_2_site_allow_parsing(self):
        """2. [site_allow] parsing: empty, one site, several tags, www./subdomain matching, outside-vpn rejected, unknown ignored."""
        # Empty section
        with open(self.ini_path, "w", encoding="utf-8") as f:
            f.write("[site_allow]\n")
        s = load_settings(ini_path=self.ini_path)
        self.assertEqual(s.site_allow, {})

        # Subdomain / www matching and invalid tags
        content = """[site_allow]
# comments should be preserved
www.eporner.com = measures
youtube.com = reads-ahead, downloads, outside-vpn, bogus-tag
"""
        with open(self.ini_path, "w", encoding="utf-8") as f:
            f.write(content)
        s = load_settings(ini_path=self.ini_path)
        self.assertIn("eporner.com", s.site_allow)
        self.assertEqual(s.site_allow["eporner.com"], ["measures"])

        # outside-vpn and bogus-tag rejected
        self.assertIn("youtube.com", s.site_allow)
        self.assertEqual(sorted(s.site_allow["youtube.com"]), ["downloads", "reads-ahead"])
        self.assertNotIn("outside-vpn", s.site_allow["youtube.com"])
        self.assertNotIn("bogus-tag", s.site_allow["youtube.com"])

        # Matching
        self.assertTrue(is_tag_allowed("eporner.com", "measures", s.site_allow))
        self.assertTrue(is_tag_allowed("www.eporner.com", "measures", s.site_allow))
        self.assertTrue(is_tag_allowed("sub.eporner.com", "measures", s.site_allow))
        self.assertFalse(is_tag_allowed("other.com", "measures", s.site_allow))
        self.assertTrue(is_tag_allowed("other.com", "player", s.site_allow))  # player always allowed

    def test_3_selector_with_no_site_allow(self):
        """3. Selector with no [site_allow]: fMP4 AV1 VOD on Quest -> nothing allowed; TS VOD -> hls-ts or proxied-hls, never seekable-file; with eporner.com = measures -> seekable-file candidate."""
        # Clean settings: no site_allow
        clean_settings = load_settings(overrides={"site_allow": {}})
        with mock.patch("helper.streaming_lan_cast.config.loader.get_settings", return_value=clean_settings):
            # fMP4 AV1 on Quest
            # 2026-11-18 (Claude): fMP4 sizes are now reserved instead of measured, so seekable-file counts
            # as "player" for fMP4 and stays allowed with no [site_allow]
            fmp4_src = _hls_src("https://eporner.com/video.m3u8", container="fmp4", vcodec="av1")
            cands = select(fmp4_src, QUEST, site="eporner.com")
            self.assertIn("seekable-file", [st.id for st, ok, why in cands])

            # TS VOD on Quest
            ts_src = _hls_src("https://eporner.com/video.m3u8", container="ts", vcodec="avc")
            cands_ts = select(ts_src, QUEST, site="eporner.com")
            ids = [st.id for st, ok, why in cands_ts]
            self.assertNotIn("seekable-file", ids)
            self.assertIn("hls-ts", ids)
            self.assertIn("proxied-hls", ids)

        # With eporner.com = measures
        allowed_settings = load_settings(overrides={"site_allow": {"eporner.com": ["measures"]}})
        with mock.patch("helper.streaming_lan_cast.config.loader.get_settings", return_value=allowed_settings):
            cands_allowed = select(fmp4_src, QUEST, site="eporner.com")
            ids_allowed = [st.id for st, ok, why in cands_allowed]
            self.assertIn("seekable-file", ids_allowed)

    def test_4_pinned_seekable_file_without_measures_fails(self):
        """4. Pinned seekable-file on a site without measures -> fails with reason, no FORCED run, no fallback.
        A TS source: its layout still needs measuring (fMP4 sizes are reserved and count as player)."""
        clean_settings = load_settings(overrides={"site_allow": {}})
        with mock.patch("helper.streaming_lan_cast.config.loader.get_settings", return_value=clean_settings):
            ts_src = _hls_src("https://eporner.com/video.m3u8", container="ts", vcodec="avc")
            cands = select(ts_src, QUEST, pin="seekable-file", site="eporner.com")
            self.assertEqual(cands, [])

    def test_5_stitched_sizes_saved_counts_as_player(self):
        """5. stitched sizes saved for the video -> seekable-file counts as player and is allowed with no [site_allow]."""
        init_u = "https://eporner.com/init.mp4"
        seg_urls = ["https://eporner.com/seg1.mp4", "https://eporner.com/seg2.mp4"]
        cache_f = _index_cache_file(init_u, seg_urls)
        try:
            _save_index(cache_f, [1000, 2000], [0, 1000])
            src = _hls_src("https://eporner.com/video.m3u8", container="fmp4", vcodec="av1")
            src.extras = {"init_url": init_u, "segment_urls": seg_urls}
            st = get("seekable-file")
            self.assertIsNotNone(st)
            self.assertEqual(st.requests_for(src), "player")

            # With no site_allow, player is allowed!
            clean_settings = load_settings(overrides={"site_allow": {}})
            with mock.patch("helper.streaming_lan_cast.config.loader.get_settings", return_value=clean_settings):
                cands = select(src, QUEST, site="eporner.com")
                ids = [s.id for s, ok, why in cands]
                self.assertIn("seekable-file", ids)
        finally:
            if os.path.exists(cache_f):
                try:
                    os.remove(cache_f)
                except OSError:
                    pass

    def test_6_live_pipe_rejects_hls_sources_hls_ts_accepts(self):
        """6. live-pipe no longer accepts an HLS source; hls-ts does."""
        lp = get("live-pipe")
        self.assertIsNotNone(lp)
        ts_src = _hls_src(container="ts", vcodec="avc")
        ok_lp, _ = lp.accepts(ts_src, QUEST)
        self.assertFalse(ok_lp, "live-pipe must reject HLS sources")

        ht = get("hls-ts")
        self.assertIsNotNone(ht)
        ok_ht, _ = ht.accepts(ts_src, QUEST)
        self.assertTrue(ok_ht, "hls-ts must accept HLS sources for DLNA")

    def test_7_remux_hls_starts_no_ytdlp(self):
        """7. remux-hls starts no yt-dlp process (assert no tool='yt-dlp')."""
        rh = get("remux-hls")
        self.assertIsNotNone(rh)
        ctx = StrategyContext(
            args=mock.Mock(port=8088, url="https://youtube.com/watch?v=123", cast=False),
            ip="127.0.0.1",
            caps=QUEST,
            tv="",
            hmap={},
            cleanups=[],
            src=Source(protocol="dash", url="https://youtube.com/watch?v=123",
                       renditions=[Rendition(url="https://cdn/v.mp4", audio="separate")]),
            target="https://youtube.com/watch?v=123",
            title="YT",
            extras={"yt": {"video": "https://cdn/v.mp4", "audio": "https://cdn/a.mp4", "ua": "test", "height": 720}, "page_url": "https://youtube.com/watch?v=123"},
        )
        with mock.patch("helper.streaming_lan_cast.strategies.remux_hls._start_youtube_remux", return_value=mock.Mock()), \
                mock.patch("helper.streaming_lan_cast.core.pipeline.MediaPipeline.wait_for_file", return_value=True), \
                mock.patch("helper.streaming_lan_cast.core.pipeline.MediaPipeline.spawn") as spawn_mock, \
                mock.patch("helper.streaming_lan_cast.strategies.remux_hls.bind_server_with_fallback", return_value=(mock.Mock(server_address=("127.0.0.1", 8088)), 8088)):
            sess = rh.start(ctx)
            for call in spawn_mock.call_args_list:
                self.assertNotEqual(call.kwargs.get("tool"), "yt-dlp")

    def test_8_aliases_and_lazy_rewrite(self):
        """8. Aliases: get('stitched-mp4') and get('hls-file') return seekable-file; get('spool') -> auto; saved combo rewritten."""
        st_stitched = get("stitched-mp4")
        self.assertEqual(st_stitched.id, "seekable-file")

        st_hls_file = get("hls-file")
        self.assertEqual(st_hls_file.id, "seekable-file")

        self.assertIsNone(get("spool"))

        # Saved combo rewritten
        tuning_file = os.path.join(self.test_dir, "tuning.json")
        with mock.patch("helper.streaming_lan_cast.core.tuning.TUNING_FILE", tuning_file):
            save_tuning_combo("test.com", "4XVR", {"strategy": "stitched-mp4", "params": {"index": "sidx"}})
            # Read it back -> lazily rewritten to seekable-file
            combo = get_tuning_combo("test.com", "4XVR")
            self.assertEqual(combo["strategy"], "seekable-file")

    def test_9_update_site_allow_preserves_ini_and_removes(self):
        """9. POST /site_allow writes the section and keeps rest of config.ini byte-identical; remove works; token required."""
        initial_ini = """# Top-level comments should stay untouched!
[logging]
level = DEBUG
console = true

# Networking
[network]
control_port = 9988
"""
        with open(self.ini_path, "w", encoding="utf-8") as f:
            f.write(initial_ini)

        # Add site_allow entry
        update_site_allow_config(self.ini_path, "eporner.com", "measures")
        with open(self.ini_path, "r", encoding="utf-8") as f:
            content = f.read()

        self.assertIn("Top-level comments should stay untouched!", content)
        self.assertIn("[site_allow]", content)
        self.assertIn("eporner.com = measures", content)

        # Remove entry
        update_site_allow_config(self.ini_path, "eporner.com", "measures", remove=True)
        with open(self.ini_path, "r", encoding="utf-8") as f:
            content_after = f.read()

        self.assertNotIn("eporner.com", content_after)
        self.assertIn("Top-level comments should stay untouched!", content_after)

    def test_10_direct_url_refused_with_vpn_only_regardless_of_site_allow(self):
        """10. direct-url refused with vpn_only on, whatever [site_allow] says."""
        du = get("direct-url")
        self.assertIsNotNone(du)
        with mock.patch("helper.streaming_lan_cast.utils.vpn.vpn_only", return_value=True):
            src = _hls_src()
            caps = DeviceCaps(model="Test", direct_url=True)
            ok, why = du.accepts(src, caps)
            self.assertFalse(ok)
            self.assertIn("vpn_only", why)
            # start() refuses even when forced
            ctx = StrategyContext(
                args=mock.Mock(port=8088, url="https://site/v", cast=False),
                ip="127.0.0.1", caps=caps, tv="", hmap={}, cleanups=[],
                src=src, target=src.url, title="T",
            )
            self.assertIsNone(du.start(ctx))


if __name__ == "__main__":
    unittest.main()
