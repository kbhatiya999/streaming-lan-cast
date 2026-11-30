"""media/renditions.py: one place for every quality decision, against the device's limits."""

import unittest
from unittest import mock

from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.core.source import Rendition, Source
from helper.streaming_lan_cast.media.renditions import (
    bounded_request,
    choose,
    filter_master,
    ladder,
    playable,
    streamlink_selection,
)

PIXEL = DeviceCaps(model="AirScreen")      # avc/vp9, max 720p
QUEST = DeviceCaps(model="4XVR")           # avc/hevc/av1, no height limit


def _src(*rs):
    return Source(protocol="hls", url="https://x/master.m3u8", renditions=list(rs))


BBB = _src(Rendition(url="1080", height=1080, vcodec="avc", bandwidth=6), Rendition(url="720", height=720, vcodec="avc", bandwidth=2),
           Rendition(url="360", height=360, vcodec="avc", bandwidth=1))
EPORNER = _src(*[Rendition(url=str(h), height=h, fps=60 if h >= 720 else 30, vcodec="av1") for h in (2160, 1440, 1080, 720, 480, 240)])
MIXED = _src(Rendition(url="av1-1080", height=1080, vcodec="av1", bandwidth=3),
             Rendition(url="avc-1080", height=1080, vcodec="avc", bandwidth=5),
             Rendition(url="avc-720", height=720, vcodec="avc", bandwidth=2))


class TestPlayable(unittest.TestCase):
    def test_limits(self):
        self.assertEqual(playable(Rendition(height=1080, vcodec="avc"), PIXEL), (False, "taller than this device's 720p limit"))
        self.assertEqual(playable(Rendition(height=720, vcodec="av1"), PIXEL), (False, "this device doesn't decode AV1"))
        self.assertEqual(playable(Rendition(height=2160, vcodec="av1"), QUEST), (True, ""))
        self.assertTrue(playable(Rendition(height=0, vcodec=""), PIXEL)[0])     # unknown counts as playable


class TestChoose(unittest.TestCase):
    def test_best_respects_the_device(self):
        self.assertEqual(choose(BBB, PIXEL).rendition.url, "720")
        self.assertEqual(choose(BBB, QUEST).rendition.url, "1080")

    def test_explicit_pick_above_the_limit_is_honoured_but_flagged(self):
        c = choose(BBB, PIXEL, "1080p")
        self.assertEqual(c.rendition.url, "1080")
        self.assertTrue(c.forced)
        self.assertIn("720p limit", c.notes[-1])

    def test_missing_height_takes_the_nearest_playable_below(self):
        c = choose(BBB, PIXEL, "480p")
        self.assertEqual(c.rendition.url, "360")
        self.assertFalse(c.forced)

    def test_codec_preference_at_the_same_height(self):
        self.assertEqual(choose(MIXED, QUEST, "1080p").rendition.url, "avc-1080")     # most compatible first
        self.assertEqual(choose(MIXED, QUEST, "1080p", prefer=("av1", "avc")).rendition.url, "av1-1080")

    def test_nothing_playable_still_casts_something_with_a_note(self):
        c = choose(EPORNER, PIXEL)
        self.assertIsNotNone(c.rendition)
        self.assertIn("nothing is playable", c.notes[-1])

    def test_id_request_and_unknown_id(self):
        src = _src(Rendition(url="a", height=720, vcodec="avc", id="itag:136"),
                   Rendition(url="b", height=480, vcodec="avc", id="itag:135"))
        self.assertEqual(choose(src, PIXEL, "itag:135").rendition.url, "b")
        c = choose(src, PIXEL, "itag:247")
        self.assertEqual(c.rendition.url, "a")
        self.assertIn("isn't offered", c.notes[0])

    def test_fps_label_request(self):
        self.assertEqual(choose(EPORNER, QUEST, "720p60").rendition.url, "720")

    def test_accept_restricts_absolutely(self):
        c = choose(MIXED, QUEST, "best", accept=lambda r: r.vcodec == "av1")
        self.assertEqual(c.rendition.url, "av1-1080")
        self.assertEqual(choose(MIXED, QUEST, accept=lambda r: False).rendition, None)


class TestLadder(unittest.TestCase):
    def test_lists_everything_with_reasons(self):
        rows = ladder(BBB, PIXEL)
        self.assertEqual([r["quality"] for r in rows], ["1080p", "720p", "360p"])
        self.assertFalse(rows[0]["playable"])
        self.assertTrue(rows[1]["playable"])

    def test_playable_codec_wins_at_the_same_quality(self):
        rows = ladder(_src(Rendition(height=720, vcodec="av1"), Rendition(height=720, vcodec="avc")), PIXEL)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["playable"])


class TestFilterMaster(unittest.TestCase):
    MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=6,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2"
1080.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2,RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2"
720.m3u8
"""

    def test_drops_what_the_device_cant_play(self):
        text, dropped = filter_master(self.MASTER, PIXEL)
        self.assertNotIn("1080.m3u8", text)
        self.assertIn("720.m3u8", text)
        self.assertEqual(dropped, ["1080p H.264"])

    def test_never_empties_the_master(self):
        only_1080 = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=6,RESOLUTION=1920x1080\n1080.m3u8\n"
        self.assertEqual(filter_master(only_1080, PIXEL), (only_1080, []))

    def test_no_limits_no_change(self):
        self.assertEqual(filter_master(self.MASTER, QUEST)[1], [])


class TestUnlistedLadders(unittest.TestCase):
    def test_bounded_request(self):
        self.assertEqual(bounded_request("best", PIXEL), "720p")
        self.assertEqual(bounded_request("1080p", PIXEL), "720p")
        self.assertEqual(bounded_request("480p", PIXEL), "480p")
        self.assertEqual(bounded_request("best", QUEST), "best")

    def test_streamlink_selection(self):
        self.assertEqual(streamlink_selection("best", PIXEL), ("best", ["--stream-sorting-excludes", ">720p60,>780p"]))
        self.assertEqual(streamlink_selection("480p", QUEST), ("480p60,480p,480p30,best", []))
        self.assertEqual(streamlink_selection("best", QUEST), ("best", []))

    def test_streamlink_sorting_excludes_preserves_60fps_and_drops_above(self):
        import logging
        orig_l2n = dict(logging._levelToName)
        orig_n2l = dict(logging._nameToLevel)
        try:
            from streamlink.plugin.plugin import Plugin, stream_sorting_filter
            from streamlink.plugins.youtube import YouTube
            from streamlink.plugins.twitch import Twitch
        except ImportError:
            self.skipTest("streamlink not installed")
        finally:
            logging._levelToName.clear()
            logging._levelToName.update(orig_l2n)
            logging._nameToLevel.clear()
            logging._nameToLevel.update(orig_n2l)

        candidates = ["1080p60", "1080p", "720p60", "720p", "480p60", "480p", "360p"]

        # Max height 720: >720p60,>780p
        _, opts_720 = streamlink_selection("best", PIXEL)
        exprs_720 = opts_720[1].split(",")
        for cls in (Plugin, YouTube, Twitch):
            survived = list(candidates)
            for expr in exprs_720:
                flt = stream_sorting_filter(expr, cls.stream_weight)
                survived = [c for c in survived if flt(c)]
            self.assertEqual(survived, ["720p60", "720p", "480p60", "480p", "360p"],
                             f"{cls.__name__} failed to preserve 720p60 or drop 1080p with max_h=720")

        # Max height 480: >480p60,>540p
        caps_480 = mock.Mock(max_height=480, vcodecs={"avc"})
        _, opts_480 = streamlink_selection("best", caps_480)
        exprs_480 = opts_480[1].split(",")
        for cls in (Plugin, YouTube, Twitch):
            survived = list(candidates)
            for expr in exprs_480:
                flt = stream_sorting_filter(expr, cls.stream_weight)
                survived = [c for c in survived if flt(c)]
            self.assertEqual(survived, ["480p60", "480p", "360p"],
                             f"{cls.__name__} failed to preserve 480p60 or drop 720p/1080p with max_h=480")


if __name__ == "__main__":
    unittest.main()
