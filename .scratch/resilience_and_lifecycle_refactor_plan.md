# Resilience, Clean Abstractions, and Lifecycle Architecture Plan

## 1. Executive Summary & Design Evaluation

This plan evaluates and specifies the architectural hardening of `streaming-lan-cast` across three core engineering dimensions:
1. **Resilience**: Eliminating resource leaks (sleep assertions, PID files, temporary cookie files, unclosed server sockets) and enabling graceful, instantaneous teardown.
2. **Easy-to-Understand Abstraction**: Eliminating confusing process-spawning indirections (`launch_stop`) in favor of direct, observable, single-responsibility components.
3. **Maintenance Overhead**: Leveraging Python's Standard Library primitives (`threading.Event`, `signal`, and `contextlib.ExitStack`) with **zero third-party dependencies**, **zero PyInstaller packaging risk**, and **zero cold-start latency overhead**.

---

## 2. Evaluation Across the Three Perspectives

| Criterion | Current Implementation | Proposed Architecture (`ExitStack` + `threading.Event` + `signal`) |
| :--- | :--- | :--- |
| **Resilience** | • `_keep_awake` power assertions are never explicitly released (leaked until process dies).<br>• If `driver.connect()` times out, `session.cleanup()` is skipped.<br>• Daemon threads sleep in un-interruptible `time.sleep(25)` / `time.sleep(21600)`.<br>• `SIGTERM` kills the daemon abruptly without closing server socket (`TIME_WAIT` port conflicts). | • **Guaranteed LIFO Teardown**: `ExitStack` ensures that even if connection fails midway, all files, sleep locks, and sockets are unwound in reverse order.<br>• **Instantaneous Wakeup**: `shutdown_event.wait(timeout)` wakes up background threads in $< 1\text{ms}$.<br>• **Clean Socket Release**: `SIGTERM` handler calls `server.shutdown()` and `server.server_close()`. |
| **Easy-to-Understand Abstraction** | • `/stop` spawns a *third* Python process (`python helper.py --stop`) just to kill a PID.<br>• `player.stop()` is executed twice (once in daemon, once in spawned subprocess).<br>• Cleanup callbacks are passed as raw lambda lists across 3 modules. | • **Direct Process Termination**: Resident daemon terminates worker process tree in a background thread without launching another interpreter.<br>• **Standard Library Idioms**: Any Python developer immediately understands `with ExitStack() as stack:` and `shutdown_event.wait()`. |
| **Maintenance Overhead** | • Spawning subprocesses requires resolving Python executables across macOS virtualenvs, Linux paths, and frozen Windows `.exe` wrappers. | • **Zero Dependencies**: 100% built into Python standard library (`contextlib`, `threading`, `signal`).<br>• **0 KB Added to PyInstaller standalone bundle**.<br>• **0.0 ms Added to startup latency**. |

---

## 3. Detailed Component Plan

### A. Remove Subprocess Indirection on Stop (`launch_stop` Refactoring)
* **Problem**: In [`control/server.py:512`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/control/server.py#L512), calling `/stop` invokes `launch_stop()`, which spawns a new Python subprocess (`python helper.py --stop --kill-pid <pid>`). Spawning a new Python interpreter consumes $30\text{--}50\text{ms}$ and $15\text{--}20\text{ MB}$ of memory just to terminate a process.
* **Solution**:
  1. The control daemon already calls `player.stop()`.
  2. Implement `async_terminate_worker(pid: int)` in a daemon thread:
     ```python
     def _async_terminate(target_pid: int):
         if target_pid and _pid_is_proxy(target_pid):
             PLATFORM.terminate_process_tree(target_pid)
         if _read_pidfile() == target_pid:
             _safe_unlink(PIDFILE)

     threading.Thread(target=_async_terminate, args=(pid,), daemon=True, name="slc-stop-worker").start()
     ```
  3. Keep `launch_stop` in `launcher.py` strictly for external CLI usage (`streaming-lan-cast --stop`).

### B. Cooperative Thread Wakeup with `threading.Event`
* **Problem**: In [`control/server.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/control/server.py#L670-L685), background threads run loops with:
  - `_dev_loop`: `time.sleep(25)`
  - `_update_check_loop`: `time.sleep(6 * 3600)`
  - `_refresh_ytdlp_loop`: `time.sleep(24 * 3600)`
  - `wait_for_alive` in `/cast`: `time.sleep(0.3)`
  When the daemon is stopped, these threads are stuck inside `time.sleep()` until forcefully killed by the OS.
* **Solution**:
  1. Create a `shutdown_event = threading.Event()` in `AppLifecycle` or `serve_control()`.
  2. Replace `time.sleep(interval)` with `shutdown_event.wait(timeout=interval)`:
     ```python
     def _dev_loop(shutdown: threading.Event):
         while not shutdown.wait(timeout=25):
             try:
                 _refresh_devices()
             except Exception:
                 pass
     ```
  3. When `shutdown_event.set()` is called on daemon exit, every background thread wakes up immediately in $< 1\text{ms}$ and exits cleanly.

### C. Graceful Signal Termination with `signal`
* **Problem**: The control daemon runs `server.serve_forever()` without a `SIGTERM` or `SIGINT` signal handler. Stopping the daemon via `launchctl kickstart -k` or `systemctl stop` terminates Python abruptly, leaving socket port 9988 in `TIME_WAIT`.
* **Solution**:
  Attach signal handlers in `serve_control()`:
  ```python
  def _handle_shutdown_signal(_sig, _frame):
      log("control: received termination signal; shutting down gracefully")
      shutdown_event.set()
      threading.Thread(target=server.shutdown, daemon=True).start()

  signal.signal(signal.SIGTERM, _handle_shutdown_signal)
  signal.signal(signal.SIGINT, _handle_shutdown_signal)
  ```
  Once `server.shutdown()` unblocks `server.serve_forever()`, the server socket is explicitly closed:
  ```python
  server.server_close()
  log("control: server stopped cleanly")
  ```

### D. Transactional LIFO Resource Management with `contextlib.ExitStack`
* **Problem 1 (Header Config Leak)**: In [`core/engine.py:324`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/engine.py#L324), `_write_header_config(hdrs)` writes private headers/cookies to a `/tmp` file. If adapter preparation fails before returning a session, this file is leaked.
* **Problem 2 (Sleep Assertion & Socket Leak)**: In [`cli.py:87-118`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/cli.py#L87-L118), if `driver.connect()` times out, `_keep_awake` is never released and `session.cleanup()` is never called because the exception occurs before entering the `try` block.
* **Solution**:
  Wrap session lifecycle in `ExitStack`:
  ```python
  def run_player_session(args, driver, session, is_cast=False):
      target_name = (getattr(args, "cast_name", "") or args.tv) if is_cast else args.tv
      proto_name = "cast" if is_cast else "dlna"

      with ExitStack() as stack:
          # 1. Guaranteed session cleanup (subprocesses, sockets, temp dirs)
          stack.callback(session.cleanup)

          # 2. State & PID cleanup
          stack.callback(clear_cast_state)
          stack.callback(_safe_unlink, PIDFILE)

          # 3. Prevent sleep & guarantee release
          if not getattr(args, "no_awake", False):
              held = _keep_awake(f"Casting to {target_name}")
              if held:
                  stack.callback(PLATFORM.release_system_sleep, held)

          # 4. Stop remote player on exit
          if hasattr(driver, "stop"):
              stack.callback(lambda: _safe_call(driver.stop))

          # 5. Execute player session
          if is_cast:
              driver.connect()
              driver.play(session, args)
              driver.monitor(session, args)
          else:
              driver.play(session)
              driver.monitor(session)
  ```
  In `core/engine.py`:
  ```python
  with ExitStack() as stack:
      cfg = _write_header_config(hdrs)
      if cfg:
          stack.callback(_safe_unlink, cfg)
      ...
      session = adapter.prepare(...)
      if session:
          # Transfer cleanup ownership to the session
          session.add_cleanup(stack.pop_all().close)
          return session
  ```

---

## 4. Implementation Steps

1. **Step 1: Refactor `launch_stop` in `control/server.py`**:
   Replace the subprocess launch with direct background thread process tree termination via `PLATFORM.terminate_process_tree`.
2. **Step 2: Add `threading.Event` & `signal` handling to `control/server.py`**:
   Pass `shutdown_event` to `_dev_loop`, `_update_check_loop`, and `_refresh_ytdlp_loop`. Register `SIGTERM`/`SIGINT` handlers to trigger `server.shutdown()`.
3. **Step 3: Wire `contextlib.ExitStack` into `cli.py` & `core/engine.py`**:
   Safeguard `_write_header_config` in `core/engine.py` and `run_player_session` in `cli.py`.
4. **Step 4: Create unit tests in `tests/test_shutdown_and_cleanup.py`**:
   - Test instantaneous thread wakeup on `shutdown_event.set()`.
   - Test `ExitStack` LIFO unwinding when `driver.connect()` fails.
   - Test that `PLATFORM.release_system_sleep` is invoked on exit.
5. **Step 5: Run full test suite (93+ tests)**, sync runtime, restart daemon, and verify `/ping`.
