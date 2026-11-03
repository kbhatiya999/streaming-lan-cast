"""Unit tests for streaming_lan_cast smart logging architecture."""

import logging
import os
import shutil
import tempfile
import time
import unittest

from helper.streaming_lan_cast.core.logging import (
    BinaryStderrClassifier,
    ChromecastNoiseFilter,
    LogManager,
    RateLimitFilter,
    RingBufferHandler,
)
from helper.streaming_lan_cast.utils import log


class TestSmartLogging(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="slc_log_test_")
        LogManager.setup(
            process_type="daemon",
            level="DEBUG",
            log_dir=self.test_dir,
            console=False,
        )

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_chromecast_noise_filter(self):
        """Verifies heartbeats are dropped while media states and connections are kept."""
        flt = ChromecastNoiseFilter()

        def make_record(msg):
            return logging.LogRecord(
                name="pychromecast",
                level=logging.DEBUG,
                pathname="test.py",
                lineno=10,
                msg=msg,
                args=(),
                exc_info=None,
            )

        # Heartbeat noise must be dropped (return False)
        self.assertFalse(flt.filter(make_record('{"type": "PING"}')))
        self.assertFalse(flt.filter(make_record('{"type": "PONG"}')))
        self.assertFalse(flt.filter(make_record('{"type":"PING"}')))
        self.assertFalse(flt.filter(make_record('urn:x-cast:com.google.cast.tp.heartbeat')))
        self.assertFalse(flt.filter(make_record('Sending heartbeat ping')))

        # High-value diagnostic signals must pass (return True)
        self.assertTrue(flt.filter(make_record('Connecting to Chromecast at 192.168.50.177:8009')))
        self.assertTrue(flt.filter(make_record('App C4B6F8FF launched successfully')))
        self.assertTrue(flt.filter(make_record('PlayerState changed to BUFFERING')))
        self.assertTrue(flt.filter(make_record('PlayerState changed to PLAYING')))
        self.assertTrue(flt.filter(make_record('Volume updated to 0.75')))

    def test_rate_limit_filter(self):
        """Verifies identical consecutive messages within 5s are deduplicated."""
        flt = RateLimitFilter(window_seconds=1.0)

        record1 = logging.LogRecord("cast", logging.INFO, "f.py", 1, "test message", (), None)
        record2 = logging.LogRecord("cast", logging.INFO, "f.py", 1, "different message", (), None)

        # First time seen: passes
        self.assertTrue(flt.filter(record1))
        # Second time immediately: suppressed
        self.assertFalse(flt.filter(record1))
        # Different message: passes
        self.assertTrue(flt.filter(record2))

        # After window expires: passes again
        time.sleep(1.05)
        self.assertTrue(flt.filter(record1))

    def test_ring_buffer_handler(self):
        """Verifies in-memory ring buffer keeps at most capacity elements."""
        ring = RingBufferHandler(capacity=5)
        ring.setFormatter(logging.Formatter("%(message)s"))
        logger = logging.getLogger("test_ring")
        logger.handlers.clear()
        logger.addHandler(ring)
        logger.setLevel(logging.INFO)

        for i in range(10):
            logger.info(f"msg {i}")

        tail = ring.get_tail(10)
        self.assertEqual(len(tail), 5)
        self.assertEqual(tail, ["msg 5", "msg 6", "msg 7", "msg 8", "msg 9"])

        # Fetch smaller slice
        tail_sub = ring.get_tail(2)
        self.assertEqual(tail_sub, ["msg 8", "msg 9"])

    def test_binary_stderr_classifier(self):
        """Verifies classification of external binary outputs."""
        # ffmpeg
        lvl, msg = BinaryStderrClassifier.classify_ffmpeg("frame=   50 fps=25 q=-1.0 size= 256kB")
        self.assertEqual(lvl, logging.DEBUG)

        lvl, msg = BinaryStderrClassifier.classify_ffmpeg("[error] Server returned 404 Not Found")
        self.assertEqual(lvl, logging.ERROR)

        lvl, msg = BinaryStderrClassifier.classify_ffmpeg("DTS discontinuity in stream 0")
        self.assertEqual(lvl, logging.WARNING)

        # yt-dlp
        lvl, msg = BinaryStderrClassifier.classify_ytdlp("WARNING: [youtube] No supported JavaScript runtime could be found")
        self.assertEqual(lvl, logging.DEBUG)

        lvl, msg = BinaryStderrClassifier.classify_ytdlp("ERROR: [youtube] Video unavailable")
        self.assertEqual(lvl, logging.ERROR)

        # streamlink
        lvl, msg = BinaryStderrClassifier.classify_streamlink("[error] Failed to read stream")
        self.assertEqual(lvl, logging.ERROR)

    def test_log_manager_file_output(self):
        """Verifies LogManager writes formatted entries to target file."""
        log_file = os.path.join(self.test_dir, "daemon.log")
        self.assertTrue(os.path.exists(log_file))

        test_msg = f"hello-daemon-{time.time()}"
        LogManager.get_logger("cast").info(test_msg)

        tail = LogManager.read_file_tail(log_file, 10)
        self.assertTrue(any(test_msg in line for line in tail))

    def test_backward_compatible_log_entrypoint(self):
        """Verifies utils.log() works seamlessly and preserves tags."""
        test_msg = f"backward-compat-test-{time.time()}"
        log(f"control: {test_msg}")

        tail = LogManager.get_tail(10)
        self.assertTrue(any(test_msg in line for line in tail))

    def test_dynamic_level_reconfiguration(self):
        """Verifies set_level dynamically changes root and subsystem levels."""
        self.assertEqual(LogManager.get_level(), "DEBUG")
        LogManager.set_level("WARNING")
        self.assertEqual(LogManager.get_level(), "WARNING")

        LogManager.set_level("DEBUG", subsystem="ffmpeg")
        self.assertEqual(logging.getLogger("slc.ffmpeg").level, logging.DEBUG)

    def test_config_ini_loading(self):
        """Verifies LogManager parses [logging] from config.ini correctly."""
        ini_path = os.path.join(self.test_dir, "config.ini")
        with open(ini_path, "w", encoding="utf-8") as f:
            f.write("""[logging]
level = WARNING
cast = DEBUG
pipeline = INFO
""")
        LogManager.setup(
            process_type="daemon",
            log_dir=self.test_dir,
            console=False,
            config_file=ini_path,
        )
        self.assertEqual(LogManager.get_level(), "WARNING")
        self.assertEqual(logging.getLogger("slc.cast").level, logging.DEBUG)
        self.assertEqual(logging.getLogger("slc.pipeline").level, logging.INFO)


if __name__ == "__main__":
    unittest.main()
