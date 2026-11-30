"""media/probe.py: sniffed URLs -> Source, against recorded playlist shapes (no network)."""

import unittest
from unittest import mock

from helper.streaming_lan_cast.media import probe as P

EPORNER = "https://dash-s2.cdn.example/hls/v5/18776347-,240p-av1,720p-av1,2160p-av1,.mp4.urlset"
EPORNER_MASTER = """#EXTM3U
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=246908,RESOLUTION=480x240,FRAME-RATE=30.000,CODECS="av01.0.00M.08,mp4a.40.2"
https://dash-s2.cdn.example/hls/srv5/18776347-240p-av1.mp4/index-v1-a1.m3u8?hash=h&expires=1793851618&ip=1.2.3.4
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=1610208,RESOLUTION=1440x720,FRAME-RATE=60.000,CODECS="av01.0.08M.08,mp4a.40.2"
https://dash-s2.cdn.example/hls/srv5/18776347-720p-av1.mp4/index-v1-a1.m3u8?hash=h&expires=1793851618&ip=1.2.3.4
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=8490774,RESOLUTION=4320x2160,FRAME-RATE=60.000,CODECS="av01.0.16M.08,mp4a.40.2"
https://dash-s2.cdn.example/hls/srv5/18776347-2160p-av1.mp4/index-v1-a1.m3u8?hash=h&expires=1793851618&ip=1.2.3.4
"""
FMP4_VOD = """#EXTM3U
#EXT-X-TARGETDURATION:6
#EXT-X-MAP:URI="init-f7-v1-a1.mp4"
#EXTINF:6.000,
seg-1-f7-v1-a1.m4s
#EXTINF:6.000,
seg-2-f7-v1-a1.m4s
#EXTINF:4.500,
seg-3-f7-v1-a1.m4s
#EXT-X-ENDLIST
"""

BBB_MASTER = """#EXTM3U
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=2149280,CODECS="mp4a.40.2,avc1.64001f",RESOLUTION=1280x720,NAME="720"
url_2/193039199_mp4_h264_aac_hd_7.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=6221600,CODECS="mp4a.40.2,avc1.640028",RESOLUTION=1920x1080,NAME="1080"
url_8/193039199_mp4_h264_aac_fhd_7.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=1149280,CODECS="mp4a.40.2,avc1.64001f",RESOLUTION=640x360,NAME="360"
url_0/193039199_mp4_h264_aac_7.m3u8
"""
TS_VOD = "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\ns1.ts\n#EXTINF:10,\ns2.ts\n#EXT-X-ENDLIST\n"

YT_MASTER = """#EXTM3U
#EXT-X-MEDIA:URI="https://manifest.example/audio/itag/233/index.m3u8",TYPE=AUDIO,GROUP-ID="233",DEFAULT=YES,AUTOSELECT=YES
#EXT-X-STREAM-INF:BANDWIDTH=1300000,CODECS="avc1.4d401f",RESOLUTION=1280x720,FRAME-RATE=30,AUDIO="233"
https://manifest.example/video/itag/136/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4500000,CODECS="avc1.640028",RESOLUTION=1920x1080,FRAME-RATE=30,AUDIO="233"
https://manifest.example/video/itag/137/index.m3u8
"""
TS_LIVE = "#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXT-X-MEDIA-SEQUENCE:100\n" + "".join(
    f"#EXTINF:5.0,\nseg{100 + i}.ts\n" for i in range(6))

MPD = """<?xml version="1.0"?><MPD type="static" mediaPresentationDuration="PT10M">
<Period><AdaptationSet><Representation id="v1" height="1080" width="1920"/><Representation id="v2" height="720"/>
</AdaptationSet></Period></MPD>"""


def _fake_fetch(table):
    def fetch(url, hdr_map=None, timeout=8):
        return table.get(url.split("?")[0])
    return fetch


class TestProbeHls(unittest.TestCase):
    def test_eporner_av1_master_from_sniffed_rendition_and_master(self):
        table = {f"{EPORNER}/master.m3u8": EPORNER_MASTER, f"{EPORNER}/index-f7-v1-a1.m3u8": FMP4_VOD}
        urls = [f"{EPORNER}/index-f7-v1-a1.m3u8?hash=h&expires=1793851618&ip=1.2.3.4",
                f"{EPORNER}/master.m3u8?hash=h&expires=1793851618&ip=1.2.3.4"]
        with mock.patch.object(P, "fetch_playlist", side_effect=_fake_fetch(table)):
            src = P.probe(urls, {"Referer": "https://www.eporner.com/"})
        self.assertEqual(src.protocol, "hls")
        self.assertTrue(src.url.split("?")[0].endswith("/master.m3u8"))
        self.assertEqual([r.quality for r in src.renditions], ["2160p60", "720p60", "240p"])
        self.assertEqual(src.vcodecs, {"av1"})
        self.assertEqual(src.container, "fmp4")          # from the media playlist the player rode
        self.assertTrue(src.is_vod)
        self.assertEqual(src.timeline.duration, 16.5)
        self.assertTrue(src.auth.ip_bound)
        self.assertEqual(src.auth.expires_at, 1793851618.0)
        self.assertEqual(src.renditions[1].label, "720p60 AV1 fMP4")
        self.assertEqual(src.renditions[1].acodec, "aac")

    def test_bbb_master_h264_ts(self):
        base = "https://test-streams.example/x36xhzz"
        table = {f"{base}/x36xhzz.m3u8": BBB_MASTER,
                 f"{base}/url_8/193039199_mp4_h264_aac_fhd_7.m3u8": TS_VOD,
                 f"{base}/url_2/193039199_mp4_h264_aac_hd_7.m3u8": TS_VOD}
        with mock.patch.object(P, "fetch_playlist", side_effect=_fake_fetch(table)):
            src = P.probe([f"{base}/x36xhzz.m3u8"], {})
        self.assertEqual([r.height for r in src.renditions], [1080, 720, 360])
        self.assertEqual(src.vcodecs, {"avc"})
        self.assertEqual(src.container, "ts")
        self.assertTrue(src.is_vod)
        self.assertFalse(src.separate_audio)
        self.assertEqual(src.renditions[0].url, f"{base}/url_8/193039199_mp4_h264_aac_fhd_7.m3u8")

    def test_master_with_separate_audio_rendition_live_window(self):
        table = {"https://manifest.example/master.m3u8": YT_MASTER,
                 "https://manifest.example/video/itag/137/index.m3u8": TS_LIVE}
        with mock.patch.object(P, "fetch_playlist", side_effect=_fake_fetch(table)):
            src = P.probe(["https://manifest.example/master.m3u8"], {})
        self.assertTrue(src.separate_audio)
        self.assertEqual(src.renditions[0].audio_url, "https://manifest.example/audio/itag/233/index.m3u8")
        self.assertTrue(src.is_live)
        self.assertEqual(src.timeline.window_s, 30.0)

    def test_live_chunklist_with_no_master(self):
        table = {"https://live.example/ch/chunklist_b1.m3u8": TS_LIVE}
        with mock.patch.object(P, "fetch_playlist", side_effect=_fake_fetch(table)):
            src = P.probe(["https://live.example/ch/chunklist_b1.m3u8"], {})
        self.assertFalse(src.is_master)
        self.assertEqual(len(src.renditions), 1)
        self.assertTrue(src.is_live)
        self.assertEqual(src.timeline.window_s, 30.0)

    def test_unreadable_media_playlist_leaves_timeline_unknown(self):
        table = {"https://x.example/master.m3u8": BBB_MASTER.replace("url_8/", "https://x.example/v/")}
        with mock.patch.object(P, "fetch_playlist", side_effect=_fake_fetch(table)):
            src = P.probe(["https://x.example/master.m3u8"], {})
        self.assertEqual(src.timeline.kind, "unknown")
        self.assertFalse(src.is_vod)
        self.assertFalse(src.is_live)

    def test_guess_false_reads_only_the_given_playlist(self):
        seen = []

        def fetch(url, hdr_map=None, timeout=8):
            seen.append(url)
            return FMP4_VOD if url.endswith("index-f7-v1-a1.m3u8") else None
        with mock.patch.object(P, "fetch_playlist", side_effect=fetch), \
                mock.patch.object(P, "fetch_head", return_value=("video/mp4", b"....ftypiso6....av01av1C")):
            src = P.probe([f"{EPORNER}/index-f7-v1-a1.m3u8"], {}, guess=False)
        self.assertEqual(seen, [f"{EPORNER}/index-f7-v1-a1.m3u8"])
        self.assertEqual(src.vcodecs, {"av1"})            # from the fMP4 init segment
        self.assertTrue(src.is_vod)


class TestProbeOtherProtocols(unittest.TestCase):
    def test_dash_heights(self):
        with mock.patch.object(P, "fetch_head", return_value=("application/dash+xml", MPD.encode()[:200])), \
                mock.patch.object(P, "fetch_playlist", return_value=MPD):
            src = P.probe(["https://cdn.example/manifest.mpd"], {})
        self.assertEqual(src.protocol, "dash")
        self.assertEqual([r.height for r in src.renditions], [1080, 720])
        self.assertTrue(src.is_vod)

    def test_progressive_file(self):
        with mock.patch.object(P, "fetch_head", return_value=("video/mp4", b"\x00\x00\x00\x20ftypisom")):
            src = P.probe(["https://cdn.example/movie.mp4"], {})
        self.assertEqual(src.protocol, "file")
        self.assertEqual(src.renditions[0].container, "mp4")
        self.assertTrue(src.is_vod)

    def test_html_page_is_classified_as_page_and_not_castable(self):
        with mock.patch.object(P, "fetch_head", return_value=("text/html; charset=utf-8", b"<!DOCTYPE html><html><body>Video page</body></html>")):
            src = P.probe(["https://vimeo.com/76979871"], {})
        self.assertEqual(src.protocol, "page")
        self.assertFalse(src.castable)
        self.assertEqual(src.reason, "not-media")

    def test_m3u8_with_fetch_error_still_counts_as_hls(self):
        with mock.patch.object(P, "fetch_head", side_effect=OSError("connection refused")), \
                mock.patch.object(P, "fetch_playlist", return_value=None):
            src = P.probe(["https://cdn.example/live/stream.m3u8"], {})
        self.assertEqual(src.protocol, "hls")

    def test_no_urls(self):
        src = P.probe([], {})
        self.assertFalse(src.castable)


if __name__ == "__main__":
    unittest.main()
