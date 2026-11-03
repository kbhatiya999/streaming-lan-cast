# Phase 3 Implementation Plan: MediaPipeline & Dynamic Ports

This document specifies the architecture, components, and integration for **Phase 3: `MediaPipeline` with Safe Subprocess Draining & Dynamic Ports** in `streaming-lan-cast`.

---

## 1. Problem Statement

### 1.1 The 64 KB Stderr Pipe Deadlock
When external CLI binaries (`ffmpeg`, `streamlink`, `yt-dlp`) are spawned with `stderr=subprocess.PIPE`:
* Operating systems allocate a fixed buffer for pipes (64 KB on Linux, 16–64 KB on macOS/Windows).
* High-verbosity tools (especially `ffmpeg` analyzing noisy streams or `yt-dlp` logging fragmented downloads) quickly emit tens of kilobytes of diagnostics.
* Once the pipe buffer fills, the child binary's write call blocks at the OS kernel level.
* If the parent process does not continuously read from `proc.stderr`, the child hangs forever, freezing media delivery and leaving the receiver screen black.

### 1.2 Orphan Subprocesses & Incomplete Teardown
* Transcoding and parallel downloading spawn child trees (e.g. `yt-dlp` invoking `ffmpeg`).
* Calling `proc.terminate()` without waiting or escalating to `SIGKILL` leaves child processes running as CPU/memory hogs.
* Calling `shutil.rmtree(tmpdir)` while child processes still have file descriptors open causes `PermissionError` on Windows and dangling temporary files across restarts.

### 1.3 Port `TIME_WAIT` and `EADDRINUSE` Collisions
* When a user stops a stream and starts another stream within seconds, TCP port `8088` remains in `TIME_WAIT` state in the OS network stack.
* In other scenarios, an orphan proxy or another local service may be holding port `8088`.
* Currently, `ThreadingHTTPServer((ip, 8088), handler)` raises `OSError: [Errno 48] Address already in use` and crashes the cast entirely.

---

## 2. Architecture & Design

```mermaid
flowchart TD
    subgraph MP["MediaPipeline (core/pipeline.py)"]
        Spawn["spawn(cmd, tool)"] --> Drain["Daemon Thread\nproc.stderr.readline()"]
        Drain --> Log["LogManager.log_binary_stderr(tool, line)"]
        Spawn --> Track["Track proc & tree (PLATFORM)"]
        Temp["create_temp_dir()"] --> TrackDir["Track temp directories"]
        Close["close() / __exit__"] --> Escalate["PLATFORM.terminate_process_tree()\n(SIGTERM -> 1.5s -> SIGKILL)"]
        Escalate --> Rmtree["shutil.rmtree() safe purge"]
        Escalate --> Cleanups["LIFO cleanup callbacks"]
    end

    subgraph Net["Port Fallback (utils/network.py & servers/base.py)"]
        Bind["bind_server_with_fallback(host, 8088)"]
        Bind --> Try8088{"Port 8088 free?"}
        Try8088 -->|Yes| Bound8088["Bind 8088"]
        Try8088 -->|No / TIME_WAIT| TryNext["Try 8089..8107"]
        TryNext --> BoundFallback["Bind fallback port\nUpdate args.port & local_url"]
    end
```

---

## 3. Concrete Module Specifications

### 3.1 `helper/streaming_lan_cast/core/pipeline.py`
* **`MediaPipeline` Class**:
  * `__init__(name: str = "media-pipeline")`:
    * Initializes thread locks, process tracking list, temp directory list, thread list, and cleanup callbacks.
  * `create_temp_dir(prefix: Optional[str] = None) -> str`:
    * Creates a temp directory with prefix `slc-<name>-` and registers it for deletion upon close.
  * `spawn(cmd: List[str], *, tool: Optional[str] = None, stdin=None, stdout=None, stderr=None, cwd=None, env=None) -> subprocess.Popen`:
    * Auto-detects `tool` name (`ffmpeg`, `yt-dlp`, `streamlink`) from `cmd[0]` if not explicitly provided.
    * Sets `creationflags` and `preexec_fn` via `PLATFORM`.
    * If `stderr is None` or `stderr == subprocess.PIPE`:
      * Spawns with `stderr=subprocess.PIPE`.
      * Launches a dedicated background daemon thread `_drain_stderr(pipe, tool)`.
      * Reads lines in a loop and calls `LogManager.log_binary_stderr(tool, line)`.
      * Guaranteed no pipe buffer deadlocks.
    * Tracks the process for lifecycle management.
  * `terminate_all(timeout: float = 1.5) -> None`:
    * Iterates through tracked processes.
    * For each running process, delegates termination to `PLATFORM.terminate_process_tree(proc, timeout=timeout)`.
    * Ensures child process trees (e.g. yt-dlp child ffmpeg) are wiped cleanly.
  * `wait_for_file(filepath: str, timeout: float = 6.0, interval: float = 0.1) -> bool`:
    * Polls for the existence of `filepath` (e.g. `index.m3u8`).
    * If any tracked process crashes or exits with non-zero exit code, aborts immediately and returns `False`.
  * `close() -> None`:
    * Idempotent context exit and destructor helper:
      1. Terminates all processes (`terminate_all`).
      2. Executes custom cleanup callbacks.
      3. Safely removes all tracked temp directories.
  * Context Manager:
    * `__enter__() -> MediaPipeline`: returns `self`.
    * `__exit__(*args) -> None`: calls `self.close()`.

### 3.2 Dynamic Port Allocation (`utils/network.py` & `servers/base.py`)
* **`utils/network.py:find_available_port(host: str = "0.0.0.0", start_port: int = 8088, max_attempts: int = 20) -> int`**:
  * Probes sequential ports by attempting to bind a temporary socket with `SO_REUSEADDR`.
  * Returns the first available port.
* **`servers/base.py:bind_server_with_fallback(host: str, preferred_port: int, handler_cls, max_attempts: int = 20) -> Tuple[ThreadingHTTPServer, int]`**:
  * Direct atomic bind loop: attempts to instantiate `ThreadingHTTPServer((host, port), handler_cls)`.
  * On `OSError` (`EADDRINUSE`), increments port and retries up to `max_attempts`.
  * Avoids TOCTOU race conditions between probing and binding.
  * Logs an informational message when falling back from a busy port:
    `"Port 8088 busy (in TIME_WAIT or occupied); dynamic fallback bound to port 8089"`.

### 3.3 Integration with `core/session.py:MediaSession`
* Add `pipeline: Optional[MediaPipeline] = None` to `MediaSession.__init__`.
* In `MediaSession.cleanup()`, invoke `self.pipeline.close()` if present.
* Retain full backward compatibility with any callbacks in `self.cleanups`.

### 3.4 Integration with Adapters
* **`adapters/generic_file.py`**:
  * Replace manual `tempfile.mkdtemp` and `subprocess.Popen` in `_start_file_remux` with `pipeline.create_temp_dir()` and `pipeline.spawn(cmd, tool="ffmpeg")`.
  * Use `pipeline.wait_for_file(index_path, timeout=10.0)`.
  * Bind HTTP server via `bind_server_with_fallback(ip, args.port, handler)` and update `args.port`.
  * Pass `pipeline=pipeline` to `MediaSession`.
* **`adapters/youtube.py`**:
  * Replace `_start_youtube_remux` and `yt_dl` parallel download with `MediaPipeline`.
  * Use `pipeline.spawn(dlcmd + ["--", page_url], tool="yt-dlp")`.
  * Bind HTTP server via `bind_server_with_fallback(ip, args.port, handler)` and update `args.port`.
  * Pass `pipeline=pipeline` to `MediaSession`.
* **All other adapters (`generic_hls.py`, `kick.py`, `twitch.py`, `streamlink_pipe.py`)**:
  * Use `bind_server_with_fallback(ip, args.port, handler)` to guard against `TIME_WAIT` crashes on re-cast.

---

## 4. Verification & Testing

1. **`tests/test_pipeline.py`**:
   * Test `MediaPipeline` context manager lifecycle (normal exit and exception exit).
   * Test safe stderr drain: spawn a command outputting >128 KB to stderr, ensure no hang and lines delivered to `LogManager`.
   * Test escalated termination: mock/spawn a lingering process, ensure SIGTERM followed by SIGKILL.
   * Test temp directory creation and cleanup.
   * Test `wait_for_file` success and early exit on process crash.
2. **`tests/test_network_ports.py`**:
   * Test `find_available_port` when preferred port is occupied.
   * Test `bind_server_with_fallback` automatically binds to `preferred_port + 1` when `preferred_port` is held by a mock socket.
3. **Full Suite Regression**:
   * Run existing test suites (`test_platform.py`, `test_foundations.py`, `test_control_modules.py`, `test_smart_logging.py`).
4. **Live Runtime Sync**:
   * Sync changes to `~/.local/share/streaming-lan-cast/streaming_lan_cast/`.
