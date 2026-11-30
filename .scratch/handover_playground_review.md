# Playground: gate reviews

## Gate 1 review, round 1 (2026-11-05): corrections needed

Checked:
- `git diff --cached` is unchanged.
- The helper diff is only the `slc_home()` routing (paths.py plus the 4 files): accepted.
- 235 tests pass under both Pythons (3.15: 10 skipped without fastapi; 3.13: 1 skipped).
- pyflakes is clean on our code.
- `start_new_session` plus `killpg` on stop; the app is bound to 127.0.0.1.
- The worker imports `cast_session` / `run_player_session`.

Accepted: C-a, the core/worker/REST structure, busy-device refusal, redaction, headless mode.

### G1-1. The test suite still writes the daemon's real temp files
The summary says real state stayed "100% identical". The reviewer's own run shows otherwise:
`$TMPDIR/streaming-lan-cast-state.json` and `streaming-lan-cast-source.json` (the real system temp)
were rewritten during `python3 -m unittest discover -s tests`. Proof:

```
import tests.test_00_isolation; tempfile.gettempdir()  -> /var/folders/.../T          (the real one)
config.STATEFILE -> /var/folders/.../T/streaming-lan-cast-state.json                  (the real one)
config.TOKEN_DIR -> .../slc-test-suite-xxxx/home                                      (redirected: fine)
```

- **Cause:** `tempfile.mkdtemp()` runs **before** `TMPDIR` is set, so `tempfile` caches the real temp
  dir. Setting the env var afterwards has no effect. `tests/__init__.py` has the same bug, and isn't
  even loaded by `discover -s tests`.
- **Fix:**
  - Set the env, then also assign `tempfile.tempdir = os.environ["TMPDIR"]`. Do it in one bootstrap
    module only; delete the duplicate.
  - The bootstrap test must assert that `tempfile.gettempdir()`, `config.STATEFILE`,
    `config.SESSION_FILE` and `config.SOURCE_FILE` are all inside the sandbox.
  - Turn the leak check into a real test that fails, e.g. a last-sorted `test_zz_isolation_check.py`
    that compares the real home and the real `streaming-lan-cast-*` temp files against the snapshot.
- Check the worker too: it must not call anything that caches `tempfile` before setting `TMPDIR`. Add
  the same `tempfile.tempdir` assignment as a belt-and-braces measure.
- Redo the isolation proof, with the before/after lists covering the real temp files as well as
  `~/.streaming-lan-cast`.

### G1-2. The Pixel evidence carries over from a previous run
In `pg_g1_bbb_pixel.log`:
- the receiver fetched the sub-playlist from `:18100` at 13:12:53–54, **before** this run's LOAD at
  13:13:06;
- the first telemetry after the LOAD reads `t=63.6 stalls=10`;
- a fresh BBB cast starts near t=0.

A previous run's receiver was evidently still playing from port 18100. Its stop didn't stop the
receiver, and this run's worker reused the same port and served it. So the "57.6 → 113.6 s" playback
can't be attributed to this run.

**Fix:**
- `stop(run)` must stop the receiver: the worker's SIGTERM handler runs the driver stop (the same
  `_safe_driver_stop` path as cli) before exiting, and `stop` waits for the worker to exit.
- After stop, show the device is idle. A pychromecast status or a daemon `/status` check is enough;
  log it in events.
- Don't let a new run serve a port a previous run's receiver may still be fetching: rotate the port,
  or refuse while the last run on that device hasn't confirmed idle.

**Re-run from an idle device.** The log must show:
1. LOAD;
2. `playing (receiver`, with the first telemetry `t` near 0 (or near `start_at`);
3. ≥10 s of advance;
4. stop, then the device idle.

Copy the **whole** run log.

### G1-3. Explain `shaka/310 … 1002` and `stalls=10`
Every telemetry line in the cited log has `err=shaka/310 err={shakaErrorCode=1002 …}`, an HTTP failure
fetching from our server. After G1-2's clean re-run:
- if those errors are gone, they were the stale session;
- if they remain, report them as a finding, with the failing URLs from the proxy log.

Hiding severity-1 errors in `wait()` is fine for the outcome, but the run's events must still record
them.

### Minor
- pyflakes: pass `playground/*.py playground/tests` (or `--exclude .venv`); the current command also
  scans `playground/.venv`.

Acceptance:
- G1-1 to G1-3 done; tests pass (record the count).
- Clean isolation proof that includes the real temp files.
- Re-run log as described.
- Then Gate 1 is approved, and you continue to Gate 2.

---

# Gate 1, round 2 review (2026-11-06): the code is mostly there; the device re-run is still owed

Checked:
- `git diff`, plus `tests/test_00_isolation.py`, `tests/test_zz_isolation_check.py`, `worker.py` and
  `core.py` (`stop`, `check_device_idle`, `_find_free_port`).
- A full suite run on system python3: 236 tests.
- pyflakes.
- My own before/after mtimes of the real state files.
- `docs/receiver/index.html` against the G1-3 explanation.

## Device change (owner's decision): TestDevice replaces the Pixel
From now on, use **`TestDevice[Cast]`, 192.168.50.52** (AirScreen, uuid `af1732f44e124f4f9eec3ee0875b476b`),
not the Pixel.
- It reports model `AirScreen`, so `DeviceProfileRegistry.resolve` picks the same "AirScreen Receiver"
  profile by model.
- Discovery saw it on 2026-11-06.
- Every evidence log from now on is named `pg_*_testdevice.log`.
- The Pixel's `pg_g1_bbb_pixel.log` is superseded. Delete it once the TestDevice log is in.

## Accepted
- **G1-1 isolation.**
  - The sandbox is built without `mkdtemp`, and `tempfile.tempdir` is set.
  - `tests/__init__.py` is gone.
  - I confirmed in-process that after the bootstrap, `gettempdir()`, `STATEFILE`, `SOURCE_FILE` and
    `TOKEN_DIR` are all in the sandbox.
  - The worker sets `tempfile.tempdir` too.
- **G1-2 code.** These are the right shape:
  - the worker's `SIGTERM`/`atexit` handlers call `driver.stop()` and `session.cleanup()`;
  - the rotating port;
  - a `device_idle` event on stop.
- **G1-3, half of it.**
  - The 32-character truncation in `describe()` (`index.html:336`) is right: the prefix is exactly 32
    characters.
  - `stalls` only ever increments (`:353`), so the count carries across LOADs on the same receiver
    page. That explains `stalls=10`.

## R2-1. The leak test fails whenever the daemon is in use
My run: 236 tests, **FAILED (failures=1)**, from `test_zz_isolation_check`:
- `daemon.log`, `cast.log`, `streaming-lan-cast-proxy.pid` and `streaming-lan-cast-state.json` were
  modified.
- All four changed at 19:24:34. The daemon log at that second reads
  `saved combo pinned … cast … -> Oculus Quest2_4XVR`: the owner started a Quest cast during the run.
- So this wasn't a leak. But a test that fails whenever the owner casts will soon be ignored.

**Fix:**
- At the end of the suite, `test_zz` re-asserts the path checks:
  - `tempfile.gettempdir()` and `config.STATEFILE`, `SESSION_FILE`, `SOURCE_FILE` and `TOKEN_DIR` are
    still in the sandbox;
  - this catches any test that resets them mid-run.
- For the mtime diff:
  - if the real daemon is alive (read the real PIDFILE captured before the sandbox, then `os.kill(pid, 0)`;
    no network), call `skipTest` and list the changed files;
  - only fail when the daemon isn't running.
- Say which one happened in the summary.

## R2-2. `check_device_idle` reports idle when it can't reach the device, and quits other people's apps
`core.py:585`:
- **It reports idle on failure.** Any exception (connection refused, which is exactly what you hit
  with AirScreen closed) leaves `idle: True`.
  - Fix: return `idle: null` with `error: "<reason>"`.
  - The `device_idle` event must not say idle unless a connection confirmed it.
- **It quits other people's apps.** It calls `quit_app()` on **any** app that isn't the Backdrop. If
  the owner (or the daemon) is casting something else to that device, the playground kills it, which
  breaks rule 4.
  - Fix: reuse the helper's `cast_quit` (`drivers/cast.py:48`). It only quits our receiver
    (`_CAST_RECEIVER_APP`) and avoids the spurious relaunch on an idle device.
  - Any other app means `idle: false, app_id: …`. Leave it running and report it.
- **Test:** mocked cc with app `C4B6F8FF` → quit and idle; another app → not quit, `idle: false`;
  connect raises → `idle: null`.

## R2-3. G1-3: the 1002 happened after this run's LOAD, not before it
The LOAD interceptor sets `stats.lastError = 'loading:' + …` on every LOAD (`index.html:258`). In the
old log:
- LOAD was at 13:13:06 (line 12);
- the 1002 arrived at 13:13:08 (line 14);
- the first stall report showed `t: 57.2, want: 0`.

So the error was raised after the new LOAD, most likely by the old player's in-flight `/p?u=` segment
request being answered with an error by the **new** run's server on the reused port. It wasn't left
over from the severed port. The part about it then sticking is right, because `PLAYING` doesn't clear
`lastError`.

Correct the explanation in the summary. On the TestDevice re-run:
- If a 1002 appears, capture the worker's proxy log line for that `/p?u=` request: the status, and why.
- Record it in events, as a finding.

## R2-4. The device re-run is still owed (now on TestDevice)
Same requirements as before:
1. Check `/status`. If the daemon is casting to **192.168.50.52**, don't cast; casting to the Quest
   doesn't block you.
2. TestDevice idle (confirm with the fixed `check_device_idle`).
3. LOAD, then `playing (receiver`, with the first telemetry `t` near 0.
4. ≥10 s advance.
5. Stop, then a `device_idle` event with `idle: true` from a real connection.

Copy the whole run log to `.scratch/castlogs/pg_g1_bbb_testdevice.log`, and paste the events.jsonl
`device_idle` line.

Run two back-to-back runs on TestDevice, to prove the port rotation and the teardown:
- run A, stop, run B;
- run B's log has no fetches before its own LOAD, and its first telemetry has `stalls=0`.

## Minor
pyflakes, non-fatal but clean them up:
- `worker.py:99`: an unused `global _SESSION`.
- `worker.py:232`: an unused `classifier`.
- `test_zz_isolation_check.py:15`: an unused import.
- `test_playground_gate1.py:22,27`: `time` and `fastapi` imported but unused (use
  `importlib.util.find_spec` for the skip check).

Also:
- `_NEXT_WORKER_PORT` lives in memory, so after an app restart it starts at 18100 again. That's fine
  now that stop quits the receiver. Just note it.
- Update `handover_playground.md` §1 yourself only if you want; the reviewer has already updated the
  device facts there.

Acceptance:
- R2-1 to R2-4 done.
- Both suites pass, with `test_zz` passing, or skipped with a stated reason while the daemon is active.
- `pg_g1_bbb_testdevice.log` plus the A/B proof.
- Then Gate 1 is approved.

---

# Gate 1, round 3 (2026-11-07): APPROVED

- **R2-1:** `test_zz` re-asserts the paths, and skips the mtime diff while the daemon is alive.
- **R2-2:** `check_device_idle` returns `idle: null` on error and only quits our receiver, with tests.
- **R2-3:** the timing has been corrected.
- **R2-4, TestDevice:**
  - Run A, port 18100: LOAD at 20:56:26, first telemetry t=0 stalls=0, playing, t 2.4 → 12.4, then
    stop and `device_idle: true`.
  - Run B, port 18101: no fetch before LOAD, t=0 stalls=0, t 0.8 → 22.8, then stop.
- pyflakes is clean.

Non-blocking items have moved to `.scratch/deferred_testing_issues.md`. From now on, reviews block only
on correctness, the safety of the owner's devices and state, and fake or missing evidence.

Continue to Gate 2.

---

## Gate 1.5, round 1 (2026-11-08): CHANGES REQUESTED (1 blocking)

**G15-1 (blocking, correctness): `MediaSession(url=...)` crashes.** `MediaSession.__init__` has no `url`
parameter (`core/session.py:40`), so both new call sites raise
`TypeError: unexpected keyword argument 'url'` before anything reaches the renderer:
- `playground/worker.py`, the `raw_dlna` branch;
- `playground/experiments/x_hls_to_ts.py`, `XHlsToTs.start`.
Fix: drop `url=`. The tests only cover `accepts` and `ffmpeg_cmd`, so add one hermetic test that calls
`start()` and one that builds the raw-DLNA session (tv="" and loopback are fine).

**G15-2 (blocking for 2b, scope): R3 is `hls-ts`, not `x-hls-to-ts`.** The note at the top of
`handover_playground_gate15.md` said to skip 1c, because the helper already ships this route as
`strategies/hls_ts.py`, plus `hls-file` (`strategies/hls_file.py`, the seekable version, which the Quest
now picks first). Keep `x_hls_to_ts.py` if you like, but the live matrix is:
- R1 `proxied-hls`;
- R2 live-pipe;
- R3 `hls-ts`;
- R4 `hls-file`;
- H1 headless `hls-file` (`HEAD` length plus `ffprobe`).
Review `hls_ts.py`/`hls_file.py` and report any findings, as the note asked.

Deferred (not blocking; see `deferred_testing_issues.md`): T10 the duplicated assignments in
`core.wait()` (outcome_result/evidence set twice); T11 the DLNA `playing` rule exists in both
`worker._dlna_telemetry_loop` and `core.wait()`, so pick one owner later.

**For 2b:** the Quest's 4XVR was wedged on 2026-11-08 (its desc and SOAP both timed out). The owner must
restart 4XVR first. The helper now relocates 4XVR's new port on its own (`_relocated_control_url`).

## Gate 1.5, round 2 (2026-11-08): APPROVED (code); 2b live evidence still pending

- G15-1 fixed: `url=` removed in both places. `test_x_hls_to_ts_start_creates_valid_session` really calls
  `start()`. 14/14 pass; reviewer re-ran them.
- G15-2 accepted: the live matrix uses the helper strategies (R1 `proxied-hls`, R2 live-pipe, R3 `hls-ts`,
  R4 `hls-file`, H1 headless `hls-file`).
- Deferred T12: `test_raw_dlna_session_creation` rebuilds the MediaSession itself instead of exercising the
  worker's `raw_dlna` branch.
- Next: once the owner restarts 4XVR and gives a fresh cURL and the go-ahead, run 2b and write the Phase 7
  section.
