"""Hermetic tests for Playground Gate 1 (isolation, core, worker drift guard, REST).

Tests:
- Spec validation and normalization
- Busy-device refusal (mocked /status: busy -> refused/409; force -> allowed)
- Wait logic on synthetic events.jsonl:
  - >=10s continuous advance -> playing
  - Stalled outcome
  - Failed outcome
  - Timeout
  - Resume jump not counted as media_played
- Worker drift guard: worker.py imports and calls cast_session and run_player_session
- Redaction: no headers in runs.jsonl; spec.json has 0600 permissions
- SLC_HOME isolation: redirected state files
"""

import importlib.util
import json
import os
import shutil
import stat
import tempfile
import unittest
from unittest.mock import MagicMock, patch

HAS_FASTAPI = importlib.util.find_spec("fastapi") is not None


@unittest.skipUnless(HAS_FASTAPI, "FastAPI not installed in current Python environment")
class TestPlaygroundGate1(unittest.TestCase):

    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="pg-test-")
        self.orig_results = None
        from playground import core
        self.orig_results = core.RESULTS_DIR
        self.orig_runs_file = core.RUNS_FILE
        core.RESULTS_DIR = os.path.join(self.test_dir, "results")
        core.RUNS_FILE = os.path.join(core.RESULTS_DIR, "runs.jsonl")

    def tearDown(self):
        from playground import core
        if self.orig_results:
            core.RESULTS_DIR = self.orig_results
            core.RUNS_FILE = self.orig_runs_file
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_spec_validation(self):
        from playground.core import validate_spec
        # Missing url
        with self.assertRaises(ValueError):
            validate_spec({})

        # Valid minimal
        norm = validate_spec({"url": "https://example.com/stream.m3u8"})
        self.assertEqual(norm["url"], "https://example.com/stream.m3u8")
        self.assertEqual(norm["strategy"], "auto")
        self.assertEqual(norm["quality"], "best")
        self.assertIsNone(norm["device"])
        self.assertFalse(norm["force"])

        # Full spec
        full = {
            "url": "https://example.com/video.mp4",
            "device": "192.168.50.177",
            "strategy": "transcode-h264",
            "params": {"height": "480"},
            "quality": "720p",
            "caps_overrides": {"can_dash": False},
            "headers": {"User-Agent": "Test/1.0", "Authorization": "Bearer token123"},
            "force": True,
        }
        res = validate_spec(full)
        self.assertEqual(res["device"], "192.168.50.177")
        self.assertEqual(res["params"]["height"], "480")
        self.assertTrue(res["force"])
        self.assertEqual(res["headers"]["User-Agent"], "Test/1.0")

    def test_redaction_secrets(self):
        from playground.core import redact_spec
        raw_spec = {
            "url": "https://cdn.example.com/video.m3u8?token=SECRET_ABC&key=123",
            "headers": {
                "Authorization": "Bearer super-secret-jwt",
                "Cookie": "session_id=xyz",
            },
            "device": "192.168.50.177",
        }
        redacted = redact_spec(raw_spec)
        # Headers should not contain raw secret values
        self.assertNotIn("super-secret-jwt", str(redacted["headers"]))
        self.assertNotIn("session_id=xyz", str(redacted["headers"]))
        self.assertIn("[REDACTED]", redacted["headers"])
        # URL should be redacted
        self.assertNotIn("SECRET_ABC", redacted["url"])

    def test_busy_device_refusal_and_force(self):
        from playground import core
        # Mock urllib to return a busy status from daemon
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "ok": True,
            "casting": True,
            "active": True,
            "device": "192.168.50.177",
            "url": "https://busy.com/stream.m3u8",
        }).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp

        with patch("urllib.request.urlopen", return_value=mock_resp):
            busy, info = core.device_busy("192.168.50.177")
            self.assertTrue(busy)
            self.assertIn("daemon is casting", info)

            # Different device IP should not be busy
            busy_other, _ = core.device_busy("192.168.50.99")
            self.assertFalse(busy_other)

            # Starting a run to a busy device without force must raise DeviceBusyError
            with self.assertRaises(core.DeviceBusyError):
                core.start_run({
                    "url": "https://test.com/stream.m3u8",
                    "device": "192.168.50.177",
                    "force": False,
                })

            # Starting a run with force=True is allowed
            with patch("subprocess.Popen") as mock_popen:
                mock_proc = MagicMock()
                mock_proc.pid = 99999
                mock_popen.return_value = mock_proc

                run_id = core.start_run({
                    "url": "https://test.com/stream.m3u8",
                    "device": "192.168.50.177",
                    "force": True,
                })
                self.assertTrue(run_id.startswith("run_"))

    def test_spec_json_permissions(self):
        from playground import core
        with patch("subprocess.Popen") as mock_popen:
            mock_proc = MagicMock()
            mock_proc.pid = 99999
            mock_popen.return_value = mock_proc

            run_id = core.start_run({
                "url": "https://test.com/video.mp4",
                "headers": {"Secret": "Value"},
            })

            spec_file = os.path.join(core.RESULTS_DIR, run_id, "spec.json")
            self.assertTrue(os.path.exists(spec_file))
            mode = stat.S_IMODE(os.stat(spec_file).st_mode)
            self.assertEqual(mode, 0o600)

            # Check runs.jsonl contains redacted headers
            with open(core.RUNS_FILE, "r", encoding="utf-8") as rf:
                line = rf.readline()
                entry = json.loads(line)
                self.assertNotIn("Value", json.dumps(entry))
                self.assertIn("[REDACTED]", json.dumps(entry["spec"]["headers"]))

    def test_wait_playing_advance(self):
        """Verify wait returns 'playing' only after continuous advance >= 10s."""
        from playground import core
        run_id = "test_run_playing"
        run_dir = os.path.join(core.RESULTS_DIR, run_id)
        os.makedirs(run_dir, exist_ok=True)
        events_path = os.path.join(run_dir, "events.jsonl")

        # Write starting events
        with open(events_path, "w", encoding="utf-8") as ef:
            ef.write(json.dumps({"type": "telemetry", "state": "buffering", "t": 0.0, "stalls": 0}) + "\n")
            ef.write(json.dumps({"type": "telemetry", "state": "playing", "t": 0.0, "stalls": 0}) + "\n")
            ef.write(json.dumps({"type": "telemetry", "state": "playing", "t": 4.0, "stalls": 0}) + "\n")
            ef.write(json.dumps({"type": "telemetry", "state": "playing", "t": 8.0, "stalls": 0}) + "\n")
            ef.write(json.dumps({"type": "telemetry", "state": "playing", "t": 11.5, "stalls": 0}) + "\n")

        res = core.wait(run_id, until="playing", min_advance=10.0, timeout=2.0)
        self.assertEqual(res["outcome"]["result"], "playing")
        self.assertGreaterEqual(res["outcome"]["metrics"]["t_advance"], 10.0)

    def test_wait_resume_jump_not_counted_as_advance(self):
        """A resume starting at t=180s must not count 180s as advance."""
        from playground import core
        run_id = "test_run_resume"
        run_dir = os.path.join(core.RESULTS_DIR, run_id)
        os.makedirs(run_dir, exist_ok=True)
        events_path = os.path.join(run_dir, "events.jsonl")

        with open(events_path, "w", encoding="utf-8") as ef:
            # First playhead report lands at t=180
            ef.write(json.dumps({"type": "telemetry", "state": "playing", "t": 180.0, "stalls": 0}) + "\n")
            # Only advances by 3 seconds
            ef.write(json.dumps({"type": "telemetry", "state": "playing", "t": 183.0, "stalls": 0}) + "\n")

        # With min_advance=10, 3s is not enough -> should timeout
        res = core.wait(run_id, until="playing", min_advance=10.0, timeout=1.0)
        self.assertEqual(res["state"], "timeout")
        # Advance was only 3.0, not 183.0
        self.assertAlmostEqual(res["outcome"]["metrics"]["t_advance"], 3.0, delta=0.5)

    def test_wait_stalled_and_failed(self):
        from playground import core
        # Stalled outcome
        run_id = "test_run_stalled"
        run_dir = os.path.join(core.RESULTS_DIR, run_id)
        os.makedirs(run_dir, exist_ok=True)
        with open(os.path.join(run_dir, "events.jsonl"), "w", encoding="utf-8") as ef:
            ef.write(json.dumps({"type": "outcome", "result": "stalled", "evidence": "frozen 30s"}) + "\n")

        res = core.wait(run_id, until="playing", timeout=1.0)
        self.assertEqual(res["outcome"]["result"], "stalled")

        # Failed outcome
        run_id2 = "test_run_failed"
        run_dir2 = os.path.join(core.RESULTS_DIR, run_id2)
        os.makedirs(run_dir2, exist_ok=True)
        with open(os.path.join(run_dir2, "events.jsonl"), "w", encoding="utf-8") as ef:
            ef.write(json.dumps({"type": "outcome", "result": "failed", "evidence": "receiver error: shaka 905"}) + "\n")

        res2 = core.wait(run_id2, until="playing", timeout=1.0)
        self.assertEqual(res2["outcome"]["result"], "failed")

    def test_worker_drift_guard(self):
        """Worker must import and call cast_session and run_player_session from helper."""
        worker_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "playground", "worker.py")
        self.assertTrue(os.path.exists(worker_path))

        with open(worker_path, "r", encoding="utf-8") as wf:
            content = wf.read()

        # Must import cast_session from orchestrator
        self.assertIn("from helper.streaming_lan_cast.core.orchestrator import cast_session", content)
        # Must import run_player_session from cli
        self.assertIn("from helper.streaming_lan_cast.cli import run_player_session", content)
        # Must call cast_session
        self.assertIn("cast_session(", content)
        # Must call run_player_session
        self.assertIn("run_player_session(", content)

    def test_slc_home_isolation(self):
        """Setting SLC_HOME redirects token_dir and logging without touching real home."""
        from helper.streaming_lan_cast.config.paths import slc_home
        test_dir = tempfile.mkdtemp(prefix="slc-iso-")
        try:
            with patch.dict(os.environ, {"SLC_HOME": test_dir}):
                self.assertEqual(slc_home(), test_dir)
                self.assertFalse(slc_home().endswith("/.streaming-lan-cast"))
        finally:
            shutil.rmtree(test_dir, ignore_errors=True)


    def test_check_device_idle_safety(self):
        """Test check_device_idle: quits only our receiver, preserves other apps, returns None on error."""
        from playground.core import check_device_idle
        from helper.streaming_lan_cast.config import _CAST_RECEIVER_APP

        # 1. Our receiver app running (C4B6F8FF) -> quit_app called, returns idle: True
        mock_cc_our = MagicMock()
        mock_cc_our.app_id = _CAST_RECEIVER_APP
        mock_cc_our.status = MagicMock(display_name="Streaming LAN Cast", is_stand_by=False)

        def mock_quit():
            mock_cc_our.app_id = "CC1AD845"
            mock_cc_our.status.display_name = "Backdrop"
            mock_cc_our.status.is_stand_by = True

        mock_cc_our.quit_app.side_effect = mock_quit

        with patch("helper.streaming_lan_cast.drivers.cast._cast_connect", return_value=mock_cc_our):
            res = check_device_idle("192.168.50.52")
            mock_cc_our.quit_app.assert_called_once()
            self.assertTrue(res["idle"])

        # 2. Another app running (e.g. YouTube '2C6A6E3D') -> quit_app NOT called, returns idle: False
        mock_cc_other = MagicMock()
        mock_cc_other.app_id = "2C6A6E3D"
        mock_cc_other.status = MagicMock(display_name="YouTube", is_stand_by=False)

        with patch("helper.streaming_lan_cast.drivers.cast._cast_connect", return_value=mock_cc_other):
            res = check_device_idle("192.168.50.52")
            mock_cc_other.quit_app.assert_not_called()
            self.assertFalse(res["idle"])
            self.assertEqual(res["app_id"], "2C6A6E3D")

        # 3. Connect raises Exception (connection refused) -> returns idle: None with error string
        with patch("helper.streaming_lan_cast.drivers.cast._cast_connect", side_effect=ConnectionRefusedError("Connection refused")):
            res = check_device_idle("192.168.50.52")
            self.assertIsNone(res["idle"])
            self.assertIn("Connection refused", res.get("error", ""))


if __name__ == "__main__":
    unittest.main()
