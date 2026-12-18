"""Comprehensive unit tests for the canonical 4-state YouTube architecture (vod, ended_live, live, upcoming)."""

import http.server
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.config.loader import load_settings
from helper.streaming_lan_cast.control.qualities import _annotate_matrix, _youtube_meta, resolve_qualities, stream_meta
from helper.streaming_lan_cast.core.orchestrator import cast_session
from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.core.source import Auth, Rendition, Source, Timeline
from helper.streaming_lan_cast.resolvers import YouTubeResolver
from helper.streaming_lan_cast.resolvers.youtube import _resolve_youtube
from helper.streaming_lan_cast.servers.dash_server import _probe_dash_ranges
from helper.streaming_lan_cast.servers.fetch import FetchResponse
from helper.streaming_lan_cast.sites.youtube import YouTubePlugin, clear_youtube_cache, inspect_youtube
from helper.streaming_lan_cast.strategies import StrategyContext, get, is_tag_allowed, select

CHROMECAST = DeviceCaps(model="Chromecast Ultra", transport="cast")
QUEST = DeviceCaps(model="4XVR", transport="dlna")


def _sample_yt_info(state="vod", has_direct=True, include_webm=True):
    formats = []
    if state in ("live", "ended_live"):
        formats.append({
            "format_id": "96",
            "manifest_url": "https://manifest.googlevideo.com/api/manifest/hls_playlist/master.m3u8",
            "protocol": "m3u8_native",
            "vcodec": "avc1.640028",
            "acodec": "mp4a.40.2",
            "height": 1080,
            "fps": 60,
        })
    if has_direct:
        formats.extend([
            {
                "format_id": "18",
                "url": "https://rr.googlevideo.com/videoplayback?itag=18",
                "protocol": "https",
                "ext": "mp4",
                "vcodec": "avc1.42001E",
                "acodec": "mp4a.40.2",
                "height": 360,
                "fps": 30,
                "tbr": 500,
                "http_headers": {"User-Agent": "TestUA"},
            },
            {
                "format_id": "137",
                "url": "https://rr.googlevideo.com/videoplayback?itag=137",
                "protocol": "https",
                "ext": "mp4",
                "vcodec": "avc1.640028",
                "acodec": "none",
                "height": 1080,
                "fps": 30,
                "tbr": 4200,
                "http_headers": {"User-Agent": "TestUA"},
            },
            {
                "format_id": "399",
                "url": "https://rr.googlevideo.com/videoplayback?itag=399",
                "protocol": "https",
                "ext": "mp4",
                "vcodec": "av01.0.08M.08",
                "acodec": "none",
                "height": 1080,
                "fps": 30,
                "tbr": 2200,
                "http_headers": {"User-Agent": "TestUA"},
            },
            {
                "format_id": "140",
                "url": "https://rr.googlevideo.com/videoplayback?itag=140",
                "protocol": "https",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "mp4a.40.2",
                "tbr": 128,
            },
            {
                "format_id": "251-drc",
                "url": "https://rr.googlevideo.com/videoplayback?itag=251",
                "protocol": "https",
                "ext": "webm",
                "vcodec": "none",
                "acodec": "opus",
                "tbr": 160,
            },
        ])
        if include_webm:
            formats.append({
                "format_id": "248",
                "url": "https://rr.googlevideo.com/videoplayback?itag=248",
                "protocol": "https",
                "ext": "webm",
                "vcodec": "vp9",
                "acodec": "none",
                "height": 1080,
                "fps": 30,
                "tbr": 3100,
            })
    if state == "upcoming":
        return {
            "id": "up123456789",
            "title": "Upcoming Premiere",
            "uploader": "Channel",
            "is_live": False,
            "is_upcoming": True,
            "live_status": "is_upcoming",
            "duration": 0,
            "formats": [],
        }
    if state == "live":
        return {
            "id": "lv123456789",
            "title": "Active Live Stream",
            "uploader": "Channel",
            "is_live": True,
            "live_status": "is_live",
            "duration": 0,
            "formats": formats[:1],
        }
    if state == "ended_live":
        return {
            "id": "el123456789",
            "title": "Ended Live Recording",
            "uploader": "Channel",
            "is_live": False,
            "live_status": "was_live",
            "duration": 1800.0,
            "formats": formats,
        }
    return {
        "id": "vd123456789",
        "title": "Normal VOD Video",
        "uploader": "Channel",
        "is_live": False,
        "live_status": "not_live",
        "duration": 600.0,
        "formats": formats,
    }


class TestYouTubeFourStates(unittest.TestCase):
    def setUp(self):
        clear_youtube_cache()

    def tearDown(self):
        clear_youtube_cache()

    def test_inspect_youtube_caches_and_uses_ytdlp_env(self):
        info = _sample_yt_info("vod")
        proc = MagicMock(returncode=0, stdout=json.dumps(info))
        with patch("helper.streaming_lan_cast.sites.youtube._ytdlp_cmd", return_value=["/usr/bin/yt-dlp"]), \
             patch("helper.streaming_lan_cast.sites.youtube._ytdlp_env", return_value={"PATH": "/opt/homebrew/bin:/usr/bin"}) as mock_env, \
             patch("subprocess.run", return_value=proc) as mock_run:
            first = inspect_youtube("https://www.youtube.com/watch?v=vd123456789")
            second = inspect_youtube("https://youtu.be/vd123456789?si=abc")

        self.assertIsNotNone(first)
        self.assertEqual(first["yt_state"], "vod")
        self.assertEqual(second["yt_state"], "vod")
        self.assertEqual(mock_run.call_count, 1)
        mock_env.assert_called_once()
        self.assertEqual(mock_run.call_args.kwargs.get("env"), {"PATH": "/opt/homebrew/bin:/usr/bin"})

    def test_vod_prefers_mp4a_audio_even_in_avc_mode_and_sets_extras(self):
        info = _sample_yt_info("vod")
        proc = MagicMock(returncode=0, stdout=json.dumps(info))
        with patch("helper.streaming_lan_cast.sites.youtube._ytdlp_cmd", return_value=["/usr/bin/yt-dlp"]), \
             patch("subprocess.run", return_value=proc):
            srcs = YouTubeResolver().resolve("https://www.youtube.com/watch?v=vd123456789", caps=QUEST)

        self.assertEqual(len(srcs), 1)
        src = srcs[0]
        self.assertTrue(src.is_vod)
        self.assertFalse(src.is_live)
        self.assertEqual(src.protocol, "dash")
        self.assertEqual(src.renditions[0].acodec, "aac")
        self.assertEqual(src.extras["yt"]["a"]["format_id"], "140")
        self.assertEqual(src.extras["yt_state"], "vod")
        self.assertTrue(all(r.vcodec != "vp9" for r in src.renditions))

    def test_ended_live_direct_vs_hls_only(self):
        # Sub-mode A: ended_live with DASH ready -> behaves identically to VOD
        info_dash = _sample_yt_info("ended_live", has_direct=True)
        with patch("helper.streaming_lan_cast.sites.youtube._ytdlp_cmd", return_value=["/usr/bin/yt-dlp"]), \
             patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=json.dumps(info_dash))):
            srcs_a = YouTubeResolver().resolve("https://www.youtube.com/watch?v=el123456789", caps=CHROMECAST)
        self.assertEqual(srcs_a[0].protocol, "dash")
        self.assertTrue(srcs_a[0].is_vod)
        self.assertEqual(srcs_a[0].extras["yt_state"], "ended_live")

        clear_youtube_cache()

        # Sub-mode B: ended_live still processing (HLS-only) -> Timeline(kind="vod"), inspected audio, refresh hook
        info_hls = _sample_yt_info("ended_live", has_direct=False)
        master_txt = (
            "#EXTM3U\n"
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="orig",URI="aud.m3u8"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1920x1080,AUDIO="aud"\n'
            "vid.m3u8\n"
        )
        with patch("helper.streaming_lan_cast.sites.youtube._ytdlp_cmd", return_value=["/usr/bin/yt-dlp"]), \
             patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=json.dumps(info_hls))), \
             patch("helper.streaming_lan_cast.media.probe.fetch_playlist", return_value=master_txt):
            srcs_b = YouTubeResolver().resolve("https://www.youtube.com/watch?v=el123456789", caps=CHROMECAST)
        self.assertEqual(srcs_b[0].protocol, "hls")
        self.assertTrue(srcs_b[0].is_vod)
        self.assertFalse(srcs_b[0].is_live)
        self.assertFalse(srcs_b[0].timeline.low_latency)
        self.assertEqual(srcs_b[0].timeline.duration, 1800.0)
        self.assertEqual(srcs_b[0].renditions[0].audio, "separate")
        self.assertIsNotNone(srcs_b[0].refresh)

    def test_upcoming_returns_uncastable_and_never_falls_back_to_streamlink_or_pipe(self):
        info = _sample_yt_info("upcoming")
        with patch("helper.streaming_lan_cast.sites.youtube._ytdlp_cmd", return_value=["/usr/bin/yt-dlp"]), \
             patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=json.dumps(info))), \
             patch("helper.streaming_lan_cast.core.engine._resolve_hls_url") as mock_sl:
            srcs = YouTubeResolver().resolve("https://www.youtube.com/watch?v=up123456789", caps=CHROMECAST)

        self.assertEqual(len(srcs), 1)
        self.assertFalse(srcs[0].castable)
        self.assertEqual(srcs[0].reason, "upcoming")
        mock_sl.assert_not_called()

        # Orchestrator stops cleanly without falling through to live-pipe
        args = MagicMock(
            url="https://www.youtube.com/watch?v=up123456789",
            media_url="",
            strategy="",
            quality="best",
            title="Upcoming",
            source="",
            source_obj=None,
            handoff={},
            fallback_media="",
            dvr_media="",
            add_header=[],
            port=8080,
            cast=True,
            tv="Living Room",
            start_at=-1.0,
        )
        with patch("helper.streaming_lan_cast.resolvers.ResolverRegistry.resolve", return_value=srcs), \
             patch("helper.streaming_lan_cast.core.orchestrator.run_strategy") as mock_run:
            sess = cast_session(args, "192.168.1.100", CHROMECAST, tv="Living Room")
        self.assertIsNone(sess)
        mock_run.assert_not_called()

    def test_qualities_excludes_webm_and_marks_av1_on_non_dash(self):
        info = _sample_yt_info("vod", include_webm=True)
        with patch("helper.streaming_lan_cast.sites.youtube._ytdlp_cmd", return_value=["/usr/bin/yt-dlp"]), \
             patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=json.dumps(info))):
            meta = _youtube_meta("https://www.youtube.com/watch?v=vd123456789")

        self.assertEqual(meta["yt_state"], "vod")
        all_opts = [o for row in meta["matrix"] for fp in row["fps"] for o in fp["opts"]]
        self.assertFalse(any(o["vcodec"] == "vp9" for o in all_opts))
        self.assertTrue(any(o["itag"] == "399" for o in all_opts))
        self.assertTrue(any(o["itag"] == "137" for o in all_opts))

        # On 4XVR (can_dash=False, remux-hls), AV1 is flagged non-playable while H.264 stays playable
        ann = _annotate_matrix(meta["matrix"], QUEST)
        opts_by_itag = {o["itag"]: o for row in ann for fp in row["fps"] for o in fp["opts"]}
        self.assertFalse(opts_by_itag["399"]["playable"])
        self.assertTrue(opts_by_itag["137"]["playable"])


class TestSourceExtrasAndStrategies(unittest.TestCase):
    def test_source_extras_round_trip_drops_callables(self):
        src = Source(
            protocol="dash",
            url="https://www.youtube.com/watch?v=vd123456789",
            timeline=Timeline(kind="vod", duration=600.0),
            renditions=[Rendition(url="https://v.mp4", audio="separate", audio_url="https://a.mp4", vcodec="avc", container="mp4", id="itag:137")],
            extras={"yt": {"video": "https://v.mp4", "audio": "https://a.mp4", "duration": 600.0}, "cb": lambda: 1},
        )
        d = src.to_dict()
        payload = json.dumps(d)
        back = Source.from_dict(json.loads(payload))
        self.assertEqual(back.extras["yt"]["video"], "https://v.mp4")
        self.assertNotIn("cb", back.extras)

    def test_default_site_allow_inheritance_and_override(self):
        clean_settings = load_settings(overrides={"site_allow": {}})
        with patch("helper.streaming_lan_cast.config.loader.get_settings", return_value=clean_settings):
            # YouTubePlugin defaults allow reads-ahead
            self.assertTrue(is_tag_allowed("youtube.com", "reads-ahead"))
            # Generic domain unconfigured still blocks reads-ahead / measures
            self.assertFalse(is_tag_allowed("cdn.example.com", "reads-ahead"))
            # Explicit override blocks YouTube reads-ahead when configured
            self.assertFalse(is_tag_allowed("youtube.com", "reads-ahead", {"youtube.com": []}))

            src = Source(
                protocol="dash",
                url="https://www.youtube.com/watch?v=vd123456789",
                timeline=Timeline(kind="vod", duration=600.0),
                renditions=[Rendition(url="https://v.mp4", audio="separate", audio_url="https://a.mp4", vcodec="avc", container="mp4")],
            )
            with patch("helper.streaming_lan_cast.strategies.remux_hls._ffmpeg_bin", return_value="/usr/bin/ffmpeg"):
                cands = select(src, QUEST, site="youtube.com")
            self.assertEqual([st.id for st, _, _ in cands], ["remux-hls"])

    def test_dash_mpd_and_remux_hls_fallback_to_renditions_and_guards(self):
        dash_st = get("dash-mpd")
        remux_st = get("remux-hls")

        # RemuxHls rejects live and AV1-only sources
        live_dash = Source(protocol="dash", timeline=Timeline(kind="live"), renditions=[Rendition(url="v", audio="separate", audio_url="a", vcodec="avc")])
        self.assertFalse(remux_st.accepts(live_dash, QUEST)[0])
        self.assertFalse(dash_st.accepts(live_dash, CHROMECAST)[0])

        av1_only = Source(protocol="dash", timeline=Timeline(kind="vod", duration=60), renditions=[Rendition(url="v", audio="separate", audio_url="a", vcodec="av1")])
        with patch("helper.streaming_lan_cast.strategies.remux_hls._ffmpeg_bin", return_value="/usr/bin/ffmpeg"):
            self.assertFalse(remux_st.accepts(av1_only, QUEST)[0])

        # DashMpd.start synthesizes from src.renditions when extras["yt"] is absent
        vod_src = Source(
            protocol="dash",
            url="https://www.youtube.com/watch?v=vd123456789",
            timeline=Timeline(kind="vod", duration=300.0),
            renditions=[Rendition(url="https://v.mp4", audio="separate", audio_url="https://a.mp4", vcodec="avc", acodec="aac", height=1080, container="mp4", id="itag:137")],
        )
        ctx_dash = StrategyContext(
            args=MagicMock(port=8088, url=vod_src.url, cast=True),
            ip="127.0.0.1",
            caps=CHROMECAST,
            tv="",
            hmap={},
            cleanups=[],
            src=vod_src,
            target="https://v.mp4",
            title="YT",
            rendition=vod_src.renditions[0],
            extras={},
        )
        with patch("helper.streaming_lan_cast.strategies.dash_mpd._probe_dash_ranges", return_value=(100, 101, 200)), \
             patch("helper.streaming_lan_cast.strategies.dash_mpd.bind_server_with_fallback", return_value=(MagicMock(server_address=("127.0.0.1", 8088)), 8088)):
            dsess = dash_st.start(ctx_dash)
        self.assertIsNotNone(dsess)
        self.assertTrue(dsess.is_vod)

        # RemuxHls.start synthesizes from src.renditions and forwards start_at (-ss) + -c:a copy for AAC
        ctx_remux = StrategyContext(
            args=MagicMock(port=8088, url=vod_src.url, cast=False, start_at=125.0),
            ip="127.0.0.1",
            caps=QUEST,
            tv="",
            hmap={},
            cleanups=[],
            src=vod_src,
            target="https://v.mp4",
            title="YT",
            rendition=vod_src.renditions[0],
            extras={},
        )
        spawned_cmds = []

        def _fake_spawn(cmd, **kw):
            spawned_cmds.append(cmd)
            return MagicMock(poll=lambda: None)

        with patch("helper.streaming_lan_cast.strategies.remux_hls._ffmpeg_bin", return_value="/usr/bin/ffmpeg"), \
             patch("helper.streaming_lan_cast.core.pipeline.MediaPipeline.spawn", side_effect=_fake_spawn), \
             patch("helper.streaming_lan_cast.core.pipeline.MediaPipeline.wait_for_file", return_value=True), \
             patch("helper.streaming_lan_cast.strategies.remux_hls.bind_server_with_fallback", return_value=(MagicMock(server_address=("127.0.0.1", 8088)), 8088)):
            rsess = remux_st.start(ctx_remux)
        self.assertIsNotNone(rsess)
        self.assertEqual(rsess.extra["t_offset"], 125.0)
        self.assertEqual(spawned_cmds[0].count("-ss"), 2)
        self.assertIn("copy", spawned_cmds[0])

    def test_dash_probe_extends_to_512kb_for_long_videos(self):
        # Put moov at 0..1000 and sidx at 270000 (beyond 256KB)
        moov = (1000).to_bytes(4, "big") + b"moov" + bytes(992)
        filler = (270000 - 1000).to_bytes(4, "big") + b"free" + bytes(270000 - 1000 - 8)
        sidx = (64).to_bytes(4, "big") + b"sidx" + bytes(56)
        full = moov + filler + sidx
        part1 = full[:262144]
        part2 = full[262144:524288]

        def _fake_fetch_bytes(_url, headers=None, timeout=15):
            rng = (headers or {}).get("Range", "")
            return part1 if rng == "bytes=0-262143" else part2

        with patch("helper.streaming_lan_cast.servers.dash_server.FetchClient.fetch_bytes", side_effect=_fake_fetch_bytes):
            res = _probe_dash_ranges("https://rr.googlevideo.com/v.mp4", "TestUA")
        self.assertEqual(res, (999, 270000, 270063))


class TestYouTubePreviewAndExtensionJS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from helper.streaming_lan_cast.control.server import serve_control

        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.token = "yt-test-token"
        cls.httpd = None
        real_http_server = http.server.ThreadingHTTPServer

        def capture_server(addr, handler_cls):
            cls.httpd = real_http_server(("127.0.0.1", 0), handler_cls)
            cls.port = cls.httpd.server_address[1]
            return cls.httpd

        cls.patches = [
            patch("helper.streaming_lan_cast.control.server.ThreadingHTTPServer", side_effect=capture_server),
            patch("helper.streaming_lan_cast.control.server.AppLifecycle.bootstrap"),
            patch("helper.streaming_lan_cast.control.server.load_or_create_token", return_value=cls.token),
            patch("helper.streaming_lan_cast.control.server.load_cast_state", return_value={}),
            patch("helper.streaming_lan_cast.control.server.note_update_outcome"),
            patch("helper.streaming_lan_cast.servers.media_server.start_media_server"),
            patch("helper.streaming_lan_cast.servers.media_server.stop_media_server"),
            patch("helper.streaming_lan_cast.control.server.update_check_loop"),
            patch("helper.streaming_lan_cast.control.server._refresh_ytdlp_loop"),
            patch("helper.streaming_lan_cast.control.server._refresh_devices"),
            patch("helper.streaming_lan_cast.control.server.log"),
        ]
        for p in cls.patches:
            p.start()

        cls.ready = threading.Event()
        orig_serve_forever = real_http_server.serve_forever

        def wrapped_serve_forever(self, *a, **kw):
            cls.ready.set()
            return orig_serve_forever(self, *a, **kw)

        cls.serve_patch = patch.object(real_http_server, "serve_forever", wrapped_serve_forever)
        cls.serve_patch.start()
        cls.server_thread = threading.Thread(target=lambda: serve_control(port=0), daemon=True)
        cls.server_thread.start()
        assert cls.ready.wait(timeout=5.0)

    @classmethod
    def tearDownClass(cls):
        if cls.httpd is not None:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        cls.server_thread.join(timeout=3.0)
        cls.serve_patch.stop()
        for p in reversed(cls.patches):
            p.stop()
        cls.tmpdir.cleanup()

    def setUp(self):
        clear_youtube_cache()

    def _req(self, path, method="GET", json_body=None, headers=None):
        hdrs = {"X-LanCast-Token": self.token}
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data,
            headers=hdrs,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    @staticmethod
    def _build_dash_sidx_blob(kind="video", seg_payloads=None, seg_durs_s=(300.0, 300.0)):
        import struct as _st
        segs = seg_payloads or [b"MOOF_SEG0_" * 4, b"MOOF_SEG1_" * 4]
        if kind == "video":
            avcc = b"\x00\x00\x00\x0c" + b"avcC" + bytes([1, 0x64, 0x00, 0x28])
            entry = (8 + 78 + len(avcc)).to_bytes(4, "big") + b"avc1" + bytes(78) + avcc
            htype, tid, timescale = b"vide", 1, 90000
        else:
            esds = b"\x00\x00\x00\x11" + b"esds" + bytes(4) + b"\x05\x02\x12\x10" + b"\x00"
            entry = (8 + 28 + len(esds)).to_bytes(4, "big") + b"mp4a" + bytes(28) + esds
            htype, tid, timescale = b"soun", 2, 48000
        stsd = (16 + len(entry)).to_bytes(4, "big") + b"stsd" + bytes(4) + (1).to_bytes(4, "big") + entry
        stbl = (8 + len(stsd)).to_bytes(4, "big") + b"stbl" + stsd
        minf = (8 + len(stbl)).to_bytes(4, "big") + b"minf" + stbl
        hdlr = (8 + 16).to_bytes(4, "big") + b"hdlr" + bytes(8) + htype + bytes(4)
        mdhd = (8 + 24).to_bytes(4, "big") + b"mdhd" + bytes(12) + timescale.to_bytes(4, "big") + bytes(8)
        mdia = (8 + len(mdhd) + len(hdlr) + len(minf)).to_bytes(4, "big") + b"mdia" + mdhd + hdlr + minf
        tkhd = (8 + 24).to_bytes(4, "big") + b"tkhd" + bytes(12) + tid.to_bytes(4, "big") + bytes(8)
        trak = (8 + len(tkhd) + len(mdia)).to_bytes(4, "big") + b"trak" + tkhd + mdia
        ftyp = (20).to_bytes(4, "big") + b"ftypiso6" + bytes(8)
        moov = (8 + len(trak)).to_bytes(4, "big") + b"moov" + trak
        refs = b"".join(
            _st.pack(">III", len(segs[i]) & 0x7FFFFFFF, int(round(seg_durs_s[i] * timescale)), 0x80000000)
            for i in range(len(segs))
        )
        sidx_body = bytes(4) + _st.pack(">IIIIHH", tid, timescale, 0, 0, 0, len(segs)) + refs
        sidx = (8 + len(sidx_body)).to_bytes(4, "big") + b"sidx" + sidx_body
        init = ftyp + moov
        blob = init + sidx + b"".join(segs)
        return blob, init, segs

    def test_preview_plan_routes_vod_mse_dash_progressive_live_and_upcoming(self):
        from helper.streaming_lan_cast.servers.fetch import FetchError

        # 1. Upcoming -> HTTP 425 + reason=upcoming on both /preview/plan and /stream?preview=1
        info_up = _sample_yt_info("upcoming")
        with patch("helper.streaming_lan_cast.sites.youtube._ytdlp_cmd", return_value=["/usr/bin/yt-dlp"]), \
             patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=json.dumps(info_up))):
            code, hdrs, body = self._req(
                "/preview/plan",
                method="POST",
                json_body={"url": "https://www.youtube.com/watch?v=up123456789"},
            )
            self.assertEqual(code, 425)
            self.assertEqual(json.loads(body.decode("utf-8")).get("reason"), "upcoming")

            code_s, hdrs_s, _ = self._req(
                "/stream?preview=1&url=" + urllib.parse.quote("https://www.youtube.com/watch?v=up123456789")
            )
            self.assertEqual(code_s, 425)
            self.assertEqual({k.lower(): v for k, v in hdrs_s.items()}.get("x-slc-reason"), "upcoming")

        clear_youtube_cache()

        # 2. VOD 1080p -> mse_dash (separate video + audio sidx tracks, exact 600s duration, Range init+seg endpoints, no empty_moov)
        info_vod = _sample_yt_info("vod")
        v_blob, v_init, v_segs = self._build_dash_sidx_blob("video", [b"VSEG0_PAY" * 4, b"VSEG1_PAY" * 4], (300.0, 300.0))
        a_blob, a_init, a_segs = self._build_dash_sidx_blob("audio", [b"ASEG0_PAY" * 3, b"ASEG1_PAY" * 3], (300.0, 300.0))

        def _slice_blob(blob, range_header):
            if range_header and range_header.startswith("bytes="):
                spec = range_header[6:].split("-", 1)
                a = int(spec[0]) if spec[0] else 0
                b = int(spec[1]) if spec[1] else len(blob) - 1
                chunk = blob[a:b + 1]
                return FetchResponse(206, {"Content-Type": "video/mp4", "Content-Range": f"bytes {a}-{min(b, len(blob)-1)}/{len(blob)}"}, chunk)
            return FetchResponse(200, {"Content-Type": "video/mp4", "Content-Length": str(len(blob))}, blob)

        def mock_vod_fetch(url, *args, **kwargs):
            rng = kwargs.get("range_header") or (kwargs.get("headers") or {}).get("Range")
            if "itag=137" in url or "refreshed_v" in url:
                return _slice_blob(v_blob, rng)
            if "itag=140" in url:
                return _slice_blob(a_blob, rng)
            if "itag=18" in url:
                return _slice_blob(b"MP4!", rng)
            return FetchResponse(200, {"Content-Type": "text/html"}, b"<html>page</html>")

        with patch("helper.streaming_lan_cast.sites.youtube._ytdlp_cmd", return_value=["/usr/bin/yt-dlp"]), \
             patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=json.dumps(info_vod))) as mock_yt, \
             patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_vod_fetch):
            q_url = "https://www.youtube.com/watch?v=vd123456789"
            code, _, body = self._req("/preview/plan", method="POST", json_body={"url": q_url, "quality": "1080p"})
            self.assertEqual(code, 200)
            plan = json.loads(body.decode("utf-8"))
            self.assertEqual(plan["mode"], "mse_dash")
            self.assertEqual(plan["timeline_kind"], "vod")
            self.assertEqual(plan["duration"], 600.0)
            self.assertEqual(plan["yt_state"], "vod")
            tracks = {t["id"]: t for t in plan["tracks"]}
            self.assertIn("video", tracks)
            self.assertIn("audio", tracks)
            self.assertIn("avc1.640028", tracks["video"]["mime"])
            self.assertEqual(len(tracks["video"]["segments"]), 2)

            # Init and segment endpoints serve real init + exact segment slices
            ic, _, ibody = self._req(tracks["video"]["init_urls"]["0"])
            self.assertEqual(ic, 200)
            self.assertEqual(ibody, v_init)
            sc0, _, sbody0 = self._req(tracks["video"]["seg_url_template"].replace("{index}", "0"))
            sc1, _, sbody1 = self._req(tracks["video"]["seg_url_template"].replace("{index}", "1"))
            self.assertEqual((sc0, sc1), (200, 200))
            self.assertEqual(sbody0, v_segs[0])
            self.assertEqual(sbody1, v_segs[1])

            # /stream?preview=1 rejects MSE VODs cleanly instead of falling back to an unseekable pipe
            cs, hs, _ = self._req(f"/stream?preview=1&quality=1080p&url={urllib.parse.quote(q_url)}")
            self.assertEqual(cs, 409)
            self.assertEqual({k.lower(): v for k, v in hs.items()}.get("x-slc-reason"), "mse_required")

            # 360p (itag=18) uses progressive passthrough and reuses inspect_youtube cache (call_count == 1)
            cp, _, bodyp = self._req("/preview/plan", method="POST", json_body={"url": q_url, "quality": "360p"})
            self.assertEqual(cp, 200)
            plan_p = json.loads(bodyp.decode("utf-8"))
            self.assertEqual(plan_p["mode"], "progressive")
            self.assertEqual(plan_p["duration"], 600.0)
            self.assertEqual(mock_yt.call_count, 1)

            mp_code, mp_hdrs, mp_body = self._req(plan_p["media_url"])
            self.assertIn(mp_code, (200, 206))
            self.assertEqual(mp_body, b"MP4!")
            self.assertEqual({k.lower(): v for k, v in mp_hdrs.items()}.get("x-slc-duration"), "600.000")

        clear_youtube_cache()

        # 3. Live -> mode=live, X-Slc-Live: 1 and NO X-Slc-Duration
        info_live = _sample_yt_info("live")
        fake_proc_live = MagicMock()
        fake_proc_live.poll.return_value = None
        fake_proc_live.stdout = io.BytesIO(b"ftypmp42moofmdat" * 4)
        fake_proc_live.stderr = io.BytesIO(b"")
        with patch("helper.streaming_lan_cast.sites.youtube._ytdlp_cmd", return_value=["/usr/bin/yt-dlp"]), \
             patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=json.dumps(info_live))), \
             patch("helper.streaming_lan_cast.core.engine._resolve_hls_url", return_value="https://live.example/sl.m3u8"), \
             patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch",
                   return_value=FetchResponse(200, {"Content-Type": "application/vnd.apple.mpegurl"}, b"#EXTM3U\n#EXTINF:2,\nseg.ts\n")), \
             patch("helper.streaming_lan_cast.preview.live_stream._ffmpeg_bin", return_value="/usr/bin/ffmpeg"), \
             patch("subprocess.Popen", return_value=fake_proc_live):
            cl, _, bodyl = self._req("/preview/plan", method="POST", json_body={"url": "https://www.youtube.com/watch?v=lv123456789"})
            self.assertEqual(cl, 200)
            plan_l = json.loads(bodyl.decode("utf-8"))
            self.assertEqual(plan_l["mode"], "live")
            self.assertEqual(plan_l["timeline_kind"], "live")
            self.assertEqual(plan_l["duration"], 0.0)

            code_l, hdrs_l, _ = self._req(plan_l["media_url"])
        low_l = {k.lower(): v for k, v in hdrs_l.items()}
        self.assertEqual(code_l, 200)
        self.assertEqual(low_l.get("x-slc-live"), "1")
        self.assertNotIn("x-slc-duration", low_l)

        clear_youtube_cache()

        # 4. VOD 403 on dash_sidx segment refreshes with bypass_cache=True and applies updated URL + User-Agent
        info_retry = _sample_yt_info("vod")
        info_retry["formats"][1]["url"] = "https://rr.googlevideo.com/expired_v"
        info_retry["formats"][1]["http_headers"] = {"User-Agent": "YtSignedUA/99.0"}
        info_fresh = _sample_yt_info("vod")
        info_fresh["formats"][1]["url"] = "https://rr.googlevideo.com/refreshed_v"
        info_fresh["formats"][1]["http_headers"] = {"User-Agent": "YtFreshUA/100.0"}

        seen_ua = []
        seg_calls = [0]

        def mock_retry_fetch(url, headers=None, *args, **kwargs):
            rng = kwargs.get("range_header") or (headers or {}).get("Range")
            if "expired_v" in url:
                # Allow initial moov+sidx probe; reject subsequent segment byte read with 403
                if rng and not rng.startswith("bytes=0-"):
                    seg_calls[0] += 1
                    raise FetchError(403, "Forbidden")
                return _slice_blob(v_blob, rng)
            if "refreshed_v" in url:
                seen_ua.append((headers or {}).get("User-Agent"))
                return _slice_blob(v_blob, rng)
            if "itag=140" in url:
                return _slice_blob(a_blob, rng)
            return FetchResponse(200, {"Content-Type": "text/html"}, b"")

        yt_outputs = [MagicMock(returncode=0, stdout=json.dumps(info_retry)), MagicMock(returncode=0, stdout=json.dumps(info_fresh))]
        with patch("helper.streaming_lan_cast.sites.youtube._ytdlp_cmd", return_value=["/usr/bin/yt-dlp"]), \
             patch("subprocess.run", side_effect=yt_outputs) as mock_yt2, \
             patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_retry_fetch):
            cr, _, bodyr = self._req("/preview/plan", method="POST", json_body={"url": "https://www.youtube.com/watch?v=rt123456789", "quality": "1080p"})
            self.assertEqual(cr, 200)
            plan_r = json.loads(bodyr.decode("utf-8"))
            vtrack = next(t for t in plan_r["tracks"] if t["id"] == "video")
            sc_retry, _, sb_retry = self._req(vtrack["seg_url_template"].replace("{index}", "1"))
            self.assertEqual(sc_retry, 200)
            self.assertEqual(sb_retry, v_segs[1])
            self.assertEqual(seg_calls[0], 1)
            self.assertEqual(mock_yt2.call_count, 2)
            self.assertIn("YtFreshUA/100.0", seen_ua)

    def test_quality_switch_reresolves_missing_itag_and_live_streamlink(self):
        import time as _t
        from helper.streaming_lan_cast.control.server import last_src, serve_control

        def _run_quality_case(saved_state, initial_source, new_quality, reresolved_source):
            with tempfile.TemporaryDirectory() as td:
                token_file = os.path.join(td, "token")
                with open(token_file, "w") as f:
                    f.write("yt_q_token")
                handler_cls = None

                def capture_handler(_addr, handler):
                    nonlocal handler_cls
                    handler_cls = handler
                    return MagicMock()

                saved = dict(saved_state)
                saved["grace_until"] = _t.time() + 60.0

                with patch("helper.streaming_lan_cast.control.server.ThreadingHTTPServer", side_effect=capture_handler), \
                     patch("helper.streaming_lan_cast.config.TOKEN_FILE", token_file), \
                     patch("helper.streaming_lan_cast.control.server.SOURCE_FILE", os.path.join(td, "source.json")), \
                     patch("helper.streaming_lan_cast.control.server.PROXY_LINK_FILE", os.path.join(td, "link")), \
                     patch("helper.streaming_lan_cast.core.session_record.SESSION_FILE", os.path.join(td, "session.json")), \
                     patch("signal.signal"), \
                     patch("threading.current_thread", return_value=MagicMock()), \
                     patch("threading.Thread"), \
                     patch("helper.streaming_lan_cast.control.server.AppLifecycle.bootstrap"), \
                     patch("helper.streaming_lan_cast.control.server.load_or_create_token", return_value="yt_q_token"), \
                     patch("helper.streaming_lan_cast.control.server.load_cast_state", return_value=saved), \
                     patch("helper.streaming_lan_cast.control.server.clear_cast_state"), \
                     patch("helper.streaming_lan_cast.control.server.save_cast_state"), \
                     patch("helper.streaming_lan_cast.control.server.spawn_proxy"), \
                     patch("helper.streaming_lan_cast.control.server.read_session", return_value={}), \
                     patch("helper.streaming_lan_cast.control.server.proxy_alive", return_value=False), \
                     patch("helper.streaming_lan_cast.control.server.record_attempt"), \
                     patch("helper.streaming_lan_cast.control.server.ResolverRegistry.resolve", return_value=[reresolved_source]) as mock_rr, \
                     patch("helper.streaming_lan_cast.control.server.log"):
                    serve_control(port=0)
                    last_src.update(
                        url=saved["url"],
                        src=initial_source,
                        primary_src=initial_source,
                        caps=CHROMECAST,
                        from_page=False,
                        params={},
                        quality=saved["quality"],
                    )
                    handler = MagicMock()
                    handler._json = MagicMock()
                    handler_cls._quality(handler, {"value": [new_quality]})
                    mock_rr.assert_called_once()
                    self.assertEqual(mock_rr.call_args.kwargs.get("quality"), new_quality)
                    self.assertIs(last_src["src"], reresolved_source)

        prev_last_src = dict(last_src)
        try:
            # Case 1: VOD mid-cast switch to missing itag:399 re-resolves via ResolverRegistry
            initial_src = Source(
                protocol="dash",
                url="https://www.youtube.com/watch?v=vd123456789",
                renditions=[Rendition(url="https://rr/137", height=1080, vcodec="avc", container="mp4", id="itag:137")],
                timeline=Timeline(kind="vod", duration=600.0),
                resolver="youtube",
                title="VOD",
                extras={"yt": {"video": "https://rr/137", "audio": "https://rr/140", "v": {"format_id": "137", "height": 1080}, "a": {"format_id": "140"}}},
            )
            reresolved_vod = Source(
                protocol="dash",
                url="https://www.youtube.com/watch?v=vd123456789",
                renditions=[
                    Rendition(url="https://rr/399", height=1080, vcodec="av1", container="mp4", id="itag:399"),
                    Rendition(url="https://rr/137", height=1080, vcodec="avc", container="mp4", id="itag:137"),
                ],
                timeline=Timeline(kind="vod", duration=600.0),
                resolver="youtube",
                title="VOD",
                extras={"yt": {"video": "https://rr/399", "audio": "https://rr/140", "v": {"format_id": "399", "height": 1080}, "a": {"format_id": "140"}}},
            )
            _run_quality_case(
                {"url": "https://www.youtube.com/watch?v=vd123456789", "device": "192.168.1.50", "quality": "itag:137", "media_url": "https://rr/137", "kind": "cast", "headers": {"User-Agent": "TestUA"}},
                initial_src,
                "itag:399",
                reresolved_vod,
            )

            # Case 2: youtube-live quality change re-resolves streamlink variant
            live_src = Source(
                protocol="hls",
                url="https://live.example/best.m3u8",
                renditions=[Rendition(url="https://live.example/best.m3u8", container="ts", id="source", audio="muxed")],
                timeline=Timeline(kind="live"),
                resolver="youtube-live",
                title="Live",
            )
            live_720 = Source(
                protocol="hls",
                url="https://live.example/720p.m3u8",
                renditions=[Rendition(url="https://live.example/720p.m3u8", height=720, container="ts", id="source", audio="muxed")],
                timeline=Timeline(kind="live"),
                resolver="youtube-live",
                title="Live",
            )
            _run_quality_case(
                {"url": "https://www.youtube.com/watch?v=lv123456789", "device": "192.168.1.50", "quality": "best", "media_url": "https://live.example/best.m3u8", "kind": "cast", "headers": {"User-Agent": "TestUA"}},
                live_src,
                "720p",
                live_720,
            )
        finally:
            last_src.clear()
            last_src.update(prev_last_src)

    def test_extension_canonical_key_and_three_state_guards(self):
        with open("extension/background.js", encoding="utf-8") as f:
            bjs = f.read()
        with open("extension/popup.js", encoding="utf-8") as f:
            pjs = f.read()
        with open("extension/popup.html", encoding="utf-8") as f:
            phtml = f.read()

        self.assertIn("function canonicalPageKey", bjs)
        self.assertIn("function canonicalPageKey", pjs)
        self.assertIn("vd.videoId !== urlVid", pjs)
        self.assertIn('ytState = "ended_live"', pjs)
        self.assertIn('ytState = "upcoming"', pjs)
        self.assertIn("planPreviewStream", pjs)
        self.assertIn("attachMsePreview", pjs)
        self.assertNotIn("enableVodBar", pjs)
        self.assertNotIn("matchesFullVod", pjs)
        self.assertNotIn("needsHelperRemux", pjs)
        self.assertNotIn("VOD Timeline", pjs)
        self.assertNotIn("VOD Timeline", phtml)
        self.assertNotIn("replayableLive", pjs)

        node = shutil.which("node")
        if node:
            script = """
const fs = require("fs");
const assert = require("assert");
const src = fs.readFileSync("extension/background.js", "utf8");
const m1 = src.match(/function extractYouTubeId\\([\\s\\S]*?\\n\\}/);
const m2 = src.match(/function canonicalPageKey\\([\\s\\S]*?\\n\\}/);
assert(m1 && m2);
eval(m1[0] + "\\n" + m2[0]);
assert.strictEqual(canonicalPageKey("https://www.youtube.com/watch?v=abc123XYZ00&t=42&list=PL1"), "https://www.youtube.com/watch?v=abc123XYZ00");
assert.strictEqual(canonicalPageKey("https://youtu.be/abc123XYZ00?si=foo"), "https://www.youtube.com/watch?v=abc123XYZ00");
assert.strictEqual(canonicalPageKey("https://www.youtube.com/shorts/abc123XYZ00?feature=share"), "https://www.youtube.com/watch?v=abc123XYZ00");
assert.strictEqual(canonicalPageKey("https://www.youtube.com/live/abc123XYZ00?pp=ygU"), "https://www.youtube.com/watch?v=abc123XYZ00");
assert.notStrictEqual(canonicalPageKey("https://www.youtube.com/watch?v=vidAAAAAAA1"), canonicalPageKey("https://www.youtube.com/watch?v=vidBBBBBBB2"));
"""
            res = subprocess.run([node, "-e", script], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_fetch_bridge_forwards_head_and_range_requests(self):
        from helper.streaming_lan_cast.servers.fetch import start_fetch_bridge

        payload = b"0123456789ABCDEF" * 4
        seen_ranges = []

        def fake_fetch(url, range_header=None, **kwargs):
            seen_ranges.append((url, range_header))
            if range_header and range_header.startswith("bytes="):
                spec = range_header.split("=", 1)[1]
                a_s, b_s = spec.split("-", 1)
                a = int(a_s or 0)
                b = int(b_s) if b_s else len(payload) - 1
                sub = payload[a:b + 1]
                return FetchResponse(
                    206,
                    {
                        "Content-Type": "video/mp4",
                        "Content-Range": f"bytes {a}-{a + len(sub) - 1}/{len(payload)}",
                        "Content-Length": str(len(sub)),
                    },
                    sub,
                )
            return FetchResponse(200, {"Content-Type": "video/mp4", "Content-Length": str(len(payload))}, payload)

        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=fake_fetch):
            bmap, close_fn = start_fetch_bridge(
                {"/v": "https://rr.googlevideo.com/v", "/a": "https://rr.googlevideo.com/a"},
                default_headers={"User-Agent": "TestBridgeUA"},
            )
            try:
                hreq = urllib.request.Request(bmap["/v"], method="HEAD")
                with urllib.request.urlopen(hreq, timeout=5) as hr:
                    self.assertEqual(hr.status, 200)
                    self.assertEqual(hr.headers.get("Content-Length"), str(len(payload)))
                    self.assertEqual(hr.headers.get("Accept-Ranges"), "bytes")

                greq = urllib.request.Request(bmap["/a"], headers={"Range": "bytes=10-19"})
                with urllib.request.urlopen(greq, timeout=5) as gr:
                    self.assertEqual(gr.status, 206)
                    self.assertEqual(gr.read(), payload[10:20])
            finally:
                close_fn()
        self.assertEqual(seen_ranges[0], ("https://rr.googlevideo.com/v", "bytes=0-0"))
        self.assertEqual(seen_ranges[1], ("https://rr.googlevideo.com/a", "bytes=10-19"))


if __name__ == "__main__":
    unittest.main()
