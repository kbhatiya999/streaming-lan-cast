# Platform Abstraction Layer Architecture & Plan

## 1. Problem Statement

Cross-platform support (macOS, Linux, Windows) is currently implemented via scattered, inline `if IS_WIN:` and `if sys.platform == "darwin":` checks across 7 different files:
* `cli.py`: Inline `taskkill` vs `os.kill(SIGTERM)`.
* `control/launcher.py`: Inline Windows `0x08000008 | NO_WINDOW` flags vs POSIX `start_new_session=True`.
* `utils/process.py`: Inline `libc.so.6` Linux `PR_SET_PDEATHSIG` ctypes binding, `/proc/<pid>/cmdline` vs macOS `ps` vs Windows `tasklist`, and macOS `caffeinate` keep-awake.
* `utils/security.py`: Inline Windows `icacls` vs POSIX `chmod 600`.
* `core/logging.py`: Inline Windows vs POSIX `os.open(..., 0o600)` file creation flags.

This creates several maintenance and reliability problems:
1. **Scattered Responsibility**: Operating system quirks leak directly into high-level business logic, launcher routines, and security checks.
2. **Untestable OS Divergence**: Testing Windows or Linux logic on a macOS development machine requires monkey-patching multiple scattered modules.
3. **Inconsistent Resource Lifecycle**: Sleep prevention (`caffeinate`) is only handled on macOS; Linux (`systemd-inhibit`) and Windows (`SetThreadExecutionState`) are missing.

---

## 2. Architecture & Design

We introduce a dedicated platform abstraction layer in `helper/streaming_lan_cast/core/platform.py` using the **Strategy Pattern**:

```mermaid
classDiagram
    class BasePlatformHandler {
        <<abstract>>
        +name: str
        +get_detached_subprocess_kwargs() dict
        +terminate_process_tree(pid: int) bool
        +is_process_alive(pid: int) bool
        +get_process_cmdline(pid: int) str
        +secure_file_permissions(filepath: str) Tuple[bool, str]
        +prevent_system_sleep(reason: str) Any
        +release_system_sleep(handle: Any) None
        +get_python_gui_executable() str
        +get_pdeathsig_preexec_fn() Callable
    }

    class DarwinPlatformHandler {
        +prevent_system_sleep(reason: str)
        +get_process_cmdline(pid: int)
        +secure_file_permissions(filepath: str)
    }

    class LinuxPlatformHandler {
        +get_pdeathsig_preexec_fn()
        +get_process_cmdline(pid: int)
        +prevent_system_sleep(reason: str)
    }

    class WindowsPlatformHandler {
        +terminate_process_tree(pid: int)
        +is_process_alive(pid: int)
        +get_detached_subprocess_kwargs()
        +secure_file_permissions(filepath: str)
        +prevent_system_sleep(reason: str)
        +get_python_gui_executable()
    }

    BasePlatformHandler <|-- DarwinPlatformHandler
    BasePlatformHandler <|-- LinuxPlatformHandler
    BasePlatformHandler <|-- WindowsPlatformHandler
```

---

## 3. Platform Capabilities & Contracts

### 3.1 Subprocess Detachment & Window Suppression
* **Windows**: Must set `creationflags = 0x00000008 | 0x08000000` (`DETACHED_PROCESS | CREATE_NO_WINDOW`).
* **POSIX (macOS & Linux)**: Must set `start_new_session = True` so child workers run in their own session and do not receive parent signals.

### 3.2 Process Tree Escalated Termination
* **Windows**: Must use `taskkill /PID <pid> /T /F` to recursively kill child process trees (`ffmpeg`, `yt-dlp`, `streamlink`).
* **POSIX (macOS & Linux)**: Uses `os.kill(pid, signal.SIGTERM)`, with escalation fallback to `os.kill(pid, signal.SIGKILL)` if still running after timeout.

### 3.3 Child Process Inheritance & Orphan Guard
* **Linux**: Uses Linux-native kernel feature `prctl(PR_SET_PDEATHSIG, SIGKILL)` via `libc.so.6`. When the parent daemon crashes or terminates, the Linux kernel automatically delivers `SIGKILL` to all child workers, eliminating zombie processes with 100% reliability.
* **macOS / Windows**: Handled via process supervisors and explicit PIDfile cleanup.

### 3.4 Power Management (Keep-Awake Assertion)
* **macOS**: `caffeinate -d -u -w <pid>` subprocess keeping display and system awake during streaming sessions.
* **Windows**: `ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED)`.
* **Linux**: Best-effort `systemd-inhibit --what=idle:sleep` when available.

### 3.5 Token Security & Permissions
* **POSIX (macOS & Linux)**: Enforces `0o700` on `~/.streaming-lan-cast/` and `0o600` on `token`. Validates via `os.stat` that no group/other bits are set.
* **Windows**: Runs `icacls <token_file> /inheritance:r /grant:r <user>:(F)` restricting access solely to the active Windows user SID.

---

## 4. Implementation Steps

1. **Step 1: Create `helper/streaming_lan_cast/core/platform.py`**:
   - Implement `BasePlatformHandler`, `DarwinPlatformHandler`, `LinuxPlatformHandler`, `WindowsPlatformHandler`.
   - Export singleton `PLATFORM` instantiated via `get_platform_handler()`.
2. **Step 2: Refactor Callers**:
   - Update `utils/process.py`: Replace inline `_set_pdeathsig`, `kill_previous_proxy`, `_pid_cmdline`, `_keep_awake`, `_child_python` with `PLATFORM` methods.
   - Update `utils/security.py`: Delegate `secure_token_file` to `PLATFORM.secure_file_permissions()`.
   - Update `control/launcher.py`: Use `PLATFORM.get_detached_subprocess_kwargs()`.
   - Update `cli.py`: Use `PLATFORM.terminate_process_tree()` and `PLATFORM.prevent_system_sleep()`.
   - Update `core/logging.py`: Use `PLATFORM.create_secure_file()`.
3. **Step 3: Verification & Unit Tests**:
   - Write `tests/test_platform.py` testing handler resolution and platform-specific behaviors.
   - Run all existing test suites.
   - Deploy to launchd and verify live daemon.
