"""Unit tests for PlaybackClock, Pacer, NullPacer, and FetchClient pacing enforcement."""

import os
import re
import time
import unittest
from unittest import mock

from helper.streaming_lan_cast.core.pacer import NullPacer, Pacer, PlaybackClock
from helper.streaming_lan_cast.servers.fetch import FetchClient, FetchError, FetchResponse


class TestPlaybackClock(unittest.TestCase):
    def test_initial_position_and_extrapolation(self):
        clock = PlaybackClock(start_offset=10.0)
        self.assertAlmostEqual(clock.position(), 10.0, delta=0.2)

    def test_report_and_fresh_extrapolation(self):
        clock = PlaybackClock(start_offset=0.0)
        clock.report(pos_s=50.0)
        # Immediately after report, position should be ~50.0
        self.assertAlmostEqual(clock.position(), 50.0, delta=0.1)

        # 0.5s later, position should extrapolate to ~50.5
        time.sleep(0.1)
        self.assertGreaterEqual(clock.position(), 50.05)

    def test_stale_report_holds_after_the_cap(self):
        # a renderer that stops reporting: the position advances at most STALE_S past the last report
        clock = PlaybackClock(start_offset=20.0)
        clock.report(pos_s=100.0, at=time.monotonic() - 600.0)
        self.assertAlmostEqual(clock.position(), 100.0 + PlaybackClock.STALE_S, delta=0.5)

    def test_paused_renderer_holds_the_position(self):
        clock = PlaybackClock()
        clock.report(pos_s=300.0, at=time.monotonic() - 5.0)
        clock.set_playing(False)                # paused or buffering
        held = clock.position()
        self.assertAlmostEqual(held, 305.0, delta=0.5)
        time.sleep(0.2)
        self.assertEqual(clock.position(), held)
        clock.set_playing(True)
        time.sleep(0.2)
        self.assertGreater(clock.position(), held)

    def test_report_carries_duration(self):
        clock = PlaybackClock()
        clock.report(pos_s=10.0, duration=2248.0)
        self.assertEqual(clock.duration, 2248.0)

    def test_seek_resets_timeline(self):
        clock = PlaybackClock(start_offset=0.0)
        clock.report(pos_s=30.0)
        clock.seek(pos_s=120.0)
        self.assertAlmostEqual(clock.position(), 120.0, delta=0.1)


class TestPacer(unittest.TestCase):
    def test_admit_within_window(self):
        clock = PlaybackClock(start_offset=100.0)
        pacer = Pacer(clock, max_ahead_s=60.0)

        # Media at 120s is 20s ahead, well within 60s window -> no hold back
        wait_s = pacer.admit(media_t=120.0, sleep=False)
        self.assertEqual(wait_s, 0.0)
        self.assertEqual(pacer.hold_backs, 0)

    def test_admit_exceeds_window(self):
        clock = PlaybackClock(start_offset=100.0)
        pacer = Pacer(clock, max_ahead_s=60.0)

        # Media at 170s is 70s ahead, 10s past 60s limit -> wait 8s (capped at 8.0)
        wait_s = pacer.admit(media_t=170.0, sleep=False)
        self.assertEqual(wait_s, 8.0)
        self.assertEqual(pacer.hold_backs, 1)
        self.assertEqual(pacer.longest_hold, 8.0)
        self.assertAlmostEqual(pacer.peak_ahead, 70.0, delta=0.5)

    def test_admit_small_excess(self):
        clock = PlaybackClock(start_offset=100.0)
        pacer = Pacer(clock, max_ahead_s=60.0)

        # Media at 163s is 63s ahead, 3s past limit -> wait 3s
        wait_s = pacer.admit(media_t=163.0, sleep=False)
        self.assertAlmostEqual(wait_s, 3.0, delta=0.1)
        self.assertEqual(pacer.hold_backs, 1)

    def test_admit_none_media_t(self):
        clock = PlaybackClock(start_offset=100.0)
        pacer = Pacer(clock, max_ahead_s=60.0)

        # None (metadata/playlist) passes untouched
        self.assertEqual(pacer.admit(media_t=None, sleep=False), 0.0)

    def test_drip_rate(self):
        clock = PlaybackClock()
        pacer = Pacer(clock, max_ahead_s=60.0)
        # 8,000,000 bps -> 1,000,000 B/s * 1.2 = 1,200,000 B/s
        rate = pacer.drip_rate(bitrate_bps=8_000_000)
        self.assertAlmostEqual(rate, 1_200_000.0)
        self.assertIsNone(pacer.drip_rate(bitrate_bps=None))

    def test_summary(self):
        clock = PlaybackClock(start_offset=0.0)
        pacer = Pacer(clock, max_ahead_s=60.0)
        self.assertIn("held back 0 times", pacer.summary())
        pacer.admit(media_t=70.0, sleep=False)
        self.assertIn("held back 1 times", pacer.summary())


class TestNullPacer(unittest.TestCase):
    def test_null_pacer_admits_everything(self):
        np = NullPacer()
        self.assertEqual(np.admit(media_t=99999.0), 0.0)
        self.assertIsNone(np.drip_rate(1000000))
        self.assertEqual(np.summary(), "pacer: null")
        self.assertEqual(np.max_bytes, 1048576)


class TestFetchClientPacerIntegration(unittest.TestCase):
    def test_mandatory_pacer_argument(self):
        with self.assertRaises(TypeError):
            FetchClient()
        with self.assertRaises(TypeError):
            FetchClient(None)

    def test_null_pacer_rejects_content_length_over_1mb(self):
        client = FetchClient(NullPacer())
        client._requests_sess = mock.Mock()
        large_headers = {"Content-Length": "1048577", "Content-Type": "video/mp4"}
        resp = FetchResponse(200, large_headers, reader=b"")
        with mock.patch.object(client, "_fetch_requests", return_value=resp):
            with self.assertRaises(FetchError) as ctx:
                client.fetch("http://example.com/huge.mp4")
            self.assertEqual(ctx.exception.code, 413)
            self.assertIn("NullPacer", ctx.exception.reason)

    def test_null_pacer_rejects_streamed_bytes_over_1mb(self):
        client = FetchClient(NullPacer())
        client._requests_sess = mock.Mock()
        # Response has no Content-Length but streams 1.1 MB
        chunk = b"x" * 65536
        stream_chunks = [chunk] * 20  # 1,310,720 bytes > 1MB

        def chunk_iter():
            for c in stream_chunks:
                yield c

        class MockReader:
            def iter_content(self, chunk_size=65536):
                return chunk_iter()
            def read(self, n=-1):
                return b"".join(stream_chunks)
            def close(self):
                pass

        resp = FetchResponse(200, {}, reader=MockReader(), pacer=client.pacer)
        with mock.patch.object(client, "_fetch_requests", return_value=resp):
            with self.assertRaises(FetchError) as ctx:
                client.fetch_bytes("http://example.com/stream.mp4")
            self.assertEqual(ctx.exception.code, 413)

    def test_pacer_admit_called_with_media_t(self):
        clock = PlaybackClock(start_offset=0.0)
        pacer = Pacer(clock, max_ahead_s=60.0)
        client = FetchClient(pacer)
        client._requests_sess = mock.Mock()

        resp = FetchResponse(200, {}, reader=b"small_media")
        with mock.patch.object(client, "_fetch_requests", return_value=resp):
            with mock.patch.object(pacer, "admit", return_value=0.0) as mock_admit:
                client.fetch("http://example.com/seg1.ts", media_t=45.0)
                mock_admit.assert_called_once_with(45.0, what="http://example.com/seg1.ts")

    def test_time_mapper_derives_media_t_from_range(self):
        clock = PlaybackClock(start_offset=0.0)
        pacer = Pacer(clock, max_ahead_s=60.0)
        # 1000 bytes = 1.0 second
        mapper = lambda offset: offset / 1000.0
        client = FetchClient(pacer, time_mapper=mapper)
        client._requests_sess = mock.Mock()

        resp = FetchResponse(200, {}, reader=b"range_data")
        with mock.patch.object(client, "_fetch_requests", return_value=resp):
            with mock.patch.object(pacer, "admit", return_value=0.0) as mock_admit:
                client.fetch("http://example.com/file.mp4", range_header="bytes=5000-9999")
                mock_admit.assert_called_once_with(5.0, what="http://example.com/file.mp4")


class TestAntiCircumvention(unittest.TestCase):
    """Hermetic test verifying that servers and strategies do not bypass FetchClient for site requests."""

    def test_no_bare_urlopen_or_requests_in_servers_and_strategies(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        target_dirs = [
            os.path.join(repo_root, "helper", "streaming_lan_cast", "servers"),
            os.path.join(repo_root, "helper", "streaming_lan_cast", "strategies"),
        ]

        # Allowed files that implement HTTP sessions or local handling:
        allowed_files = {"fetch.py", "browser_session.py"}
        forbidden_patterns = [
            re.compile(r"urllib\.request\.urlopen\("),
            re.compile(r"requests\.get\("),
            re.compile(r"requests\.Session\("),
        ]

        violations = []
        for d in target_dirs:
            for root, _, files in os.walk(d):
                for f in files:
                    if not f.endswith(".py") or f in allowed_files:
                        continue
                    path = os.path.join(root, f)
                    with open(path, "r", encoding="utf-8") as fh:
                        for line_no, line in enumerate(fh, 1):
                            sline = line.strip()
                            if sline.startswith("#"):
                                continue
                            for pat in forbidden_patterns:
                                if pat.search(line):
                                    violations.append(f"{os.path.relpath(path, repo_root)}:{line_no}: {sline}")

        self.assertEqual(
            violations,
            [],
            msg=f"Found code bypassing FetchClient entry point:\n" + "\n".join(violations),
        )


if __name__ == "__main__":
    unittest.main()


class TestDripOnlyPastTheWindow(unittest.TestCase):
    """The drip slows only bytes past the window; inside it the body streams at full speed."""

    def _time(self, media_t, pos, body=3_000_000, bitrate=8_000_000):
        from helper.streaming_lan_cast.servers.fetch import FetchResponse
        clock = PlaybackClock()
        clock.report(pos)
        pacer = Pacer(clock, max_ahead_s=180.0)
        r = FetchResponse(206, {}, b"x" * body, pacer=pacer, drip_bps=bitrate, media_t=media_t)
        t0 = time.monotonic()
        n = sum(len(c) for c in r.iter_content(262144))
        return n, time.monotonic() - t0

    def test_inside_the_window_is_full_speed(self):
        n, dt = self._time(media_t=605.0, pos=600.0)
        self.assertEqual(n, 3_000_000)
        self.assertLess(dt, 0.3)            # the old always-on drip took ~2.5 s here

    def test_past_the_window_drips_at_bitrate_x_1_2(self):
        n, dt = self._time(media_t=900.0, pos=600.0)     # 300 s ahead
        rate = n / dt
        self.assertLess(rate, 8_000_000 / 8 * 1.2 * 1.25)  # ~1.2 MB/s, with slack for timing
        self.assertGreater(dt, 1.5)

    def test_crossing_the_limit_mid_body_drips_only_the_rest(self):
        # 8 Mbit/s = 1 MB/s of media: starting 178 s ahead, the first ~2 MB are inside the window
        n, dt = self._time(media_t=778.0, pos=600.0, body=4_000_000)
        self.assertEqual(n, 4_000_000)
        self.assertGreater(dt, 1.0)         # the ~2 MB past the limit dripped
        self.assertLess(dt, 3.0)            # the ~2 MB inside it did not


class TestNullPacerCallSites(unittest.TestCase):
    def test_null_pacer_cap_is_configurable_for_playlists(self):
        self.assertEqual(NullPacer().max_bytes, 1048576)
        self.assertEqual(NullPacer(max_bytes=5 * 1024 * 1024).max_bytes, 5 * 1024 * 1024)

    def test_segment_check_uses_a_range_and_survives_a_big_segment(self):
        from unittest import mock
        from helper.streaming_lan_cast.servers import hls_proxy
        from helper.streaming_lan_cast.servers.fetch import FetchClient, FetchError
        seen = {}
        def fake_fetch(self, url, headers=None, timeout=12.0, range_header=None, **kw):
            seen["range"] = range_header
            raise FetchError(413, "body is 2000000 bytes")   # host ignored the Range
        with mock.patch.object(FetchClient, "fetch", fake_fetch):
            self.assertTrue(hls_proxy._seg_answers("https://cdn.example/seg1.ts", {}))
        self.assertEqual(seen["range"], "bytes=0-1023")

    def test_cast_context_without_pacer_gets_a_real_one(self):
        from unittest import mock
        from helper.streaming_lan_cast.core.session import DeviceCaps
        from helper.streaming_lan_cast.strategies.base import StrategyContext
        ctx = StrategyContext(args=mock.Mock(cast=True, port=0), ip="", caps=DeviceCaps(), tv="", hmap={},
                              cleanups=[], src=None, target="", title="")
        self.assertFalse(getattr(ctx.pacer, "is_null", False))
        ctx2 = StrategyContext(args=None, ip="", caps=DeviceCaps(), tv="", hmap={}, cleanups=[], src=None,
                               target="", title="")
        self.assertTrue(ctx2.pacer.is_null)
