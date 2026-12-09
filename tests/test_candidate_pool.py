"""Unit tests for CandidatePool and deobfuscation resolution."""

import unittest
from unittest import mock
from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.media.candidates import CandidatePool
from helper.streaming_lan_cast.sites.astala import AstalaPlugin


class DummyResponse:
    def __init__(self, status_code, headers=None, body=b""):
        self.status_code = status_code
        self.headers = headers or {}
        self._body = body
    def read(self, n=-1):
        return self._body if n < 0 else self._body[:n]
    def close(self):
        pass


class TestCandidatePool(unittest.TestCase):
    def test_add_candidates_and_deduplication(self):
        pool = CandidatePool()
        pool.add_candidates(["https://example.com/1.m3u8", "https://example.com/2.m3u8"])
        pool.add_candidates("https://example.com/1.m3u8")  # duplicate
        self.assertEqual(pool.candidates, ["https://example.com/1.m3u8", "https://example.com/2.m3u8"])

    def test_ladder_ranking(self):
        pool = CandidatePool()
        caps = DeviceCaps(model="generic")
        ladder = {
            "720": "https://example.com/720.m3u8",
            "1080": "https://example.com/1080.m3u8",
            "480": "https://example.com/480.m3u8",
        }
        picked = pool.add_ladder(ladder, caps, quality="1080p")
        self.assertEqual(picked, "https://example.com/1080.m3u8")
        self.assertEqual(pool.candidates[0], "https://example.com/1080.m3u8")

    def test_deobfuscation_on_probe_failure(self):
        plugin = AstalaPlugin()
        pool = CandidatePool(site_plugin=plugin)
        raw_url = "https://cdn.astalavr.com/video.mp4?token=123456"
        pool.add_candidates([raw_url])

        deob_url = plugin.deobfuscate_url(raw_url)

        # Mock fetcher to fail raw_url (403) and succeed on deob_url (200)
        fetcher = mock.MagicMock()
        def mock_fetch(url, **kwargs):
            if url == raw_url:
                return DummyResponse(403)
            return DummyResponse(200)
        fetcher.fetch.side_effect = mock_fetch

        with mock.patch("helper.streaming_lan_cast.media.candidates.probe_source") as mock_probe:
            mock_src = mock.MagicMock()
            mock_src.url = deob_url
            mock_src.castable = True
            mock_probe.return_value = mock_src

            chosen_url, src, from_page = pool.resolve_best_playable(fetcher=fetcher)
            self.assertEqual(chosen_url, deob_url)
            self.assertTrue(from_page)
            self.assertEqual(src, mock_src)

    def test_html_login_gate_skipped_and_hls_probes_media(self):
        pool = CandidatePool()
        login_mp4 = "https://www.eporner.com/dload/abc/2160/video.mp4"
        hls_master = "https://cdn.eporner.com/hls/master.m3u8"
        pool.add_candidates([login_mp4, hls_master])

        fetcher = mock.MagicMock()
        def mock_fetch(url, **kwargs):
            if url == login_mp4:
                return DummyResponse(200, {"Content-Type": "text/html; charset=utf-8"}, b"<!DOCTYPE html><html><title>Login</title>")
            return DummyResponse(200, {"Content-Type": "application/vnd.apple.mpegurl"}, b"#EXTM3U\n")
        fetcher.fetch.side_effect = mock_fetch

        with mock.patch("helper.streaming_lan_cast.media.candidates.probe_source") as mock_probe:
            mock_src = mock.MagicMock()
            mock_src.url = hls_master
            mock_src.castable = True
            mock_probe.return_value = mock_src

            chosen_url, src, from_page = pool.resolve_best_playable(fetcher=fetcher)
            self.assertEqual(chosen_url, hls_master)
            self.assertTrue(from_page)
            mock_probe.assert_called_once()
            self.assertTrue(mock_probe.call_args.kwargs.get("probe_media"))

    def test_classify_url_rejects_html_with_mp4_extension(self):
        from helper.streaming_lan_cast.media import probe as P
        with mock.patch.object(P, "fetch_head", return_value=("text/html; charset=utf-8", b"<!DOCTYPE html><html>")):
            kind, is_vod, container, ll = P.classify_url("https://www.eporner.com/dload/abc/2160/video.mp4", {})
            self.assertEqual(kind, "page")

    def test_filter_candidate_urls_poltava_daemon_log_set(self):
        from helper.streaming_lan_cast.media.candidates import filter_candidate_urls
        page_url = "https://vrporn.com/advanced-student-from-poltava/"
        urls = [
            "https://cdns.vrporn.com/videos/pov-raee-ripleys-interview-turns-into-a-wild-bareback-session/free_6k.mp4?ttl=1&token=a",
            "https://freevideos.vrporn.com/01a208b7-6bad-7200-a83a-f027aa116aaa/Trailer_6K.mp4",
            "https://freevideos.vrporn.com/01a208b7-6bad-7200-a83a-f027aa116aaa/Preview_250p.mp4",
            "https://cdns.vrporn.com/videos/parisian-style-in-las-vegas-new/parisian_style_in_las_vegas_new_SD__np_fuckp.mp4",
            "https://cdns.vrporn.com/videos/advanced-student-from-poltava/advanced_student_from_poltava_HD__p_fuckpass.mp4",
            "https://cdns.vrporn.com/videos/advanced-student-from-poltava/advanced_student_from_poltava_4K__p_fuckpass.mp4",
            "https://cdns.vrporn.com/videos/advanced-student-from-poltava/advanced_student_from_poltava_5K_p_fuckpassv.mp4",
            "https://mcdnds.vrporn.com/original/FuckPassVR/Advanced_Student_From_Poltava_VixiRafi_8K_or.mp4",
        ]
        filtered = filter_candidate_urls(urls, page_url=page_url)
        self.assertEqual(
            filtered,
            [
                "https://cdns.vrporn.com/videos/advanced-student-from-poltava/advanced_student_from_poltava_HD__p_fuckpass.mp4",
                "https://cdns.vrporn.com/videos/advanced-student-from-poltava/advanced_student_from_poltava_4K__p_fuckpass.mp4",
                "https://cdns.vrporn.com/videos/advanced-student-from-poltava/advanced_student_from_poltava_5K_p_fuckpassv.mp4",
                "https://mcdnds.vrporn.com/original/FuckPassVR/Advanced_Student_From_Poltava_VixiRafi_8K_or.mp4",
            ],
        )

    def test_resolve_best_playable_rejects_300mb_teaser_for_5gb_full_video(self):
        pool = CandidatePool(page_url="https://example.com/watch/my-full-video")
        teaser_6k = "https://cdn.example.com/video_6k.mp4"
        full_5k = "https://cdn.example.com/video_5k.mp4"
        pool.add_candidates([teaser_6k, full_5k])

        fetcher = mock.MagicMock()
        def mock_fetch(url, **kwargs):
            if url == teaser_6k:
                return DummyResponse(206, {"Content-Type": "video/mp4", "Content-Range": "bytes 0-100/314572800"}, b"\x00\x00\x00\x18ftyp")
            return DummyResponse(206, {"Content-Type": "video/mp4", "Content-Range": "bytes 0-100/5368709120"}, b"\x00\x00\x00\x18ftyp")
        fetcher.fetch.side_effect = mock_fetch

        with mock.patch("helper.streaming_lan_cast.media.candidates.probe_source") as mock_probe:
            mock_src = mock.MagicMock()
            mock_src.url = full_5k
            mock_src.castable = True
            mock_probe.return_value = mock_src

            chosen_url, src, from_page = pool.resolve_best_playable(fetcher=fetcher)
            self.assertEqual(chosen_url, full_5k)
            self.assertTrue(from_page)
            mock_probe.assert_called_once()
            self.assertEqual(mock_probe.call_args[0][0], [full_5k])


if __name__ == "__main__":
    unittest.main()
