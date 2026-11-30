"""Phase 0 (unified_source_strategy_plan.md): the UI stops offering what the cast ignores, and the
helper reports what it actually applies."""

import json
import os
import tempfile
import unittest
from unittest import mock

from helper.streaming_lan_cast.core.profile import low_latency_marks
from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.core.codecs import codec_family as _codec_family
from helper.streaming_lan_cast.media.probe import hls_video_codecs
from helper.streaming_lan_cast.utils.network import _redact_url

EPORNER_MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=246908,RESOLUTION=480x240,CODECS="av01.0.00M.08,mp4a.40.2"
https://cdn.example/240p/index-v1-a1.m3u8?hash=x
#EXT-X-STREAM-INF:BANDWIDTH=1610208,RESOLUTION=1440x720,CODECS="av01.0.08M.08,mp4a.40.2"
https://cdn.example/720p/index-v1-a1.m3u8?hash=x
"""

MIXED_MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2"
a.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2,RESOLUTION=3840x2160,CODECS="hvc1.2.4.L153,mp4a.40.2"
b.m3u8
"""


class TestLowLatencyMarks(unittest.TestCase):
    def test_airscreen_keeps_normal_live_buffer(self):
        self.assertEqual(low_latency_marks(DeviceCaps(model="AirScreen"), "test"), [])

    def test_other_receivers_ride_the_edge(self):
        self.assertEqual(low_latency_marks(DeviceCaps(model="4XVR"), "test"), ["ll=1"])
        self.assertEqual(low_latency_marks(DeviceCaps(), "test"), ["ll=1"])


class TestRedactUrl(unittest.TestCase):
    def test_keeps_parameter_names_hides_values(self):
        out = _redact_url("https://cdn.example/a/index.m3u8?hash=SECRET&expires=123&ip=1.2.3.4")
        self.assertEqual(out, "https://cdn.example/a/index.m3u8?hash=…&expires=…&ip=…")
        self.assertNotIn("SECRET", out)

    def test_unsigned_url_unchanged(self):
        self.assertEqual(_redact_url("https://cdn.example/a.m3u8"), "https://cdn.example/a.m3u8")


class TestCodecProbe(unittest.TestCase):
    def test_codec_family_names_match_profiles(self):
        self.assertEqual(_codec_family("av01.0.08M.08"), "av1")
        self.assertEqual(_codec_family("avc1.64001f"), "avc")
        self.assertEqual(_codec_family("hvc1.2.4.L153"), "hevc")
        self.assertEqual(_codec_family("vp09.00.40.08"), "vp9")
        self.assertEqual(_codec_family("mp4a.40.2"), "")

    def test_master_codecs(self):
        self.assertEqual(hls_video_codecs("https://cdn.example/master.m3u8", {}, text=EPORNER_MASTER), {"av1"})
        self.assertEqual(hls_video_codecs("https://x/m.m3u8", {}, text=MIXED_MASTER), {"avc", "hevc"})

    def test_unknown_is_empty_not_unsupported(self):
        ts_media = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nseg1.ts\n#EXT-X-ENDLIST\n"
        self.assertEqual(hls_video_codecs("https://x/m.m3u8", {}, text=ts_media), set())
        with mock.patch("helper.streaming_lan_cast.media.probe.fetch_playlist", return_value=None):
            self.assertEqual(hls_video_codecs("https://x/m.m3u8", {}), set())


class TestCastNotice(unittest.TestCase):
    def test_warning_is_not_fatal(self):
        from helper.streaming_lan_cast.utils import state
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "err.json")
            with mock.patch.object(state, "PROXY_ERR_FILE", path):
                state.write_cast_notice("can't decode AV1")
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        self.assertFalse(data["fatal"])
        self.assertEqual(data["msg"], "can't decode AV1")


class TestSessionRecord(unittest.TestCase):
    """The worker's record of what it serves replaces the seekable/nolive/strategy marker files."""

    def _run(self, session, args):
        from helper.streaming_lan_cast.core import engine, session_record
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "session.json")
            with mock.patch.object(session_record, "SESSION_FILE", path):
                engine._publish_session(session, getattr(args, "source_obj", None), args)
                return session_record.read_session()

    def test_vod_session_offers_seek(self):
        sess = mock.Mock(is_vod=True, strategy="stitched-mp4", rendition="", forced=False, duration=600.0)
        args = mock.Mock(source_obj=None, handoff={"rendition": "2160p60 AV1 fMP4", "forced": False}, strategy="")
        rec = self._run(sess, args)
        self.assertEqual((rec["seek"], rec["strategy"], rec["rendition"]), ("vod", "stitched-mp4", "2160p60 AV1 fMP4"))
        self.assertEqual(rec["duration"], 600.0)

    def test_live_session_has_no_seek(self):
        sess = mock.Mock(is_vod=False, strategy="proxied-hls", rendition="", forced=False, duration=0)
        rec = self._run(sess, mock.Mock(source_obj=None, handoff={}, strategy=""))
        self.assertEqual(rec["seek"], "none")

    def test_a_new_worker_replaces_the_old_record(self):
        from helper.streaming_lan_cast.core import session_record
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "session.json")
            with mock.patch.object(session_record, "SESSION_FILE", path):
                session_record.write_session(pid=1, strategy="a", forced=True)
                session_record.write_session(pid=2, strategy="b")
                rec = session_record.read_session()
                self.assertEqual(rec["strategy"], "b")
                self.assertNotIn("forced", rec)
                session_record.clear_session()
                self.assertIsNone(session_record.read_session())


class TestSourceHandoff(unittest.TestCase):
    def test_worker_loads_and_removes_the_handoff(self):
        from helper.streaming_lan_cast.core import engine
        from helper.streaming_lan_cast.core.source import Rendition, Source, Timeline
        src = Source(protocol="hls", url="https://x/master.m3u8", timeline=Timeline(kind="vod"),
                     renditions=[Rendition(url="https://x/720.m3u8", height=720, vcodec="avc")])
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "source.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"source": src.to_dict(), "target": "https://x/720.m3u8", "quality": "720p",
                           "rendition": "720p H.264", "forced": False}, f)
            args = mock.Mock(source=path, media_url="", quality="best")
            engine._load_handoff(args, {"Referer": "https://site/"})
            self.assertFalse(os.path.exists(path))          # signed URLs don't linger on disk
        self.assertEqual(args.media_url, "https://x/720.m3u8")
        self.assertEqual(args.quality, "720p")
        self.assertEqual(args.source_obj.auth.headers, {"Referer": "https://site/"})
        self.assertTrue(args.source_obj.is_vod)

    def test_no_handoff_means_probe(self):
        from helper.streaming_lan_cast.core import engine
        args = mock.Mock(source="", media_url="https://x/a.m3u8")
        engine._load_handoff(args, {})
        self.assertIsNone(args.source_obj)
        self.assertEqual(args.media_url, "https://x/a.m3u8")


if __name__ == "__main__":
    unittest.main()
