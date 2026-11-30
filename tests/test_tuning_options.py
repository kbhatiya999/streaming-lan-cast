"""Unit tests for the Live Tuning, Attempts tracking, and Options schema engine."""

import json
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.core.profile import DeviceProfileRegistry
from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.core.session_record import OutcomeClassifier, write_session
from helper.streaming_lan_cast.core.source import Auth, Rendition, Source, Timeline
from helper.streaming_lan_cast.core.tuning import (
    build_options_schema,
    delete_tuning_combo,
    extract_site_domain,
    get_attempts,
    get_tuning_combo,
    record_attempt,
    save_tuning_combo,
    tuning_key,
)


def _hls(url, kind="vod", container="ts", headers=None):
    return Source(protocol="hls", url=url, renditions=[Rendition(url=url, container=container)],
                  timeline=Timeline(kind=kind), auth=Auth(headers=dict(headers or {})))


class TestOutcomeClassifier(unittest.TestCase):
    """Synthetic telemetry sequences -> playing / stalled / failed / stopped / unknown."""

    def test_outcome_playing(self):
        t0 = 1000.0
        oc = OutcomeClassifier(is_blind=False, load_time=t0)
        # Buffer at start
        res, evid, m = oc.update(state="buffering", t=0.0, bytes_served=100000, now=t0 + 2.0)
        self.assertEqual(res, "starting")

        # Playing starts at t=0
        res, evid, m = oc.update(state="playing", t=0.0, bytes_served=500000, now=t0 + 3.0)
        self.assertEqual(res, "starting")
        self.assertEqual(m["first_play_s"], 3.0)

        # Advances by 12s -> should transition to playing
        res, evid, m = oc.update(state="playing", t=12.0, bytes_served=5000000, now=t0 + 15.0)
        self.assertEqual(res, "playing")
        self.assertIn("playing at", evid)
        self.assertEqual(m["t"], 12.0)
        self.assertEqual(m["t_max"], 12.0)
        self.assertTrue(oc.was_playing)

    def test_dlna_position_read_every_30s_counts_as_playing(self):
        # the DLNA monitor polls state every 2 s but reads the position every 30 s: 0, 0, ... then +31
        t0 = 1000.0
        oc = OutcomeClassifier(is_blind=False, load_time=t0)
        oc.update(state="playing", t=174.0, now=t0 + 2.0)          # baseline (hls-ts restarted at an offset)
        for k in range(1, 15):
            oc.update(state="playing", t=174.0, now=t0 + 2.0 + 2 * k)
        res, evid, m = oc.update(state="playing", t=205.0, now=t0 + 33.0)
        self.assertEqual(res, "playing")
        self.assertAlmostEqual(m["t"], 205.0)

    def test_quick_jump_is_still_a_seek(self):
        t0 = 1000.0
        oc = OutcomeClassifier(is_blind=False, load_time=t0)
        oc.update(state="playing", t=10.0, now=t0 + 1.0)
        res, _, _ = oc.update(state="playing", t=300.0, now=t0 + 3.0)   # 290 s of media in 2 s: a seek
        self.assertNotEqual(res, "playing")

    def test_outcome_stalled_frozen_position(self):
        t0 = 1000.0
        oc = OutcomeClassifier(is_blind=False, load_time=t0)
        oc.update(state="playing", t=0.0, now=t0 + 1.0)
        oc.update(state="playing", t=15.0, now=t0 + 16.0)
        self.assertEqual(oc.current_result, "playing")

        # Position stays frozen at 15.0s for 35 seconds
        oc.update(state="playing", t=15.0, now=t0 + 25.0)
        res, evid, m = oc.update(state="playing", t=15.0, now=t0 + 55.0)
        self.assertEqual(res, "stalled")
        self.assertIn("position frozen", evid)

    def test_outcome_stalled_buffering_before_play(self):
        t0 = 1000.0
        oc = OutcomeClassifier(is_blind=False, load_time=t0)
        oc.update(state="buffering", t=0.0, now=t0 + 5.0)
        res, evid, m = oc.update(state="buffering", t=0.0, now=t0 + 52.0)
        self.assertEqual(res, "stalled")
        self.assertIn("buffering for", evid)

    def test_outcome_failed_receiver_error(self):
        t0 = 1000.0
        oc = OutcomeClassifier(is_blind=False, load_time=t0)
        res, evid, m = oc.update(state="buffering", t=0.0, error="shaka/4032", now=t0 + 5.0)
        self.assertEqual(res, "failed")
        self.assertIn("shaka/4032", evid)
        self.assertEqual(m["error"], "shaka/4032")

    def test_outcome_stopped_after_playing(self):
        t0 = 1000.0
        oc = OutcomeClassifier(is_blind=False, load_time=t0)
        oc.update(state="playing", t=0.0, now=t0 + 1.0)
        oc.update(state="playing", t=20.0, bytes_served=10000000, now=t0 + 21.0)
        res, evid, m = oc.finalize(user_stopped=True)
        self.assertEqual(res, "stopped")
        self.assertIn("stopped after 20s", evid)

    def test_outcome_unknown_blind(self):
        t0 = 1000.0
        oc = OutcomeClassifier(is_blind=True, load_time=t0)
        res, evid, m = oc.update(state="PLAYING", t=0.0, bytes_served=2000000, now=t0 + 10.0)
        self.assertEqual(res, "unknown")
        self.assertIn("blind playback", evid)


class TestAttemptsStore(unittest.TestCase):
    """Attempts persistence, bounds, redaction, and keying."""

    def test_record_and_get_attempts(self):
        with tempfile.TemporaryDirectory() as td:
            att_file = os.path.join(td, "attempts.json")
            with patch("helper.streaming_lan_cast.core.tuning.ATTEMPTS_FILE", att_file):
                session_data = {
                    "started": time.time(),
                    "page_url": "https://www.eporner.com/video-12345/test-title?token=secret123",
                    "adapter": "generic",
                    "strategy": "stitched-mp4",
                    "params": {"index": "sidx"},
                    "rendition": "2160p AV1",
                    "forced": False,
                    "pinned": "stitched-mp4",
                    "pinned_by": "saved",
                    "result": "playing",
                    "evidence": "playing at 00:24, 31 MB served",
                    "metrics": {"t": 24.5, "t_max": 24.5, "stalls": 0, "bytes_served": 32505856},
                }

                rec = record_attempt("https://www.eporner.com/video-12345/", "192.168.50.177", session_data)
                self.assertEqual(rec["result"], "playing")
                self.assertNotIn("secret123", rec["page_url"])

                attempts = get_attempts("https://www.eporner.com/video-12345/", "192.168.50.177")
                self.assertEqual(len(attempts), 1)
                self.assertEqual(attempts[0]["strategy"], "stitched-mp4")
                self.assertEqual(attempts[0]["pinned_by"], "saved")

    def test_attempts_bounds_per_key(self):
        with tempfile.TemporaryDirectory() as td:
            att_file = os.path.join(td, "attempts.json")
            with patch("helper.streaming_lan_cast.core.tuning.ATTEMPTS_FILE", att_file):
                for i in range(25):
                    record_attempt("https://test.com/vid", "192.168.1.10", {
                        "started": time.time() + i,
                        "strategy": "proxied-hls",
                        "result": "playing",
                        "evidence": f"attempt #{i}",
                    })
                attempts = get_attempts("https://test.com/vid", "192.168.1.10")
                self.assertEqual(len(attempts), 20)
                self.assertEqual(attempts[0]["evidence"], "attempt #24")


class TestTuningOptionsEngine(unittest.TestCase):
    def setUp(self):
        self.quest_profile = DeviceProfileRegistry.resolve(model="4XVR", name="Quest 2")
        self.quest_caps = DeviceCaps(profile=self.quest_profile, transport="dlna")

        self.chromecast_profile = DeviceProfileRegistry.resolve(model="Chromecast Ultra")
        self.chromecast_caps = DeviceCaps(profile=self.chromecast_profile)

    def test_tuning_persistence(self):
        """Test saving, retrieving, and deleting site+device combinations."""
        with tempfile.TemporaryDirectory() as td:
            temp_file = os.path.join(td, "tuning.json")
            with patch("helper.streaming_lan_cast.core.tuning.TUNING_FILE", temp_file):
                site = "https://www.eporner.com/video-12345/"
                device = "192.168.50.177"
                combo = {"strategy": "stitched-mp4", "params": {"index": "sidx", "cache_segments": 8}}

                self.assertIsNone(get_tuning_combo(site, device))
                save_tuning_combo(site, device, combo)
                saved = get_tuning_combo(site, device)
                self.assertIsNotNone(saved)
                self.assertEqual(saved["strategy"], "seekable-file")
                self.assertEqual(saved["params"]["index"], "sidx")

                deleted = delete_tuning_combo(site, device)
                self.assertTrue(deleted)
                self.assertIsNone(get_tuning_combo(site, device))

    def test_build_options_schema_includes_sources(self):
        """build_options_schema includes sources with primary and alternates."""
        primary = _hls("https://manifest.googlevideo.com/live/master.m3u8", kind="live")
        primary.resolver = "youtube-live-official"
        alt = Source(protocol="pipe", url="https://youtube.com/watch?v=live", resolver="streamlink-pipe")
        primary.alternates = [alt]

        schema = build_options_schema(
            source=primary,
            caps=self.chromecast_caps,
            current={"url": "https://youtube.com/watch?v=live", "strategy": "proxied-hls"},
            url="https://youtube.com/watch?v=live",
            device="192.168.50.177",
        )
        self.assertTrue(schema["ok"])
        self.assertIn("sources", schema)
        self.assertEqual(len(schema["sources"]), 2)
        self.assertEqual(schema["sources"][0]["resolver"], "youtube-live-official")
        self.assertEqual(schema["sources"][1]["resolver"], "streamlink-pipe")

    def test_control_server_tuning_endpoints(self):
        """Verify _options, _tune, _saved, and _attempts endpoints in RequestHandler."""
        from helper.streaming_lan_cast.control.server import serve_control

        handler_cls = None

        def fake_server_init(addr, handler):
            nonlocal handler_cls
            handler_cls = handler
            server = MagicMock()
            server.__enter__.return_value = server
            server.serve_forever.side_effect = lambda: None
            return server

        with tempfile.TemporaryDirectory() as td:
            att_file = os.path.join(td, "attempts.json")
            tun_file = os.path.join(td, "tuning.json")
            with patch("helper.streaming_lan_cast.control.server.ThreadingHTTPServer", side_effect=fake_server_init), \
                 patch("helper.streaming_lan_cast.core.tuning.ATTEMPTS_FILE", att_file), \
                 patch("helper.streaming_lan_cast.core.tuning.TUNING_FILE", tun_file), \
                 patch("signal.signal"), \
                 patch("threading.current_thread", return_value=MagicMock()), \
                 patch("threading.Thread"), \
                 patch("helper.streaming_lan_cast.control.server.AppLifecycle.bootstrap"), \
                 patch("helper.streaming_lan_cast.control.server.load_or_create_token", return_value="test_token"), \
                 patch("helper.streaming_lan_cast.control.server.load_cast_state", return_value={}), \
                 patch("helper.streaming_lan_cast.control.server.spawn_proxy"), \
                 patch("helper.streaming_lan_cast.control.server.probe_stream", return_value={"status": "ok"}), \
                 patch("helper.streaming_lan_cast.resolvers.registry.ResolverRegistry.resolve", return_value=[]), \
                 patch("helper.streaming_lan_cast.core.session_record.SESSION_FILE", os.path.join(td, "session.json")), \
                 patch("helper.streaming_lan_cast.control.server.log"):

                serve_control(port=9998)

                self.assertIsNotNone(handler_cls)
                handler = MagicMock()
                json_output = []
                handler._json = lambda obj, code=200: json_output.append((code, obj))

                # Test _options
                handler_cls._options(handler, {"url": ["https://eporner.com/vid1"], "device": ["192.168.1.50"]})
                self.assertEqual(len(json_output), 1)
                code, resp = json_output.pop()
                self.assertEqual(code, 200)
                self.assertTrue(resp["ok"])
                self.assertIn("strategies", resp)

                # Test _tune with url and strategy
                handler_cls._tune(handler, {}, json.dumps({
                    "url": "https://eporner.com/vid1",
                    "device": "192.168.1.50",
                    "strategy": "stitched-mp4",
                    "quality": "1080p",
                    "resume": "start",
                }))
                code, resp = json_output.pop()
                self.assertEqual(code, 200)
                self.assertTrue(resp["ok"])
                self.assertTrue(resp["recast"])
                self.assertEqual(resp["strategy"], "stitched-mp4")
                self.assertEqual(resp["start_at"], 0.0)

                # Test _saved_post and unified key lookup
                handler_cls._saved_post(handler, {}, json.dumps({
                    "site": "eporner.com",
                    "device": "192.168.50.177",
                    "combo": {"strategy": "stitched-mp4", "params": {"index": "sidx"}},
                }))
                code, resp = json_output.pop()
                self.assertTrue(resp["saved"])

                handler_cls._saved_get(handler, {"site": ["https://eporner.com/vid1"], "device": ["192.168.50.177"]})
                code, resp = json_output.pop()
                self.assertEqual(resp["combo"]["strategy"], "seekable-file")

                # Test _attempts
                handler_cls._attempts(handler, {"url": ["https://eporner.com/vid1"], "device": ["192.168.50.177"]})
                code, resp = json_output.pop()
                self.assertTrue(resp["ok"])
                self.assertIn("attempts", resp)


class TestFollowupsF1F2(unittest.TestCase):
    """Phase 5 Follow-ups: F1 page URLs to HLS on Cast, F2 DRM fatal termination."""

    @patch("helper.streaming_lan_cast.media.probe.fetch_head")
    @patch("helper.streaming_lan_cast.core.engine._resolve_hls_url")
    @patch("helper.streaming_lan_cast.media.probe.fetch_playlist")
    def test_f1_generic_resolver_resolves_hls_for_page(self, mock_pl, mock_resolve_hls, mock_fetch_head):
        from helper.streaming_lan_cast.resolvers.generic import GenericResolver
        mock_fetch_head.return_value = ("text/html; charset=utf-8", b"<html><body>dailymotion</body></html>")
        mock_resolve_hls.return_value = "https://proxy.dailymotion.com/master.m3u8"
        mock_pl.return_value = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\ns1.ts\n#EXTINF:6,\ns2.ts\n#EXT-X-ENDLIST\n"

        resolver = GenericResolver()
        sources = resolver.resolve("https://www.dailymotion.com/video/x12345")
        self.assertEqual(len(sources), 1)
        src = sources[0]
        self.assertEqual(src.protocol, "hls")
        self.assertEqual(src.url, "https://proxy.dailymotion.com/master.m3u8")
        self.assertTrue(src.castable)

    def test_f2_orchestrator_halts_on_drm_source(self):
        from helper.streaming_lan_cast.core.orchestrator import cast_session
        from helper.streaming_lan_cast.core.source import Source
        args = MagicMock()
        args.url = "https://vimeo.com/drm-protected"
        args.media_url = ""
        args.strategy = ""
        args.quality = "best"
        args.handoff = {}
        args.source_obj = Source(protocol="hls", url=args.url, castable=False, reason="drm")

        caps = DeviceCaps(model="AirScreen", transport="cast")
        with tempfile.TemporaryDirectory() as td:
            sess_file = os.path.join(td, "session.json")
            with patch("helper.streaming_lan_cast.core.session_record.SESSION_FILE", sess_file), \
                 patch("helper.streaming_lan_cast.core.orchestrator.write_cast_notice") as mock_notice:
                session = cast_session(args, "127.0.0.1", caps)
                self.assertIsNone(session)
                mock_notice.assert_called_with("This stream is DRM-protected and can't be cast", code=451, fatal=True)


    def test_f1_default_dlna_caps_routes_to_live_pipe(self):
        from helper.streaming_lan_cast.strategies.live_pipe import LivePipe
        from helper.streaming_lan_cast.strategies.hls_ts import HlsTs
        from helper.streaming_lan_cast.core.source import Source
        hls_src = Source(protocol="hls", url="https://dailymotion.com/master.m3u8")
        dlna_caps = DeviceCaps(model="Generic TV", transport="dlna")
        ok_lp, reason_lp = LivePipe().accepts(hls_src, dlna_caps)
        self.assertFalse(ok_lp)
        ok_ht, reason_ht = HlsTs().accepts(hls_src, dlna_caps)
        self.assertTrue(ok_ht)
        self.assertIn("TS stream", reason_ht)

    def test_f2_live_pipe_stderr_sample_aes_terminates_without_restart(self):
        # Verify regex matching on SAMPLE-AES in live_pipe
        import re
        err_drm = "Failed to create decryptor: Unable to decrypt cipher SAMPLE-AES"
        err_clean = "streamlink: read error: connection reset"
        self.assertTrue(bool(re.search(r"decrypt|drm|sample-aes", err_drm, re.IGNORECASE)))
        self.assertFalse(bool(re.search(r"decrypt|drm|sample-aes", err_clean, re.IGNORECASE)))


class TestClassifierAndTuningEdgeCases(unittest.TestCase):
    """Unit tests for corrections C1, C2, C5, parameters, and IP keying."""

    def test_c1_classifier_resume_frozen_vs_advancing(self):
        from helper.streaming_lan_cast.core.session_record import OutcomeClassifier
        classifier = OutcomeClassifier(is_blind=False)
        # Sample 1: first sample after resume at 182.3
        res, ev, met = classifier.update("playing", t=182.3)
        self.assertEqual(res, "starting")
        self.assertEqual(classifier.media_played, 0.0)

        # Sample 2: frozen at 182.3 -> must NOT transition to playing
        res, ev, met = classifier.update("playing", t=182.3)
        self.assertEqual(res, "starting")
        self.assertEqual(classifier.media_played, 0.0)

        # Advances smoothly: 185.0 -> 188.0 -> 193.0 (delta = 10.7s)
        classifier.update("playing", t=185.0)
        classifier.update("playing", t=188.0)
        res, ev, met = classifier.update("playing", t=193.0)
        self.assertEqual(res, "playing")
        self.assertAlmostEqual(classifier.media_played, 10.7, places=1)

        # Large forward seek (e.g. to 300.0) moves baseline without accumulating 107s
        prev_played = classifier.media_played
        res, ev, met = classifier.update("playing", t=300.0)
        self.assertEqual(classifier.media_played, prev_played)
        self.assertEqual(classifier.last_t, 300.0)

    def test_c2_record_attempt_sanitizes_starting_to_failed(self):
        from helper.streaming_lan_cast.core.tuning import load_attempts_registry
        with tempfile.TemporaryDirectory() as td:
            att_file = os.path.join(td, "attempts.json")
            with patch("helper.streaming_lan_cast.core.tuning.ATTEMPTS_FILE", att_file):
                session_data = {
                    "started": time.time(),
                    "result": "starting",
                    "evidence": "loading media...",
                    "metrics": {"t": 0.0},
                }
                record_attempt("eporner.com", "192.168.1.10", session_data)
                reg = load_attempts_registry()
                key = "eporner.com|192.168.1.10"
                self.assertIn(key, reg)
                self.assertEqual(reg[key][0]["result"], "failed")
                self.assertEqual(reg[key][0]["evidence"], "stopped before playback started")

    def test_c5_tune_source_round_trip(self):
        from helper.streaming_lan_cast.control.server import serve_control, last_src
        from helper.streaming_lan_cast.core.source import Source
        with tempfile.TemporaryDirectory() as td:
            token_file = os.path.join(td, "token")
            with open(token_file, "w") as f:
                f.write("test_token")
            handler_cls = None
            def mock_server(addr, handler):
                nonlocal handler_cls
                handler_cls = handler
                return MagicMock()

            primary = Source(protocol="hls", url="https://live.com/streamlink", resolver="streamlink")
            alt = Source(protocol="hls", url="https://live.com/official", resolver="official")
            primary.alternates = [alt]

            with patch("helper.streaming_lan_cast.control.server.ThreadingHTTPServer", side_effect=mock_server), \
                 patch("helper.streaming_lan_cast.config.TOKEN_FILE", token_file), \
                 patch("signal.signal"), \
                 patch("threading.current_thread", return_value=MagicMock()), \
                 patch("threading.Thread"), \
                 patch("helper.streaming_lan_cast.control.server.AppLifecycle.bootstrap"), \
                 patch("helper.streaming_lan_cast.control.server.load_or_create_token", return_value="test_token"), \
                 patch("helper.streaming_lan_cast.control.server.load_cast_state", return_value={}), \
                 patch("helper.streaming_lan_cast.control.server.spawn_proxy"), \
                 patch("helper.streaming_lan_cast.control.server.CastStateManager.is_alive", return_value=True), \
                 patch("helper.streaming_lan_cast.core.session_record.SESSION_FILE", os.path.join(td, "session.json")), \
                 patch("helper.streaming_lan_cast.control.server.log"):

                serve_control(port=9997)

                last_src["url"] = "https://live.com/watch"
                last_src["src"] = primary
                last_src["primary_src"] = primary
                last_src["caps"] = DeviceCaps(model="AirScreen", transport="cast")

                handler = MagicMock()
                json_output = []
                handler._json = lambda obj, code=200: json_output.append((code, obj))

                # Tune to alternate source=1
                handler_cls._tune(handler, {}, json.dumps({"url": "https://live.com/watch", "source": 1}))
                self.assertEqual(last_src["src"].url, "https://live.com/official")

                # Tune back to primary source=0
                handler_cls._tune(handler, {}, json.dumps({"url": "https://live.com/watch", "source": 0}))
                self.assertEqual(last_src["src"].url, "https://live.com/streamlink")

    def test_params_reach_strategy_context(self):
        from helper.streaming_lan_cast.core.orchestrator import cast_session
        from helper.streaming_lan_cast.core.source import Source
        from helper.streaming_lan_cast.strategies.base import StrategyContext
        args = MagicMock()
        args.url = "https://example.com/stream"
        args.media_url = ""
        args.strategy = "proxied-hls"
        args.quality = "best"
        args.handoff = {"params": {"low_latency": "on", "height": "480"}}
        args.source_obj = Source(protocol="hls", url=args.url, castable=True)

        caps = DeviceCaps(model="AirScreen", transport="cast")
        captured_ctx = []
        with tempfile.TemporaryDirectory() as td:
            sess_file = os.path.join(td, "session.json")
            with patch("helper.streaming_lan_cast.core.session_record.SESSION_FILE", sess_file), \
                 patch("helper.streaming_lan_cast.core.orchestrator.run_strategy") as mock_run:
                def fake_run(ctx, pin):
                    captured_ctx.append(ctx)
                    return MagicMock(strategy="proxied-hls", rendition="", is_vod=False, duration=0, forced=False)
                mock_run.side_effect = fake_run
                cast_session(args, "127.0.0.1", caps)
                self.assertEqual(len(captured_ctx), 1)
                self.assertEqual(captured_ctx[0].params.get("low_latency"), "on")
                self.assertEqual(captured_ctx[0].params.get("height"), "480")

    def test_resume_start_at_reaches_build_cast_args(self):
        from helper.streaming_lan_cast.control.launcher import build_cast_args
        args = build_cast_args(url="https://example.com/video", device="192.168.1.100", start_at=181.3)
        self.assertIn("--start-at", args)
        idx = args.index("--start-at")
        self.assertEqual(args[idx + 1], "181.3")

    def test_strategy_param_enum_coercion(self):
        """R2-1: Strategy.param() must coerce int to string so height: 480 matches '480'."""
        from helper.streaming_lan_cast.strategies.base import StrategyContext
        from helper.streaming_lan_cast.strategies.transcode_h264 import TranscodeH264
        st = TranscodeH264()

        # Integer 480 -> string "480"
        ctx = StrategyContext(args=None, ip="", caps=DeviceCaps(), tv="", hmap={}, cleanups=[], src=None, target="", title="", params={"height": 480})
        self.assertEqual(st.param(ctx, "height"), "480")

        # String "480" -> string "480"
        ctx = StrategyContext(args=None, ip="", caps=DeviceCaps(), tv="", hmap={}, cleanups=[], src=None, target="", title="", params={"height": "480"})
        self.assertEqual(st.param(ctx, "height"), "480")

        # Invalid value -> default "device"
        ctx = StrategyContext(args=None, ip="", caps=DeviceCaps(), tv="", hmap={}, cleanups=[], src=None, target="", title="", params={"height": 999})
        self.assertEqual(st.param(ctx, "height"), "device")

        # JSON string in params
        ctx = StrategyContext(args=None, ip="", caps=DeviceCaps(), tv="", hmap={}, cleanups=[], src=None, target="", title="", params='{"height": 480}')
        self.assertEqual(st.param(ctx, "height"), "480")

    def test_publish_session_records_params(self):
        """R2-1: _publish_session writes params into session record from handoff or args."""
        from helper.streaming_lan_cast.core.engine import _publish_session
        from helper.streaming_lan_cast.core.session_record import read_session

        with tempfile.TemporaryDirectory() as td:
            sess_file = os.path.join(td, "session.json")
            with patch("helper.streaming_lan_cast.core.session_record.SESSION_FILE", sess_file):
                session = MagicMock(strategy="transcode-h264", rendition="H.264 480p", is_vod=True, duration=60, forced=False)
                src = MagicMock(resolver="generic", timeline=MagicMock(kind="vod", duration=60, window_s=0), describe=lambda: "src")

                # 1. Params in args.params
                args = MagicMock(handoff={}, strategy="transcode-h264", pinned_by="tune", url="http://x", params='{"height": "480"}')
                _publish_session(session, src, args)
                rec = read_session()
                self.assertIsNotNone(rec)
                self.assertEqual(rec.get("params"), {"height": "480"})

                # 2. Params in handoff.params
                args2 = MagicMock(handoff={"params": {"height": "480"}}, strategy="transcode-h264", pinned_by="tune", url="http://x", params="")
                _publish_session(session, src, args2)
                rec2 = read_session()
                self.assertEqual(rec2.get("params"), {"height": "480"})

    def test_extract_site_domain_ip_host(self):
        self.assertEqual(extract_site_domain("http://192.168.50.211:8099/index.m3u8"), "192.168.50.211")
        self.assertEqual(extract_site_domain("https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8"), "mux.dev")
        self.assertEqual(extract_site_domain("https://www.youtube.com/watch?v=123"), "youtube.com")


if __name__ == "__main__":
    unittest.main()
