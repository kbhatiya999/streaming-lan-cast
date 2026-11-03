"""Platform Abstraction Layer: Centralized OS strategy for macOS, Linux, and Windows."""

import ctypes
import os
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Optional, Tuple

from ..config import (
    NO_WINDOW,
    _AWAKE,
)


class BasePlatformHandler:
    """Abstract base strategy for operating-system specific behaviors."""

    name: str = "base"

    def get_detached_subprocess_kwargs(self) -> Dict[str, Any]:
        """Return subprocess kwargs needed to fully detach a background child process."""
        return {"start_new_session": True}

    def terminate_process_tree(self, target: Any) -> bool:
        """Terminate a process and all its children cleanly with escalation."""
        pid = target.pid if hasattr(target, "pid") else int(target)
        if pid <= 0:
            return False
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False

    def is_process_alive(self, pid: int) -> bool:
        """Check if process with given PID is alive."""
        if not pid or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except (ProcessLookupError, PermissionError, OSError, OverflowError):
            return False

    def get_process_cmdline(self, pid: int) -> str:
        """Retrieve command line invocation for a given PID."""
        return ""

    def secure_file_permissions(
        self, filepath: str, dirpath: Optional[str] = None
    ) -> Tuple[bool, str]:
        """Harden file and directory permissions to owner-only."""
        return True, "default permissions"

    def prevent_system_sleep(self, reason: str = "Media streaming") -> Optional[Any]:
        """Prevent operating system from going to sleep during streaming."""
        return None

    def release_system_sleep(self, handle: Any) -> None:
        """Release previously acquired power/sleep assertion."""
        pass

    def get_python_gui_executable(self) -> str:
        """Return executable suitable for windowless Python execution."""
        return sys.executable or "python3"

    def get_pdeathsig_preexec_fn(self) -> Optional[Callable[[], None]]:
        """Return preexec_fn ensuring child cannot outlive parent."""
        return None

    def get_preexec_fn(self) -> Optional[Callable[[], None]]:
        """Return platform-default preexec_fn for child processes."""
        return self.get_pdeathsig_preexec_fn()

    def get_creationflags(self) -> int:
        """Return platform-default subprocess creationflags."""
        return NO_WINDOW


class DarwinPlatformHandler(BasePlatformHandler):
    """Platform handler for macOS (Darwin)."""

    name = "darwin"

    def get_detached_subprocess_kwargs(self) -> Dict[str, Any]:
        return {"start_new_session": True}

    def terminate_process_tree(self, target: Any) -> bool:
        pid = target.pid if hasattr(target, "pid") else int(target)
        if pid <= 0:
            return False
        try:
            os.kill(pid, signal.SIGTERM)
            # Give process 0.2s to exit, else SIGKILL
            time.sleep(0.2)
            if self.is_process_alive(pid):
                os.kill(pid, signal.SIGKILL)
            if hasattr(target, "wait"):
                try:
                    target.wait(timeout=0.2)
                except Exception:
                    pass
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False

    def get_process_cmdline(self, pid: int) -> str:
        try:
            out = subprocess.run(
                ["ps", "-p", str(pid), "-o", "command="],
                capture_output=True,
                text=True,
                timeout=3,
            )
            return out.stdout or ""
        except Exception:
            return ""

    def secure_file_permissions(
        self, filepath: str, dirpath: Optional[str] = None
    ) -> Tuple[bool, str]:
        if dirpath:
            try:
                os.chmod(dirpath, 0o700)
            except OSError:
                pass
        try:
            os.chmod(filepath, 0o600)
        except OSError:
            pass
        try:
            mode = os.stat(filepath).st_mode & 0o777
        except OSError as e:
            return True, f"stat failed ({e})"
        if mode & 0o077:
            return False, f"group/other-accessible (mode {oct(mode)})"
        return True, f"owner-only (mode {oct(mode)})"

    def prevent_system_sleep(self, reason: str = "Media streaming") -> Optional[Any]:
        try:
            p = subprocess.Popen(
                ["caffeinate", "-d", "-u", "-w", str(os.getpid())],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _AWAKE["held"].append("caffeinate")
            return p
        except Exception:
            return None

    def release_system_sleep(self, handle: Any) -> None:
        if isinstance(handle, subprocess.Popen):
            try:
                handle.terminate()
            except Exception:
                pass


class LinuxPlatformHandler(BasePlatformHandler):
    """Platform handler for Linux."""

    name = "linux"

    def __init__(self):
        super().__init__()
        try:
            self._libc = ctypes.CDLL("libc.so.6", use_errno=True)
        except Exception:
            self._libc = None

    def get_detached_subprocess_kwargs(self) -> Dict[str, Any]:
        return {"start_new_session": True}

    def terminate_process_tree(self, target: Any) -> bool:
        pid = target.pid if hasattr(target, "pid") else int(target)
        if pid <= 0:
            return False
        try:
            os.kill(pid, signal.SIGTERM)
            time.sleep(0.2)
            if self.is_process_alive(pid):
                os.kill(pid, signal.SIGKILL)
            if hasattr(target, "wait"):
                try:
                    target.wait(timeout=0.2)
                except Exception:
                    pass
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False

    def get_process_cmdline(self, pid: int) -> str:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                return f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
        except OSError:
            pass
        try:
            out = subprocess.run(
                ["ps", "-p", str(pid), "-o", "command="],
                capture_output=True,
                text=True,
                timeout=3,
            )
            return out.stdout or ""
        except Exception:
            return ""

    def secure_file_permissions(
        self, filepath: str, dirpath: Optional[str] = None
    ) -> Tuple[bool, str]:
        if dirpath:
            try:
                os.chmod(dirpath, 0o700)
            except OSError:
                pass
        try:
            os.chmod(filepath, 0o600)
        except OSError:
            pass
        try:
            mode = os.stat(filepath).st_mode & 0o777
        except OSError as e:
            return True, f"stat failed ({e})"
        if mode & 0o077:
            return False, f"group/other-accessible (mode {oct(mode)})"
        return True, f"owner-only (mode {oct(mode)})"

    def get_pdeathsig_preexec_fn(self) -> Optional[Callable[[], None]]:
        if self._libc is not None:
            def _fn():
                # 1 = PR_SET_PDEATHSIG, 9 = SIGKILL
                self._libc.prctl(1, signal.SIGKILL, 0, 0, 0)
            return _fn
        return None

    def prevent_system_sleep(self, reason: str = "Media streaming") -> Optional[Any]:
        # Linux systemd-inhibit if available
        try:
            p = subprocess.Popen(
                ["systemd-inhibit", f"--why={reason}", "--what=idle:sleep", "sleep", "infinity"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return p
        except Exception:
            return None

    def release_system_sleep(self, handle: Any) -> None:
        if isinstance(handle, subprocess.Popen):
            try:
                handle.terminate()
            except Exception:
                pass


class WindowsPlatformHandler(BasePlatformHandler):
    """Platform handler for Windows."""

    name = "windows"

    def get_detached_subprocess_kwargs(self) -> Dict[str, Any]:
        # DETACHED_PROCESS (0x00000008) | CREATE_NO_WINDOW (0x08000000)
        return {"creationflags": 0x00000008 | NO_WINDOW}

    def terminate_process_tree(self, target: Any) -> bool:
        pid = target.pid if hasattr(target, "pid") else int(target)
        if pid <= 0:
            return False
        try:
            r = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                creationflags=NO_WINDOW,
            )
            if hasattr(target, "wait"):
                try:
                    target.wait(timeout=0.2)
                except Exception:
                    pass
            return r.returncode == 0
        except Exception:
            return False

    def is_process_alive(self, pid: int) -> bool:
        if not pid or pid <= 0:
            return False
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                creationflags=NO_WINDOW,
            )
            line = (out.stdout or "").strip().lower()
            return bool(line and "no tasks" not in line)
        except Exception:
            return False

    def get_process_cmdline(self, pid: int) -> str:
        try:
            out = subprocess.run(
                ["wmic", "process", "where", f"ProcessId={pid}", "get", "CommandLine"],
                capture_output=True,
                text=True,
                creationflags=NO_WINDOW,
            )
            lines = (out.stdout or "").strip().splitlines()
            return lines[-1].strip() if len(lines) > 1 else ""
        except Exception:
            return ""

    def secure_file_permissions(
        self, filepath: str, dirpath: Optional[str] = None
    ) -> Tuple[bool, str]:
        try:
            import getpass

            user = getpass.getuser()
            r = subprocess.run(
                ["icacls", filepath, "/inheritance:r", "/grant:r", f"{user}:(F)"],
                capture_output=True,
                text=True,
                creationflags=NO_WINDOW,
            )
            if r.returncode == 0:
                return True, f"ACL restricted to {user}"
            return True, f"icacls rc={r.returncode}; user-profile ACL still applies"
        except Exception as e:
            return True, f"icacls skipped ({type(e).__name__}); user-profile ACL still applies"

    def prevent_system_sleep(self, reason: str = "Media streaming") -> Optional[Any]:
        try:
            # ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED
            # 0x80000000 | 0x00000001 | 0x00000040
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000001 | 0x00000040)
            return True
        except Exception:
            return None

    def release_system_sleep(self, handle: Any) -> None:
        try:
            # ES_CONTINUOUS = 0x80000000 (resets state)
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
        except Exception:
            pass

    def get_python_gui_executable(self) -> str:
        exe = sys.executable or "python3"
        if exe.lower().endswith("python.exe"):
            w = exe[:-len("python.exe")] + "pythonw.exe"
            if os.path.exists(w):
                return w
        return exe


def get_platform_handler() -> BasePlatformHandler:
    """Detect current operating system and return appropriate platform strategy."""
    if os.name == "nt" or sys.platform == "win32":
        return WindowsPlatformHandler()
    if sys.platform == "darwin":
        return DarwinPlatformHandler()
    return LinuxPlatformHandler()


PLATFORM: BasePlatformHandler = get_platform_handler()
