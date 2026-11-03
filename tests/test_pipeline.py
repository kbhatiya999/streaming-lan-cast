"""Unit tests for core/pipeline.py (MediaPipeline subprocess supervision and stderr draining)."""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from helper.streaming_lan_cast.core.logging import LogManager
from helper.streaming_lan_cast.core.pipeline import MediaPipeline


class TestMediaPipeline(unittest.TestCase):
    """Test suite for MediaPipeline process supervision, pipe draining, and cleanup."""

    def test_pipeline_temp_dir_lifecycle(self):
        pipeline = MediaPipeline(name="test-temp")
        d = pipeline.create_temp_dir()
        self.assertTrue(os.path.isdir(d))

        # Create dummy file inside
        dummy = os.path.join(d, "file.txt")
        with open(dummy, "w") as f:
            f.write("content")
        self.assertTrue(os.path.exists(dummy))

        # Close should purge temp dir
        pipeline.close()
        self.assertFalse(os.path.exists(d))

    def test_context_manager_cleanup(self):
        saved_d = None
        with MediaPipeline(name="test-ctx") as pipe:
            saved_d = pipe.create_temp_dir()
            self.assertTrue(os.path.isdir(saved_d))
        self.assertFalse(os.path.exists(saved_d))

    def test_cleanup_callbacks_lifo(self):
        calls = []
        pipeline = MediaPipeline(name="test-cleanup")
        pipeline.add_cleanup(lambda: calls.append("first"))
        pipeline.add_cleanup(lambda: calls.append("second"))
        pipeline.close()

        # Should execute in LIFO order
        self.assertEqual(calls, ["second", "first"])

    def test_non_blocking_stderr_drain(self):
        """Verify that child process writing >128KB to stderr does not hang in 64KB pipe buffer deadlock."""
        # A child python process that writes 200KB of stderr lines
        script = (
            "import sys\n"
            "for i in range(2000):\n"
            "    sys.stderr.write(f'stderr diagnostic log line {i:05d} with extra padding 0123456789\\n')\n"
            "    sys.stderr.flush()\n"
        )
        with patch.object(LogManager, "log_binary_stderr"):
            with MediaPipeline(name="test-drain") as pipe:
                proc = pipe.spawn([sys.executable, "-c", script], tool="ffmpeg")
                self.assertTrue(pipe.is_alive() or proc.poll() is not None)
                # Wait for child process to complete without hanging
                rc = proc.wait(timeout=5.0)
                self.assertEqual(rc, 0)

    def test_terminate_process_tree(self):
        """Verify that spawned long-running process is cleanly terminated on close."""
        pipeline = MediaPipeline(name="test-term")
        # Run a sleep process
        proc = pipeline.spawn([sys.executable, "-c", "import time; time.sleep(30)"], tool="test")
        self.assertIsNone(proc.poll())
        self.assertTrue(pipeline.is_alive())

        pipeline.close()
        # After close, process must not be running
        self.assertIsNotNone(proc.poll())
        self.assertFalse(pipeline.is_alive())

    def test_wait_for_file_success(self):
        with MediaPipeline(name="test-wait-ok") as pipe:
            d = pipe.create_temp_dir()
            target = os.path.join(d, "ready.txt")
            # Child creates file after 0.2s
            cmd = [sys.executable, "-c", f"import time; time.sleep(0.2); open({repr(target)}, 'w').write('ok')"]
            pipe.spawn(cmd, tool="test")
            self.assertTrue(pipe.wait_for_file(target, timeout=2.0, interval=0.05))
            self.assertTrue(os.path.exists(target))

    def test_wait_for_file_aborts_on_process_crash(self):
        with MediaPipeline(name="test-wait-crash") as pipe:
            d = pipe.create_temp_dir()
            target = os.path.join(d, "never_created.txt")
            # Child exits immediately with error code 1
            cmd = [sys.executable, "-c", "import sys; sys.exit(1)"]
            pipe.spawn(cmd, tool="test")
            t0 = time.monotonic()
            # Should abort quickly without waiting the full 3.0s timeout
            result = pipe.wait_for_file(target, timeout=3.0, interval=0.05)
            elapsed = time.monotonic() - t0
            self.assertFalse(result)
            self.assertLess(elapsed, 1.5)


if __name__ == "__main__":
    unittest.main()
