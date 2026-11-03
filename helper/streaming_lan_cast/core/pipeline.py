"""MediaPipeline: Subprocess supervision, non-blocking stderr draining, and resource lifecycle management."""

import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .logging import LogManager
from .platform import PLATFORM


class MediaPipeline:
    """Manages the lifecycle of media subprocesses, non-blocking pipe drains,

    temporary directories, and guaranteed escalated teardown.
    """

    def __init__(self, name: str = "media-pipeline") -> None:
        self.name = name
        self.logger = logging.getLogger(f"slc.pipeline.{name}")
        self._lock = threading.Lock()
        self._processes: List[subprocess.Popen] = []
        self._temp_dirs: List[str] = []
        self._cleanups: List[Callable[[], Any]] = []
        self._drain_threads: List[threading.Thread] = []
        self._closed: bool = False

    def create_temp_dir(self, prefix: Optional[str] = None) -> str:
        """Create a temporary directory tracked by this pipeline for automatic removal."""
        pfx = prefix or f"slc-{self.name}-"
        d = tempfile.mkdtemp(prefix=pfx)
        with self._lock:
            self._temp_dirs.append(d)
        return d

    def _resolve_tool_name(self, cmd: List[str]) -> str:
        """Heuristically extract tool identifier from command executable."""
        if not cmd:
            return "subprocess"
        base = os.path.basename(str(cmd[0])).lower().replace(".exe", "")
        for tool in ("ffmpeg", "yt-dlp", "ytdlp", "streamlink"):
            if tool in base:
                return "yt-dlp" if "ytdlp" in tool else tool
        return base

    def spawn(
        self,
        cmd: List[str],
        *,
        tool: Optional[str] = None,
        stdin=None,
        stdout=None,
        stderr=None,
        cwd=None,
        env=None,
        preexec_fn=None,
        creationflags=None,
    ) -> subprocess.Popen:
        """Spawn a child process with non-blocking stderr drain and tree supervision.

        If stderr is None or subprocess.PIPE, a dedicated daemon thread is attached
        to read lines and route them to LogManager.log_binary_stderr, preventing
        OS pipe buffer deadlocks.
        """
        with self._lock:
            if self._closed:
                raise RuntimeError(f"Cannot spawn process: MediaPipeline '{self.name}' is closed")

        tool_name = tool or self._resolve_tool_name(cmd)

        if stdin is None:
            stdin = subprocess.DEVNULL
        if preexec_fn is None:
            preexec_fn = PLATFORM.get_preexec_fn()
        if creationflags is None:
            creationflags = PLATFORM.get_creationflags()

        pipe_stderr = (stderr is None or stderr == subprocess.PIPE)
        actual_stderr = subprocess.PIPE if pipe_stderr else stderr

        kw: Dict[str, Any] = {
            "stdin": stdin,
            "stdout": stdout,
            "stderr": actual_stderr,
            "cwd": cwd,
            "env": env,
        }
        if creationflags:
            kw["creationflags"] = creationflags
        if preexec_fn:
            kw["preexec_fn"] = preexec_fn

        proc = subprocess.Popen(cmd, **kw)

        if pipe_stderr and proc.stderr:
            def _drain(pipe, t_name: str) -> None:
                try:
                    for line in iter(pipe.readline, b""):
                        text = line.decode("utf-8", "replace").rstrip()
                        if text:
                            LogManager.log_binary_stderr(t_name, text)
                except Exception:
                    pass
                finally:
                    try:
                        pipe.close()
                    except Exception:
                        pass

            drain_thread = threading.Thread(
                target=_drain,
                args=(proc.stderr, tool_name),
                daemon=True,
                name=f"slc-{self.name}-drain-{tool_name}-{proc.pid}",
            )
            drain_thread.start()
            with self._lock:
                self._drain_threads.append(drain_thread)

        with self._lock:
            self._processes.append(proc)

        return proc

    def wait_for_file(self, filepath: str, timeout: float = 6.0, interval: float = 0.1) -> bool:
        """Poll for file creation. Returns False immediately if any tracked process crashes."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if os.path.exists(filepath):
                return True
            with self._lock:
                for p in self._processes:
                    rc = p.poll()
                    if rc is not None and rc != 0:
                        self.logger.warning(
                            f"Tracked process (PID {p.pid}) failed with exit code {rc} while waiting for {filepath}"
                        )
                        return False
            time.sleep(interval)
        return os.path.exists(filepath)

    def is_alive(self) -> bool:
        """Check if any tracked process is still executing."""
        with self._lock:
            return any(p.poll() is None for p in self._processes)

    def terminate_all(self, timeout: float = 1.5) -> None:
        """Escalated teardown of all tracked processes via PLATFORM process tree killer."""
        with self._lock:
            procs = list(self._processes)

        for proc in procs:
            if proc.poll() is None:
                try:
                    PLATFORM.terminate_process_tree(proc)
                    try:
                        proc.wait(timeout=timeout)
                    except Exception:
                        try:
                            proc.kill()
                            proc.wait(timeout=0.5)
                        except Exception:
                            pass
                except Exception as e:
                    self.logger.debug(f"Process termination error: {e}")

    def add_cleanup(self, fn: Callable[[], Any]) -> None:
        """Register a cleanup function to execute on close."""
        with self._lock:
            self._cleanups.append(fn)

    def close(self) -> None:
        """Idempotent teardown: terminates all processes, runs cleanups, and purges temp dirs."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            cleanups = list(self._cleanups)
            temp_dirs = list(self._temp_dirs)

        self.terminate_all()

        for fn in reversed(cleanups):
            try:
                fn()
            except Exception as e:
                self.logger.warning(f"Error in pipeline cleanup callback: {e}")

        for d in temp_dirs:
            try:
                shutil.rmtree(d, ignore_errors=True)
            except Exception:
                pass

    def __enter__(self) -> "MediaPipeline":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
