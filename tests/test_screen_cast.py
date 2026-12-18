"""Tests for Tab / Screen Cast ingest hub, strategy routing, HTTP endpoints, and live ffmpeg output."""

import http.server
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

from helper.streaming_lan_cast.config import DLNA_LIVE_CF, MIME
from helper.streaming_lan_cast.control.pipeline import (
    CandidateSelectionStage,
    CastContext,
    NormalizeRequestStage,
    SourceResolutionStage,
    TuningResolutionStage,
)
from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.core.source import Source, Timeline
from helper.streaming_lan_cast.servers.screen_server import (
    ScreenIngestHub,
    ScreenSession,
    build_screen_ffmpeg_cmd,
    choose_screen_bitrate,
    start_screen_hls,
    start_screen_ts,
)
from helper.streaming_lan_cast.strategies import StrategyContext, get, select
from helper.streaming_lan_cast.utils import _ffmpeg_bin


class TestScreenIngestHub(unittest.TestCase):
    def test_preserves_init_chunk_across_tail_eviction_and_closes_cleanly(self):
        sess = ScreenSession("s1", max_queue_chunks=3, max_queue_bytes=12)
        sess.push(b"INIT_HDR")
        sess.push(b"C1__")
        sess.push(b"C2__")
        sess.push(b"C3__")
        sess.push(b"C4__")

        out = []

        def _reader():
            for chunk in sess.wait_and_iter(idle_timeout=2.0, chunk_timeout=2.0):
                out.append(chunk)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        time.sleep(0.1)
        sess.push(b"TAIL")
        sess.close("done")
        t.join(timeout=2.0)

        self.assertGreaterEqual(len(out), 2)
        self.assertEqual(out[0], b"INIT_HDR")
        self.assertEqual(out[-1], b"TAIL")
        self.assertFalse(sess.push(b"AFTER"))

    def test_hub_stop_and_stop_all(self):
        hub = ScreenIngestHub()
        s1 = hub.create(title="A", width=1920, height=1080)
        s2 = hub.create(title="B", width=1280, height=720)
        self.assertEqual(len(hub.list_status()), 2)
        self.assertTrue(hub.stop(s1.sid, "user"))
        self.assertTrue(s1.closed)
        self.assertFalse(s2.closed)
        self.assertEqual(hub.stop_all("shutdown"), 1)
        self.assertTrue(s2.closed)


class TestScreenFfmpegAndStrategy(unittest.TestCase):
    def test_bitrate_and_resolution_preservation(self):
        self.assertEqual(choose_screen_bitrate(3840, 2160)[0], "16000k")
        self.assertEqual(choose_screen_bitrate(2560, 1440)[0], "12000k")
        self.assertEqual(choose_screen_bitrate(1920, 1080)[0], "8000k")
        self.assertEqual(choose_screen_bitrate(1280, 720)[0], "5000k")
        self.assertEqual(choose_screen_bitrate(640, 360)[0], "3500k")

        with mock.patch(
            "helper.streaming_lan_cast.servers.screen_server._select_h264_encoder",
            return_value="libx264",
        ):
            cmd_hls = build_screen_ffmpeg_cmd(
                "/usr/bin/ffmpeg",
                "http://127.0.0.1:9988/screen/pull?sid=x",
                width=1920,
                height=1080,
                fps=30,
                max_height=0,
                out_format="hls",
                out_target="/tmp/out/index.m3u8",
            )
        joined = " ".join(cmd_hls)
        self.assertIn("-map 0:a?", joined)
        self.assertIn("scale=trunc(iw/2)*2:trunc(ih/2)*2", joined)
        self.assertIn("8000k", joined)
        self.assertIn("-f hls", joined)

        with mock.patch(
            "helper.streaming_lan_cast.servers.screen_server._select_h264_encoder",
            return_value="libx264",
        ):
            cmd_capped = build_screen_ffmpeg_cmd(
                "/usr/bin/ffmpeg",
                "http://127.0.0.1:9988/screen/pull?sid=y",
                width=3840,
                height=2160,
                fps=60,
                max_height=1080,
                out_format="mpegts",
                out_target="pipe:1",
            )
        joined_cap = " ".join(cmd_capped)
        self.assertIn("if(gt(ih,1080)", joined_cap)
        self.assertIn("-f mpegts", joined_cap)

    def test_strategy_selection_and_device_routing(self):
        src_hls = Source(protocol="hls", url="https://cdn/a.m3u8")
        src_screen = Source(
            protocol="screen",
            url="http://127.0.0.1:9988/screen/pull?sid=abc&w=1920&h=1080&fps=30",
            timeline=Timeline(kind="live"),
            castable=True,
        )
        cc_caps = DeviceCaps(model="Chromecast Ultra", transport="cast")
        vr_caps = DeviceCaps(model="4XVR", transport="dlna")

        st = get("screen-cast")
        self.assertIsNotNone(st)
        self.assertFalse(st.auto)

        with mock.patch("helper.streaming_lan_cast.strategies.screen_cast._ffmpeg_bin", return_value="/x/ffmpeg"):
            self.assertFalse(st.accepts(src_hls, cc_caps)[0])
            self.assertTrue(st.accepts(src_screen, cc_caps)[0])
            self.assertEqual([s.id for s, ok, _ in select(src_screen, cc_caps, pin="screen-cast") if ok], ["screen-cast"])

            ctx_cc = StrategyContext(
                args=mock.Mock(port=8088, cast=True, params=""),
                ip="192.168.1.10",
                caps=cc_caps,
                tv="192.168.1.50",
                hmap={},
                cleanups=[],
                src=src_screen,
                target=src_screen.url,
                title="Tab Cast",
            )
            fake_pipe = mock.MagicMock()
            fake_httpd = mock.MagicMock()
            with mock.patch(
                "helper.streaming_lan_cast.strategies.screen_cast.start_screen_hls",
                return_value=(fake_httpd, "http://192.168.1.10:8088/abcd/index.m3u8", fake_pipe),
            ) as m_hls:
                sess_cc = st.start(ctx_cc)
                m_hls.assert_called_once()
                self.assertFalse(sess_cc.is_vod)
                self.assertEqual(sess_cc.strategy, "screen-cast")
                self.assertIn("HLS", sess_cc.rendition)

            ctx_vr = StrategyContext(
                args=mock.Mock(port=8089, cast=False, params=""),
                ip="192.168.1.10",
                caps=vr_caps,
                tv="192.168.1.60",
                hmap={},
                cleanups=[],
                src=src_screen,
                target=src_screen.url,
                title="VR Cast",
            )
            with mock.patch(
                "helper.streaming_lan_cast.strategies.screen_cast.start_screen_ts",
                return_value=(fake_httpd, "http://192.168.1.10:8089/abcd/VR.ts", fake_pipe),
            ) as m_ts:
                sess_vr = st.start(ctx_vr)
                m_ts.assert_called_once()
                self.assertFalse(sess_vr.is_vod)
                self.assertEqual(sess_vr.mime_type, "video/mp2t")
                self.assertIn("TS", sess_vr.rendition)

    def test_pipeline_accepts_screen_protocol_without_probing(self):
        ctx = CastContext(
            request={
                "url": ["screen://tab/42"],
                "media": ["http://127.0.0.1:9988/screen/pull?sid=test&w=1920&h=1080&fps=30"],
                "strategy": ["screen-cast"],
                "title": ["Protected Stream"],
            }
        )
        NormalizeRequestStage().process(ctx)
        self.assertEqual(ctx.url, "screen://tab/42")

        with mock.patch("helper.streaming_lan_cast.control.pipeline.probe_source") as m_probe, \
             mock.patch("helper.streaming_lan_cast.control.pipeline.ResolverRegistry.resolve") as m_res:
            CandidateSelectionStage().process(ctx)
            SourceResolutionStage().process(ctx)
            TuningResolutionStage().process(ctx)
            m_probe.assert_not_called()
            m_res.assert_not_called()

        self.assertIsNotNone(ctx.source_obj)
        self.assertEqual(ctx.source_obj.protocol, "screen")
        self.assertEqual(ctx.source_obj.timeline.kind, "live")
        self.assertTrue(ctx.source_obj.castable)
        self.assertEqual(ctx.strategy, "screen-cast")


class TestScreenControlEndpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from helper.streaming_lan_cast.control.server import serve_control

        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.token = "screen-test-token-999"
        cls.httpd = None
        cls.port = 0

        real_http_server = http.server.ThreadingHTTPServer

        def capture_server(addr, handler_cls):
            cls.httpd = real_http_server(("127.0.0.1", 0), handler_cls)
            cls.port = cls.httpd.server_address[1]
            return cls.httpd

        cls.patches = [
            mock.patch("helper.streaming_lan_cast.control.server.ThreadingHTTPServer", side_effect=capture_server),
            mock.patch("helper.streaming_lan_cast.control.server.AppLifecycle.bootstrap"),
            mock.patch("helper.streaming_lan_cast.control.server.load_or_create_token", return_value=cls.token),
            mock.patch("helper.streaming_lan_cast.control.server.load_cast_state", return_value={}),
            mock.patch("helper.streaming_lan_cast.control.server.note_update_outcome"),
            mock.patch("helper.streaming_lan_cast.servers.media_server.start_media_server"),
            mock.patch("helper.streaming_lan_cast.servers.media_server.stop_media_server"),
            mock.patch("helper.streaming_lan_cast.control.server.update_check_loop"),
            mock.patch("helper.streaming_lan_cast.control.server._refresh_ytdlp_loop"),
            mock.patch("helper.streaming_lan_cast.control.server._refresh_devices"),
            mock.patch("helper.streaming_lan_cast.control.server.log"),
        ]
        for p in cls.patches:
            p.start()

        cls.ready = threading.Event()
        orig_serve_forever = real_http_server.serve_forever

        def wrapped_serve(self, *a, **kw):
            cls.ready.set()
            return orig_serve_forever(self, *a, **kw)

        cls.serve_patch = mock.patch.object(real_http_server, "serve_forever", wrapped_serve)
        cls.serve_patch.start()

        cls.server_thread = threading.Thread(target=lambda: serve_control(port=0), daemon=True)
        cls.server_thread.start()
        if not cls.ready.wait(timeout=5.0):
            raise RuntimeError("control server did not start")

    @classmethod
    def tearDownClass(cls):
        if cls.httpd:
            try:
                cls.httpd.shutdown()
            except Exception:
                pass
        if cls.server_thread:
            cls.server_thread.join(timeout=3.0)
        cls.serve_patch.stop()
        for p in reversed(cls.patches):
            p.stop()
        cls.tmpdir.cleanup()

    def _req(self, path, method="GET", body=None, content_type="application/json"):
        headers = {"X-LanCast-Token": self.token}
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=body,
            headers=headers,
            method=method,
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))

    def test_start_binary_chunk_pull_and_stop(self):
        st, start = self._req(
            "/screen/start",
            method="POST",
            body=json.dumps({"title": "Screen Spec", "width": 1920, "height": 1080, "fps": 30, "mimeType": "video/webm"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        self.assertTrue(start["ok"])
        sid = start["sid"]
        pull_url = start["pull_url"]
        self.assertIn(f"127.0.0.1:{self.port}/screen/pull", pull_url)
        self.assertIn(f"token={self.token}", pull_url)

        chunk0 = b"\x1a\x45\xdf\xa3" + bytes(range(128, 256))
        chunk1 = b"\x1f\x43\xb6\x75LIVE_DATA"

        st0, r0 = self._req(
            f"/screen/chunk?sid={sid}",
            method="POST",
            body=chunk0,
            content_type="application/octet-stream",
        )
        self.assertEqual(st0, 200)
        self.assertTrue(r0["ok"])

        pulled = []

        def _pull():
            with urllib.request.urlopen(pull_url, timeout=5) as r:
                pulled.append(r.read())

        pt = threading.Thread(target=_pull, daemon=True)
        pt.start()
        time.sleep(0.1)

        st1, r1 = self._req(
            f"/screen/chunk?sid={sid}",
            method="POST",
            body=chunk1,
            content_type="application/octet-stream",
        )
        self.assertEqual(st1, 200)
        self.assertEqual(r1["bytes_received"], len(chunk0) + len(chunk1))

        st_status, rs = self._req(f"/screen/status?sid={sid}")
        self.assertEqual(st_status, 200)
        self.assertEqual(rs["session"]["chunk_count"], 2)

        st_stop, rstop = self._req(
            "/screen/stop",
            method="POST",
            body=json.dumps({"sid": sid}).encode("utf-8"),
        )
        self.assertEqual(st_stop, 200)
        self.assertEqual(rstop["stopped"], 1)

        pt.join(timeout=3.0)
        self.assertEqual(pulled, [chunk0 + chunk1])


class TestScreenLiveFfmpegIntegration(unittest.TestCase):
    def _make_webm_sample(self, ffmpeg_bin: str) -> bytes:
        with tempfile.TemporaryDirectory() as td:
            webm_path = os.path.join(td, "sample.webm")
            cmd = [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=320x240:rate=15:duration=2",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
                "-c:v", "libvpx", "-b:v", "300k",
                "-c:a", "libopus",
                webm_path,
            ]
            res = subprocess.run(cmd, capture_output=True, timeout=15)
            if res.returncode != 0 or not os.path.exists(webm_path):
                self.skipTest(f"libvpx/libopus test generation unavailable: {res.stderr[:200]}")
            with open(webm_path, "rb") as f:
                return f.read()

    def _start_pull_server(self, sess: ScreenSession):
        class _PullHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "video/webm")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for ch in sess.wait_and_iter(idle_timeout=5.0, chunk_timeout=5.0):
                        self.wfile.write(ch)
                        self.wfile.flush()
                except OSError:
                    pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PullHandler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return httpd, f"http://127.0.0.1:{port}/pull"

    def test_live_hls_and_ts_pipelines(self):
        ffmpeg_bin = _ffmpeg_bin()
        if not ffmpeg_bin:
            self.skipTest("ffmpeg binary not installed")

        webm_bytes = self._make_webm_sample(ffmpeg_bin)
        mid = max(2048, len(webm_bytes) // 3)
        chunks = [webm_bytes[:mid], webm_bytes[mid:mid * 2], webm_bytes[mid * 2:]]

        # 1. Google Cast live HLS output
        sess_hls = ScreenSession("livehls", width=1280, height=720, fps=15)
        for ch in chunks:
            sess_hls.push(ch)
        sess_hls.close("eof")
        pull_httpd1, pull_url1 = self._start_pull_server(sess_hls)
        httpd_hls, local_hls, pipe_hls = start_screen_hls(
            pull_url1, ip="127.0.0.1", port=0, title="Cast Test", width=1280, height=720, fps=15, startup_timeout=12.0
        )
        try:
            self.assertIsNotNone(httpd_hls)
            self.assertTrue(local_hls.endswith(".m3u8"))
            with urllib.request.urlopen(local_hls, timeout=5) as r:
                m3u8 = r.read().decode("utf-8")
            self.assertIn("#EXTM3U", m3u8)
            segs = [ln.strip() for ln in m3u8.splitlines() if ln.strip().endswith(".ts")]
            self.assertGreaterEqual(len(segs), 1)
            seg_url = urllib.parse.urljoin(local_hls, segs[0])
            with urllib.request.urlopen(seg_url, timeout=5) as r2:
                seg_data = r2.read()
            self.assertGreater(len(seg_data), 188)
            self.assertEqual(seg_data[0], 0x47)
            with tempfile.NamedTemporaryFile(suffix=".ts") as tf:
                tf.write(seg_data)
                tf.flush()
                info = subprocess.run([ffmpeg_bin, "-hide_banner", "-i", tf.name], capture_output=True, text=True).stderr
                self.assertIn("Video: h264", info)
        finally:
            if pipe_hls:
                pipe_hls.close()
            if httpd_hls:
                httpd_hls.shutdown()
                httpd_hls.server_close()
            pull_httpd1.shutdown()
            pull_httpd1.server_close()

        # 2. DLNA / 4XVR persistent MPEG-TS broadcaster (HEAD + GET)
        sess_ts = ScreenSession("livets", width=1280, height=720, fps=15)
        for ch in chunks:
            sess_ts.push(ch)
        sess_ts.close("eof")
        pull_httpd2, pull_url2 = self._start_pull_server(sess_ts)
        httpd_ts, local_ts, pipe_ts = start_screen_ts(
            pull_url2, ip="127.0.0.1", port=0, title="VR Test", width=1280, height=720, fps=15, startup_timeout=12.0
        )
        try:
            self.assertIsNotNone(httpd_ts)
            head_req = urllib.request.Request(local_ts, method="HEAD")
            with urllib.request.urlopen(head_req, timeout=5) as hr:
                self.assertEqual(hr.status, 200)
                self.assertEqual(hr.headers.get("Content-Type"), MIME)
                self.assertEqual(hr.headers.get("contentFeatures.dlna.org"), DLNA_LIVE_CF)

            with urllib.request.urlopen(local_ts, timeout=5) as gr:
                ts_bytes = gr.read(65536)
            self.assertGreater(len(ts_bytes), 188)
            self.assertIn(0x47, ts_bytes[:188])
            with tempfile.NamedTemporaryFile(suffix=".ts") as tf2:
                tf2.write(ts_bytes)
                tf2.flush()
                info2 = subprocess.run([ffmpeg_bin, "-hide_banner", "-i", tf2.name], capture_output=True, text=True).stderr
                self.assertIn("Video: h264", info2)
        finally:
            if pipe_ts:
                pipe_ts.close()
            if httpd_ts:
                httpd_ts.shutdown()
                httpd_ts.server_close()
            pull_httpd2.shutdown()
            pull_httpd2.server_close()


class TestExtensionScreenCastAssets(unittest.TestCase):
    def test_extension_files_contain_surgical_capture_and_unblocked_button(self):
        with open("extension/popup.html", encoding="utf-8") as f:
            phtml = f.read()
        self.assertIn('id="screenCastBtn"', phtml)

        with open("extension/popup.js", encoding="utf-8") as f:
            pjs = f.read()
        self.assertIn("startScreenCast", pjs)
        self.assertIn('"screenCastBtn"', pjs)

        with open("extension/background.js", encoding="utf-8") as f:
            bjs = f.read()
        self.assertIn("slcScreenPort", bjs)
        self.assertIn("applySurgicalStage", bjs)
        self.assertIn("startDirectVideoCapture", bjs)

        with open("extension/capture.html", encoding="utf-8") as f:
            chtml = f.read()
        self.assertIn("surgicalCheck", chtml)
        self.assertIn("capture.js", chtml)

        with open("extension/capture.js", encoding="utf-8") as f:
            cjs = f.read()
        self.assertIn("getDisplayMedia", cjs)
        self.assertIn("targetBitrateForHeight", cjs)
        self.assertIn("screen-cast", cjs)

    def test_ytdlp_env_augments_restricted_launchd_path(self):
        from helper.streaming_lan_cast.utils import _ytdlp_env

        with tempfile.TemporaryDirectory() as td:
            fake_bin = os.path.join(td, "bin")
            os.makedirs(fake_bin, exist_ok=True)
            with mock.patch("helper.streaming_lan_cast.utils.process._runtime_bin_dirs", return_value=[fake_bin]):
                env = _ytdlp_env({"PATH": "/usr/bin:/bin"})
                self.assertTrue(env["PATH"].startswith(fake_bin + os.pathsep))
                self.assertIn("/usr/bin", env["PATH"])


if __name__ == "__main__":
    unittest.main()
