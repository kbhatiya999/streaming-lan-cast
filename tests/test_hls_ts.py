"""hls-ts: an HLS source copied into one MPEG-TS stream for a DLNA renderer whose HLS player fails (4XVR).

The end-to-end test builds a local HLS shaped like hanime.tv (AES-128, segments named .html), serves it on
127.0.0.1, runs the strategy against it, and reads the TS stream back: no network, no device. It needs
ffmpeg/ffprobe and skips without them.
"""

import http.client
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.core.source import Rendition, Source, Timeline
from helper.streaming_lan_cast.strategies import StrategyContext, select
from helper.streaming_lan_cast.strategies.hls_ts import HlsTs, ffmpeg_cmd

QUEST = DeviceCaps(model="4XVR", transport="dlna")
TV_DLNA = DeviceCaps(transport="dlna", hls_vod=True)       # a DLNA TV whose HLS player works
PIXEL = DeviceCaps(model="AirScreen", transport="cast")


def _hls(vcodec="avc", url="https://cdn/master.m3u8"):
    return Source(protocol="hls", url=url, timeline=Timeline(kind="vod", duration=60),
                  renditions=[Rendition(url=url, height=720, vcodec=vcodec, container="ts")])


class TestAccepts(unittest.TestCase):
    def test_quest_profile_prefers_ts(self):
        self.assertTrue(QUEST.hls_prefer_ts)
        ok, _ = HlsTs().accepts(_hls(), QUEST)
        self.assertTrue(ok)

    def test_other_dlna_tv_only_when_forced(self):
        ok, why = HlsTs().accepts(_hls(), TV_DLNA)
        self.assertFalse(ok)
        self.assertIn("force", why)
        self.assertNotIn("hls-ts", [st.id for st, _, _ in select(_hls(), TV_DLNA)])

    def test_not_for_cast_files_or_av1(self):
        self.assertFalse(HlsTs().accepts(_hls(), PIXEL)[0])
        f = Source(protocol="file", url="https://cdn/v.mp4", renditions=[Rendition(url="https://cdn/v.mp4")])
        self.assertFalse(HlsTs().accepts(f, QUEST)[0])
        self.assertFalse(HlsTs().accepts(_hls(vcodec="av1"), QUEST)[0])

    def test_ffmpeg_cmd_copies_and_takes_no_headers(self):
        cmd = ffmpeg_cmd("ffmpeg", "http://127.0.0.1:1/live.m3u8", start_at=90)
        self.assertIn("copy", cmd)
        self.assertEqual(cmd[cmd.index("-allowed_segment_extensions") + 1], "ALL")
        self.assertEqual(cmd[cmd.index("-ss") + 1], "90.000")
        self.assertLess(cmd.index("-ss"), cmd.index("-i"))          # input seek
        self.assertFalse(any("ookie" in c or "eferer" in c for c in cmd))
        self.assertNotIn("-ss", ffmpeg_cmd("ffmpeg", "u", start_at=0))


class TestHlsFileLayout(unittest.TestCase):
    def test_plain_size_from_ciphertext(self):
        from helper.streaming_lan_cast.servers.hls_file import plain_size
        self.assertEqual(plain_size(901664), 901648)        # the hanime segment measured on 2026-11-07
        self.assertEqual(plain_size(188 * 16 + 16), 188 * 16)

    def test_live_fmp4_and_sample_aes_are_refused(self):
        from helper.streaming_lan_cast.servers.hls_file import NotServable, parse_media_playlist
        with self.assertRaises(NotServable):
            parse_media_playlist("#EXTM3U\n#EXTINF:4,\na.ts\n", "https://h/")            # no ENDLIST: live
        with self.assertRaises(NotServable):
            parse_media_playlist('#EXTM3U\n#EXT-X-MAP:URI="i.mp4"\n#EXTINF:4,\na.m4s\n#EXT-X-ENDLIST\n', "https://h/")
        with self.assertRaises(NotServable):
            parse_media_playlist('#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k"\n#EXTINF:4,\na.ts\n#EXT-X-ENDLIST\n', "https://h/")

    def test_iv_defaults_to_the_sequence_number(self):
        from helper.streaming_lan_cast.servers.hls_file import parse_media_playlist
        segs = parse_media_playlist('#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:7\n#EXT-X-KEY:METHOD=AES-128,URI="k.bin"\n'
                                    '#EXTINF:4,\na.html\n#EXTINF:4,\nb.html\n#EXT-X-ENDLIST\n', "https://h/x/")
        self.assertEqual(segs[1].iv, (8).to_bytes(16, "big"))
        self.assertEqual(segs[0].key_url, "https://h/x/k.bin")


class TestSeekByRecast(unittest.TestCase):
    def test_vod_declares_seek_by_recast_with_offset(self):
        self.assertEqual(HlsTs().provides(_hls()).seek, "vod")
        live = Source(protocol="hls", url="u", timeline=Timeline(kind="live"))
        self.assertEqual(HlsTs().provides(live).seek, "none")

    def test_byte_mode_seeks_by_dlna_not_recast(self):
        """Owner, 2026-11-18: 'make seek seek not recast'. With a length (byte mode) the session is one
        seekable file: seeks are DLNA Seeks, a start time is the resume seek, positions are absolute."""
        src = _hls()                                   # 60 s, no declared bandwidth -> estimated
        ctx = StrategyContext(args=mock.Mock(port=0, cast=False, start_at=754.0), ip="127.0.0.1", caps=QUEST,
                              tv="127.0.0.1", hmap={}, cleanups=[], src=src, target=src.url, title="t",
                              rendition=src.renditions[0])
        with mock.patch("helper.streaming_lan_cast.strategies.hls_ts.make_hls_proxy",
                        return_value=http.server.BaseHTTPRequestHandler):
            sess = HlsTs().start(ctx)
        try:
            self.assertTrue(sess.is_vod)
            self.assertEqual(sess.extra, {"seek_via": "", "t_offset": 0.0})
            self.assertIn("DLNA.ORG_OP=01", sess.meta)
        finally:
            sess.cleanup()

    def test_session_extra_carries_offset(self):
        src = _hls()
        src.timeline.duration = 0                      # unknown length: the live-style stream, seek = re-cast
        ctx = StrategyContext(args=mock.Mock(port=0, cast=False, start_at=754.0), ip="127.0.0.1", caps=QUEST,
                              tv="127.0.0.1", hmap={}, cleanups=[], src=src, target=src.url, title="t",
                              rendition=src.renditions[0])
        with mock.patch("helper.streaming_lan_cast.strategies.hls_ts.make_hls_proxy",
                        return_value=http.server.BaseHTTPRequestHandler):
            sess = HlsTs().start(ctx)
        try:
            self.assertEqual(sess.extra, {"seek_via": "recast", "t_offset": 754.0})
            self.assertFalse(sess.is_vod)      # so the DLNA driver never sends the renderer a Seek
        finally:
            sess.cleanup()

    def test_control_server_seek_recasts_at_the_time(self):
        """/seek (and /rewind?seek=1) on an hls-ts session re-casts through /tune with start_at."""
        from helper.streaming_lan_cast.control.server import serve_control
        from helper.streaming_lan_cast.core import session_record
        handler_cls = None

        def fake_server_init(addr, handler):
            nonlocal handler_cls
            handler_cls = handler
            server = MagicMock()
            server.serve_forever.side_effect = lambda: None
            return server

        with tempfile.TemporaryDirectory() as td:
            sess_file = os.path.join(td, "session.json")
            with patch("helper.streaming_lan_cast.control.server.ThreadingHTTPServer", side_effect=fake_server_init), \
                 patch("signal.signal"), patch("threading.Thread"), \
                 patch("threading.current_thread", return_value=MagicMock()), \
                 patch("helper.streaming_lan_cast.control.server.AppLifecycle.bootstrap"), \
                 patch("helper.streaming_lan_cast.control.server.load_or_create_token", return_value="t"), \
                 patch("helper.streaming_lan_cast.control.server.load_cast_state", return_value={}), \
                 patch("helper.streaming_lan_cast.control.server.spawn_proxy"), \
                 patch.object(session_record, "SESSION_FILE", sess_file), \
                 patch("helper.streaming_lan_cast.control.server.log"):
                serve_control(port=9997)
                h = MagicMock()
                h._seek_by_recast = lambda t: handler_cls._seek_by_recast(h, t)

                # a normal DLNA VOD (proxied-hls): not ours, the renderer is asked to Seek
                session_record.write_session(pid=1, strategy="proxied-hls", seek="vod")
                self.assertFalse(handler_cls._seek_by_recast(h, 100))
                h._tune.assert_not_called()

                session_record.write_session(pid=1, strategy="hls-ts", seek="vod", seek_via="recast", t_offset=0.0)
                handler_cls._seek(h, {"pos": ["754.5"]})
                h._tune.assert_called_once()
                body = json.loads(h._tune.call_args[0][1])
                self.assertEqual(body["strategy"], "hls-ts")
                self.assertEqual(body["start_at"], 754.5)


FF, FP = shutil.which("ffmpeg"), shutil.which("ffprobe")


@unittest.skipUnless(FF and FP, "needs ffmpeg and ffprobe")
class TestEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="hls-ts-test-")
        d = cls.dir
        with open(os.path.join(d, "k.bin"), "wb") as f:
            f.write(b"0123456701234567")
        # key info: URI written into the playlist, local key path
        with open(os.path.join(d, "k.info"), "w") as f:
            f.write("k.bin\n" + os.path.join(d, "k.bin") + "\n")
        subprocess.run([FF, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25",
                        "-f", "lavfi", "-i", "sine=frequency=440", "-t", "6", "-c:v", "libx264", "-g", "25",
                        "-c:a", "aac", "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod",
                        "-hls_key_info_file", os.path.join(d, "k.info"),
                        "-hls_segment_filename", os.path.join(d, "%04d-x.html"), os.path.join(d, "index.m3u8")],
                       check=True, timeout=60)
        handler = lambda *a, **k: http.server.SimpleHTTPRequestHandler(*a, directory=d, **k)  # noqa: E731
        http.server.SimpleHTTPRequestHandler.log_message = lambda *a: None
        cls.origin = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=cls.origin.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.origin.server_address[1]}/index.m3u8"

    @classmethod
    def tearDownClass(cls):
        cls.origin.shutdown()
        cls.origin.server_close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def test_hls_file_is_one_seekable_file(self):
        """hls-file: the same AES-128 .html HLS as one file with a length and byte ranges (what a seek asks for)."""
        from helper.streaming_lan_cast.strategies.hls_file import HlsFileStrategy
        src = _hls(url=self.url)
        ctx = StrategyContext(args=mock.Mock(port=0, cast=False, start_at=-1), ip="127.0.0.1", caps=QUEST,
                              tv="127.0.0.1", hmap={"Referer": "https://site/"}, cleanups=[], src=src,
                              target=self.url, title="t", rendition=src.renditions[0])
        sess = HlsFileStrategy().start(ctx)
        self.assertIsNotNone(sess)
        try:
            self.assertTrue(sess.is_vod)
            self.assertIn('duration="0:00:06', sess.meta)
            url = sess.local_url
            req = urllib.request.Request(url, method="HEAD")
            with urllib.request.urlopen(req, timeout=30) as r:
                size = int(r.headers["Content-Length"])
                self.assertEqual(r.headers["Accept-Ranges"], "bytes")
            with urllib.request.urlopen(url, timeout=60) as r:
                whole = r.read()
            self.assertEqual(len(whole), size)
            self.assertEqual(size % 188, 0)
            self.assertTrue(all(whole[i] == 0x47 for i in range(0, size, 188)))   # every packet in step
            for a, b in ((size // 3, size // 3 + 1048575), (size - 5000, size - 1), (0, 187)):
                rq = urllib.request.Request(url, headers={"Range": f"bytes={a}-{b}"})
                with urllib.request.urlopen(rq, timeout=60) as r:
                    self.assertEqual(r.status, 206)
                    self.assertEqual(r.headers["Content-Range"], f"bytes {a}-{min(b, size - 1)}/{size}")
                    self.assertEqual(r.read(), whole[a:min(b, size - 1) + 1])
            out = os.path.join(self.dir, "file.ts")
            with open(out, "wb") as f:
                f.write(whole)
            info = subprocess.run([FP, "-v", "error", "-show_entries", "format=duration:stream=codec_name",
                                   "-of", "csv=p=0", out], capture_output=True, text=True, timeout=30).stdout.split()
            self.assertIn("h264", info)
            self.assertIn("aac", info)
            self.assertAlmostEqual(float(info[-1]), 6.0, delta=0.6)
        finally:
            sess.cleanup()

    def test_byte_mode_answers_ranges_with_time_seeks(self):
        """A finished video with a known bandwidth is offered as a file: byte ranges become time seeks
        (4XVR seeks this way and reads near the end for the length), and a probe doesn't end the main
        stream."""
        src = _hls(url=self.url)
        src.renditions[0].bandwidth = 400_000
        src.timeline.duration = 6.0                       # the fixture's real length
        ctx = StrategyContext(args=mock.Mock(port=0, cast=False, start_at=-1), ip="127.0.0.1", caps=QUEST,
                              tv="127.0.0.1", hmap={}, cleanups=[], src=src, target=self.url, title="t",
                              rendition=src.renditions[0])
        sess = HlsTs().start(ctx)
        try:
            url = f"http://127.0.0.1:{sess.httpd.server_address[1]}/live.ts"
            with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=30) as r:
                size = int(r.headers["Content-Length"])
                self.assertEqual(r.headers["Accept-Ranges"], "bytes")
                self.assertIn("DLNA.ORG_OP=01", r.headers["contentFeatures.dlna.org"])
            self.assertAlmostEqual(size, src.timeline.duration * 400_000 / 8 * 1.05, delta=2000)
            main = urllib.request.urlopen(urllib.request.Request(url, headers={"Range": "bytes=0-"}), timeout=60)
            self.assertEqual(main.status, 206)
            first = main.read(188 * 10)
            self.assertEqual(first[0], 0x47)
            # the end probe, while the main stream is open
            a = size - 50_000
            with urllib.request.urlopen(urllib.request.Request(url, headers={"Range": f"bytes={a}-{size - 1}"}),
                                        timeout=60) as r:
                self.assertEqual(r.status, 206)
                self.assertEqual(r.headers["Content-Range"], f"bytes {a}-{size - 1}/{size}")
                tail = r.read()
            self.assertLessEqual(len(tail), 50_000)          # never past the promised length
            self.assertTrue(tail and tail[0] == 0x47)
            # the end piece keeps the source's timestamps (-copyts): a renderer reading the start and the
            # end works out the real length, not "a few seconds"
            tp = os.path.join(self.dir, "tail.ts")
            with open(tp, "wb") as f:
                f.write(tail)
            st = subprocess.run([FP, "-v", "error", "-show_entries", "format=start_time", "-of", "csv=p=0", tp],
                                capture_output=True, text=True, timeout=30).stdout.strip()
            self.assertGreater(float(st), 3.0)
            try:                                              # the main stream was not killed by the probe
                rest = main.read()
            except http.client.IncompleteRead as e:           # the real stream is shorter than the estimate
                rest = e.partial
            main.close()
            self.assertGreater(len(first) + len(rest), 50_000)
            whole = first + rest
            # reading on from where a read stopped gets the same bytes (4XVR: head, end check, continue)
            k = 100_000
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={"Range": f"bytes={k}-"}),
                                            timeout=60) as r:
                    cont = r.read()
            except http.client.IncompleteRead as e:
                cont = e.partial
            self.assertEqual(cont[:50_000], whole[k:k + 50_000])
            # beyond the end
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(urllib.request.Request(url, headers={"Range": f"bytes={size + 10}-"}),
                                       timeout=30)
            self.assertEqual(cm.exception.code, 416)
        finally:
            sess.cleanup()

    def test_aes128_html_segments_come_out_as_ts(self):
        with open(os.path.join(self.dir, "index.m3u8")) as f:
            pl = f.read()
        self.assertIn("METHOD=AES-128", pl)
        self.assertIn(".html", pl)
        src = _hls(url=self.url)
        src.timeline.duration = 0                      # the live-style path (byte mode has its own test)
        cleanups = []
        ctx = StrategyContext(args=mock.Mock(port=0, cast=False, start_at=-1), ip="127.0.0.1", caps=QUEST,
                              tv="127.0.0.1", hmap={"Referer": "https://site/"}, cleanups=cleanups, src=src,
                              target=self.url, title="t", rendition=src.renditions[0])
        sess = HlsTs().start(ctx)
        try:
            self.assertFalse(sess.is_vod)
            self.assertIn("videoBroadcast", sess.meta)                # the live-TS DIDL that played on the Quest
            self.assertNotIn(":0/", sess.local_url)
            url = f"http://127.0.0.1:{sess.httpd.server_address[1]}/live.ts"
            with urllib.request.urlopen(url, timeout=60) as r:
                self.assertEqual(r.headers.get("Content-Type"), "video/mp2t")
                body = r.read()
            self.assertGreater(len(body), 50_000)
            self.assertEqual(body[0], 0x47)                         # MPEG-TS sync byte: decrypted and remuxed
            out = os.path.join(self.dir, "out.ts")
            with open(out, "wb") as f:
                f.write(body)
            probe = subprocess.run([FP, "-v", "error", "-show_entries", "stream=codec_name", "-of", "csv=p=0", out],
                                   capture_output=True, text=True, timeout=30).stdout.split()
            self.assertIn("h264", probe)
            self.assertIn("aac", probe)
        finally:
            sess.cleanup()


if __name__ == "__main__":
    unittest.main()
