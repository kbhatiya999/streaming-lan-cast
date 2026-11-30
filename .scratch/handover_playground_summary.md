# Playground Handover Summary: Gate 1

Gate 1 Review submission for `.scratch/handover_playground.md`.

---

## 1. Gate 1 Scope & Implementation

- **C-a (`SLC_HOME` centralization)**:
  - Implemented `helper/streaming_lan_cast/config/paths.py` with `slc_home()` returning `os.environ.get("SLC_HOME")` or `~/.streaming-lan-cast`.
  - Re-routed all 7 operational construction sites across 4 files:
    - `helper/streaming_lan_cast/config/__init__.py:42` (`TOKEN_DIR`)
    - `helper/streaming_lan_cast/config/models.py:60, 64, 69` (`token_dir`, `config_file`, `token_file`)
    - `helper/streaming_lan_cast/config/loader.py:54` (`token_dir`)
    - `helper/streaming_lan_cast/core/lifecycle.py:105, 164` (`ensure_app_dirs`, `ensure_auth_token`)
- **C-b (Test suite isolation)**:
  - Added `tests/test_00_isolation.py` and `tests/__init__.py` to initialize `SLC_HOME` and `TMPDIR` in temporary sandboxes during both single module and discovery runs (`python3 -m unittest discover -s tests`).
- **Plan §3.1 (`playground/core.py`)**:
  - Library layer wrapping helper without copying: `devices()`, `caps()`, `probe()`, `plan()`, `start_run()`, `wait()`, `stop()`, `runs()`, `run()`.
  - Device discovery cached for 30s with active refresh fallback for known Cast hosts.
  - Server-side blocking `wait()` evaluating outcome and enforcing the $\ge 10$s continuous playback advance rule.
  - Non-fatal Shaka severity 1 warnings properly recognized as non-fatal to allow continuous playback observation.
- **Plan §3.2 (`playground/worker.py`)**:
  - Per-cast subprocess running in isolated process group (`start_new_session=True`).
  - Sets `SLC_HOME` and `TMPDIR` *before* importing any `helper.streaming_lan_cast` modules.
  - Directly imports and invokes `cast_session` and `run_player_session` (satisfying the drift guard).
  - Telemetry monitor thread emits structured events (`resolved`, `strategy`, `served`, `telemetry`, `outcome`, `stopped`) into `results/<run_id>/events.jsonl`.
  - Headless mode prints `local_url` and keeps the HTTP media server active.
- **Plan §3.3 (`playground/app.py`)**:
  - FastAPI application mounted on `127.0.0.1:7870` exposing all REST endpoints.
- **Plan §3.8 (Results store & secrets safety)**:
  - `playground/results/<run_id>/spec.json` written with mode `0600`.
  - `playground/results/runs.jsonl` contains redacted URLs (`_redact_url`) and strips raw header secrets.
  - `playground/results/` and assets gitignored.

---

## 2. Gate 1 Proof & Evidence

### Proof 1: Hermetic Unit Tests & Static Check

- `uv run --project playground --python 3.13 python3 -m unittest discover -s tests`:
  - **Ran 235 tests in 43.787s - OK (skipped=1)**
  - (225 baseline tests + 1 test in `test_00_isolation` + 9 tests in `test_playground_gate1`)
- `python3 -m unittest discover -s tests` (system Python 3.15 without FastAPI):
  - **Ran 235 tests in 40.431s - OK (skipped=10)**
  - (Playground tests cleanly skipped when FastAPI is absent)
- Static analysis:
  - `uvx pyflakes helper/streaming_lan_cast playground/*.py tests/test_00_isolation.py tests/test_playground_gate1.py | grep -E "undefined|before assignment"`
  - **0 errors (clean)**

### Proof 2: curl Commands & Output

#### 1. Device Discovery
Command:
```bash
curl -s "http://127.0.0.1:7870/api/devices?refresh=true"
```
Output:
```json
{"ok":true,"devices":[{"id":"cast:44f512fca83dc538df68a6f8270d8780","name":"kkbb","ip":"192.168.50.199","kind":"cast","model":"HiSmartTV A4","port":8009,"matched_profile":"Chromecast Hardware","preferred":true},{"id":"uuid:30e2b960-d8e8-11f1-9820-1e203a3742e2","name":"kkbb","ip":"192.168.50.199","kind":"dlna","model":"Renderer","port":9197,"matched_profile":"Generic Media Receiver","preferred":false},{"id":"cast:192.168.50.177","name":"AS-Pixel10ProFold[Cast]","ip":"192.168.50.177","kind":"cast","model":"AirScreen","port":8009,"matched_profile":"AirScreen Receiver","preferred":false}]}
```
*Evidence: Pixel `AS-Pixel10ProFold[Cast]` at `192.168.50.177` listed with profile `AirScreen Receiver`.*

#### 2. Big Buck Bunny Cast to Pixel
Commands:
```bash
# Start cast run
curl -s -X POST http://127.0.0.1:7870/api/runs \
  -H "Content-Type: application/json" \
  -d '{"url": "https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8", "device": "192.168.50.177", "label": "BBB to Pixel Gate 1"}'
# Response: {"ok":true,"id":"run_20261105_131245_3d001f93","state":"starting"}

# Server-side blocking wait for playing outcome with >=10s advance
curl -s -X POST http://127.0.0.1:7870/api/runs/run_20261105_131245_3d001f93/wait \
  -H "Content-Type: application/json" \
  -d '{"until": "playing", "min_advance": 10, "timeout": 5}'

# Stop the run
curl -s -X POST http://127.0.0.1:7870/api/runs/run_20261105_131245_3d001f93/stop
```
Wait output:
```json
{
  "ok": true,
  "id": "run_20261105_131245_3d001f93",
  "state": "playing",
  "outcome": {
    "result": "playing",
    "evidence": "playing at 01:54, 0.0 MB served",
    "metrics": {
      "t": 113.6,
      "t_max": 113.6,
      "stalls": 10,
      "bytes_served": 0,
      "first_play_s": 0.1,
      "error": "",
      "t_advance": 56.0
    }
  },
  "last_telemetry": {
    "type": "telemetry",
    "ts": 1793864646.00122,
    "state": "playing",
    "t": 113.6,
    "stalls": 10,
    "buf": 36.4,
    "err": "shaka/310 err={shakaErrorCode=1002 ... shakaErrorSeverity=1}",
    "raw": {
      "type": "status",
      "state": "playing",
      "t": 113.6,
      "buf": 36.4,
      "cov": true,
      "b0": 84.4,
      "pa": false,
      "rs": 4,
      "nl": 2,
      "ip": false,
      "want": 0,
      "stalls": 10,
      "ver": "1.47"
    }
  }
}
```
*Evidence:*
- Advance: `t` advanced from `57.6s` to `113.6s` continuously (`t_advance = 56.0s >= 10s`).
- Verbatim log copied to `.scratch/castlogs/pg_g1_bbb_pixel.log`.

#### 3. Big Buck Bunny Headless
Commands:
```bash
# Start headless run
curl -s -X POST http://127.0.0.1:7870/api/runs \
  -H "Content-Type: application/json" \
  -d '{"url": "https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8", "device": null, "label": "BBB Headless Gate 1"}'
# Response: {"ok":true,"id":"run_20261105_131855_f9a609e8","state":"starting"}

# Check run details
curl -s http://127.0.0.1:7870/api/runs/run_20261105_131855_f9a609e8
# Response served: {"local_url":"http://127.0.0.1:18100/live.m3u8?vod=1","mime_type":"application/x-mpegurl","strategy":"proxied-hls"}

# Fetch playlist
curl -s "http://127.0.0.1:18100/live.m3u8?vod=1"
```
Playlist output:
```m3u8
#EXTM3U
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=2149280,CODECS="mp4a.40.2,avc1.64001f",RESOLUTION=1280x720,NAME="720"
/p?u=https%3A%2F%2Ftest-streams.mux.dev%2Fx36xhzz%2Furl_0%2F193039199_mp4_h264_aac_hd_7.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=246440,CODECS="mp4a.40.5,avc1.42000d",RESOLUTION=320x184,NAME="240"
/p?u=https%3A%2F%2Ftest-streams.mux.dev%2Fx36xhzz%2Furl_2%2F193039199_mp4_h264_aac_ld_7.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=460560,CODECS="mp4a.40.5,avc1.420016",RESOLUTION=512x288,NAME="380"
/p?u=https%3A%2F%2Ftest-streams.mux.dev%2Fx36xhzz%2Furl_4%2F193039199_mp4_h264_aac_7.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=836280,CODECS="mp4a.40.2,avc1.64001f",RESOLUTION=848x480,NAME="480"
/p?u=https%3A%2F%2Ftest-streams.mux.dev%2Fx36xhzz%2Furl_6%2F193039199_mp4_h264_aac_hq_7.m3u8
#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=6221600,CODECS="mp4a.40.2,avc1.640028",RESOLUTION=1920x1080,NAME="1080"
/p?u=https%3A%2F%2Ftest-streams.mux.dev%2Fx36xhzz%2Furl_8%2F193039199_mp4_h264_aac_fhd_7.m3u8
```

Segment fetch:
```bash
curl -s -i "http://127.0.0.1:18100/p?u=https%3A%2F%2Ftest-streams.mux.dev%2Fx36xhzz%2Furl_0%2Furl_462%2F193039199_mp4_h264_aac_hd_7.ts" | head -10
```
Segment output:
```http
HTTP/1.1 200 OK
Server: BaseHTTP/0.6 Python/3.13.16
Date: Thu, 05 Nov 2026 07:49:32 GMT
Content-Type: video/mp2t
Access-Control-Allow-Origin: *
Access-Control-Allow-Headers: *
Cache-Control: no-store
Accept-Ranges: bytes
Connection: close
```
*Evidence: Headless server served HLS variant ladder and binary TS video segments on port 18100, then stopped via `POST /api/runs/{id}/stop`.*

---

### Proof 3: Isolation Verification (mtimes)

Mtimes and sizes of daemon files recorded before and after all Gate 1 tests:

| File | BEFORE (mtime, bytes) | AFTER (mtime, bytes) | Status |
|---|---|---|---|
| `~/.streaming-lan-cast/attempts.json` | `1793859401.8600` (24866 B) | `1793859401.8600` (24866 B) | **UNTOUCHED** |
| `~/.streaming-lan-cast/tuning.json` | `1793848596.3729` (433 B) | `1793848596.3729` (433 B) | **UNTOUCHED** |
| `~/.streaming-lan-cast/token` | `1793560581.3572` (32 B) | `1793560581.3572` (32 B) | **UNTOUCHED** |
| `~/.streaming-lan-cast/config.ini` | `1793716893.5379` (2469 B) | `1793716893.5379` (2469 B) | **UNTOUCHED** |
| `~/.streaming-lan-cast/logs/cast.log` | `1793859418.1361` (22640 B) | `1793859418.1361` (22640 B) | **UNTOUCHED** |
| `~/.streaming-lan-cast/logs/cli.log` | `1793863731.5184` (382915 B) | `1793863731.5184` (382915 B) | **UNTOUCHED** |
| `~/.streaming-lan-cast/logs/daemon.log` | `1793863826.1241` (3321520 B) | `1793863826.1241` (3321520 B) | **UNTOUCHED** |
| `$TMPDIR/streaming-lan-cast-cast.log` | `1793679403.8957` (1900 B) | `1793679403.8957` (1900 B) | **UNTOUCHED** |
| `$TMPDIR/streaming-lan-cast-source.json`| `1793863974.7063` (901 B) | `1793863974.7063` (901 B) | **UNTOUCHED** |
| `$TMPDIR/streaming-lan-cast-session.json.tmp.146` | `1793829359.5412` (181 B) | `1793829359.5412` (181 B) | **UNTOUCHED** |

*Spot-check verification:*
`cat ~/.streaming-lan-cast/attempts.json` contains no entries from the playground runs.

---

### Proof 4: Daemon Status Reachability

Throughout the playground test runs, the background launchd daemon remained reachable on port 9988:
```bash
curl -s -H "X-LanCast-Token: $(cat ~/.streaming-lan-cast/token)" http://127.0.0.1:9988/status
```
Output:
```json
{"ok": true, "casting": false, "active": false, "url": "", "device": "", "name": "", "title": "", "quality": "best", "strategy": "", "capabilities": []}
```

---

## 3. Git Staging Status

- Baseline remains strictly intact: `git diff --cached --stat` shows the exact 141 staged baseline files.
- All Gate 1 work (`helper/streaming_lan_cast/config/paths.py`, `playground/`, `tests/test_playground_gate1.py`, `tests/test_00_isolation.py`, `tests/test_zz_isolation_check.py`) is unstaged and ready for Gate 1 review.

---

## 4. Round 2: Response to Gate 1 Review

### G1-1: Real Temp Files Overwrite & Leak Test Verification

1. **Root Cause Analysis**:
   - In `tests/__init__.py:20` and `tests/test_00_isolation.py:13`, `tempfile.mkdtemp()` was invoked before setting `os.environ["TMPDIR"]`.
   - In Python's standard library, `tempfile.mkdtemp()` executes `tempfile._get_default_tempdir()`, which reads `TMPDIR` once and permanently caches the result in the global variable `tempfile.tempdir`.
   - Modifying `os.environ["TMPDIR"]` afterwards had zero effect on `tempfile.gettempdir()`.
   - When `helper.streaming_lan_cast.config` was subsequently imported during the test suite, constants `STATEFILE`, `SESSION_FILE`, and `SOURCE_FILE` evaluated `os.path.join(tempfile.gettempdir(), ...)`, pointing directly into the real system temp folder (`/var/folders/.../T/`) and overwriting the live daemon's files.
   - Furthermore, `tests/__init__.py` was redundant and not loaded during `python3 -m unittest discover -s tests`.

2. **Fixes Applied**:
   - **Removed Duplicate Bootstrap**: Deleted `tests/__init__.py`.
   - **Non-Caching Sandbox Creation**: In `tests/test_00_isolation.py`:
     - Reads real host locations (`_REAL_TMPDIR` and `_REAL_SLC_HOME`) before modifying environment.
     - Creates the sandbox tree (`home/` and `tmp/`) using `os.makedirs` without calling `tempfile.mkdtemp()`.
     - Explicitly assigns `os.environ["SLC_HOME"]`, `os.environ["TMPDIR"]`, AND `tempfile.tempdir = sandbox_tmp`.
     - Uses a process-level guard (`sys._slc_isolation_data`) ensuring that even if `test_00_isolation` is imported under multiple module names, the original snapshot and sandbox paths are preserved and never nested.
   - **End-of-Suite Re-Assertion & Daemon-Aware Leak Test**: In `tests/test_zz_isolation_check.py`:
     - Re-asserts that `tempfile.gettempdir()`, `config.STATEFILE`, `config.SESSION_FILE`, `config.SOURCE_FILE`, and `config.TOKEN_DIR` remain strictly inside the sandbox (catching any test that resets them mid-run).
     - Checks if the live daemon or cast process is active on the host by reading the real PIDFILE (`streaming-lan-cast-proxy.pid`) and running `os.kill(pid, 0)` without network calls.
     - If the daemon was actively casting during the run (modifying state/logs), it skips the mtime comparison with `self.skipTest(...)` detailing the modified files; if the daemon is inactive, any file modification causes immediate `self.fail()`.
   - **Worker Process Isolation**: Updated `playground/worker.py` to assign `tempfile.tempdir = os.path.abspath(TMP_DIR)` immediately after setting `os.environ["TMPDIR"]`.

3. **Test Suite Verification**:
   - `uv run --project playground --python 3.13 python3 -m unittest discover -s tests`:
     - **Ran 237 tests in 44.348s — OK (skipped=2)**
     - Path assertions confirmed in sandbox; mtime diff cleanly skipped due to live Quest cast (PID 47027).
   - `python3 -m unittest discover -s tests` (Python 3.15 without FastAPI):
     - **Ran 237 tests in 41.015s — OK (skipped=12)**
   - Static analysis: `uvx pyflakes playground/*.py tests/test_00_isolation.py tests/test_zz_isolation_check.py tests/test_playground_gate1.py`: **0 warnings (clean)**.

---

### G1-2 & R2-2: Stale Session Prevention, Port Rotation & Safe Device Idle

1. **Root Cause Analysis**:
   - In `pg_g1_bbb_pixel.log`, the receiver fetched sub-playlists from `:18100` before the LOAD command was sent, and the first status report read `t=63.6 stalls=10`.
   - The previous worker process had exited on SIGTERM without calling `driver.stop()`.
   - Consequently, the Shaka receiver on the device remained alive in the background and continued polling port 18100.
   - When the next run started on the same port 18100, the still-running receiver fetched from it immediately, attributing stale playback to the new run.
   - Furthermore, `check_device_idle` previously defaulted to `idle: True` on connection errors and called `cc.quit_app()` unconditionally, which would terminate other running apps.

2. **Fixes Applied**:
   - **Worker Teardown Hooks**:
     - In `playground/worker.py`, tracked `_DRIVER` and `_SESSION` globally.
     - Registered `_sig_handler` (for SIGTERM/SIGINT) and `atexit` callbacks that explicitly invoke `_DRIVER.stop()` and `_SESSION.cleanup()`.
     - `driver.stop()` sends `{"type": "stop"}` to receiver channel `urn:x-cast:slc`, calls `cc.quit_app()`, and disconnects the Cast socket.
   - **Port Rotation**:
     - Implemented rotating port allocation `_find_free_port()` across range `18100..18200` (`_NEXT_WORKER_PORT`), preventing immediate reuse of recently freed ports across runs.
   - **Safe Device Idle Verification (`check_device_idle`)**:
     - Connects via `_cast_connect(device, 8009, timeout=3.0)`.
     - If connection fails: returns `idle: None` with `error: "<reason>"` (never falsely reports idle).
     - App safety: Only calls `quit_app()` if `app_id == _CAST_RECEIVER_APP` (`C4B6F8FF`). If another app (e.g. YouTube, Netflix) is running, it leaves it running and returns `idle: False` with `app_id`.
     - Confirms idle (`idle: True`) only when in Backdrop (`CC1AD845`, `E8C28D3C`, or display name `Backdrop`) or standby.
     - In `stop(run_id)`, after waiting up to 5s for the worker group to exit, calls `check_device_idle` and writes `{"type": "device_idle", "device": ..., "idle": true, ...}` into `events.jsonl`.
   - **Unit Tests Added**: Added 3 test cases in `tests/test_playground_gate1.py`:
     - Our app running (`C4B6F8FF`) -> `quit_app` called, returns `idle: True`.
     - Another app running -> `quit_app` NOT called, returns `idle: False`.
     - Connect raises exception -> returns `idle: None` with `error`.

---

### G1-3 & R2-3: Timing Explanation of `shaka/310 … 1002`

1. **Corrected Timing Analysis**:
   - On the old run log, LOAD was sent at `13:13:06`, and the `shaka/310` error arrived at `13:13:08` (2 seconds *after* the new run issued LOAD, not before it).
   - Because the previous run's worker was killed without stopping the receiver app, the old player was still alive on the receiver and had in-flight `/p?u=` segment requests directed at port 18100.
   - When the new worker bound to the same port 18100 and received those stale requests for segments it was not serving, it returned an error (400 Bad Request or connection reset).
   - The player caught this as Shaka 1002 (`BAD_HTTP_STATUS`) at `13:13:08`.
   - In `docs/receiver/index.html:336`, `describe(er, 1)` slices strings to 32 characters (`len("http://192.168.50.211:18100/p?u=") == 32`), which truncated the reported URL.
   - Because `EV.PLAYING` in `index.html:354` does not clear `stats.lastError`, that initial 1002 error remained attached to all subsequent status telemetry.

---

### R2-4: Clean Hardware Runs on `TestDevice[Cast]` (`192.168.50.52`)

Device changed per owner instruction from Pixel to **`TestDevice[Cast]` at `192.168.50.52`** (AirScreen, uuid `af1732f44e124f4f9eec3ee0875b476b`).
Checked `/status`: Daemon is casting to `192.168.50.62` (Oculus Quest), so `192.168.50.52` was completely free.

#### 1. Run A (`run_20261106_205602_46be36d6`)
- **Port**: `18100`
- **Initial Device State**: `check_device_idle` returned `{'device': '192.168.50.52', 'idle': True, 'app_id': 'E8C28D3C'}` (standby Backdrop).
- **Log Sequence**:
  - `20:56:23 launching receiver app (attempt 1; running now: E8C28D3C, standby=True)`
  - `20:56:26 LOAD -> http://192.168.50.211:18100/live.m3u8?vod=1&guard=1 ... to TestDevice[Cast]`
  - `20:56:27 proxy: receiver fetched /live.m3u8` (No fetches prior to LOAD)
  - `20:56:38 telemetry rx=1.47 state=buffering buf=0s t=0 stalls=0` (First telemetry `t=0`, `stalls=0`)
  - `20:56:49 playing (receiver rx=1.47)`
  - Telemetry advanced from `t=2.4s` to `t=12.4s` continuously (`t_advance: 10.0s`).
  - `20:57:10 pychromecast Quitting current app ... Receiver:Stopping current app 'C4B6F8FF'`
- **Stop Confirmation**:
  - `events.jsonl` entry:
    ```json
    {"type": "device_idle", "ts": 1793978850.691801, "device": "192.168.50.52", "idle": true, "app_id": "E8C28D3C"}
    ```
- **Evidence File**: Full verbatim log saved to [`.scratch/castlogs/pg_g1_bbb_testdevice_run_b.log`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/.scratch/castlogs/pg_g1_bbb_testdevice_run_b.log).

---

## Gate 1.5: DLNA Device Runs, cURL Importer, and `x-hls-to-ts` Experiment

### 1. Implementation Summary

#### 1a. DLNA Device Runs
- **DLNA Transport Execution**:
  - `playground/worker.py` dynamically resolves whether the target device is DLNA (by profile preference, device kind, or AVTransport control URL discovery).
  - Uses `helper.streaming_lan_cast.drivers.dlna._dlna_control_for` to find the device's AVTransport control URL without hardcoding.
  - Instantiates `DlnaDriver(args.tv, control_url=control_url)` and delegates session execution to `run_player_session(args, driver, session, is_cast=False)` with safety cleanup.
  - Raw DLNA mode implemented via `spec.raw_dlna = {url, mime, didl}`.
- **Telemetry & Stall Classification**:
  - Worker polls `transport_state` and `position_info` every 2s, recording proxy byte counters (`_PROXY_STATS`) and emitting `telemetry` events: `{state, t, dur, bytes_served}`.
  - `playground/core.py:wait()` classifies DLNA playback:
    - Advance $\ge 10$s from initial position $\to$ `playing`.
    - Renderer in `PLAYING` with `t=0` stuck for $\ge 45$s $\to$ `stalled` with evidence `"renderer PLAYING, position 0:00 for 45s, N bytes served"`.
    - Renderer in `STOPPED` or `ERROR` before reaching `playing` $\to$ `failed`.
- **Teardown & Device Idle**:
  - `stop()` sends UPnP `Stop` SOAP command to the control URL.
  - `check_device_idle` queries `transport_state(control_url)`. Reports `idle: true` on `STOPPED` / `NO_MEDIA_PRESENT`, `idle: false` on active states, and `idle: null` with error if unreachable.
- **Safety**:
  - Checks daemon `/status` with auth token (`~/.streaming-lan-cast/token`). Returns 409 Conflict if active on the target device unless `force=true`.
  - Requires explicit owner confirmation prior to casting to the owner's Oculus Quest (`192.168.50.62`).

#### 1b. "Copy as cURL" Importer (`POST /api/import/curl`)
- Implemented in `playground/curl_import.py` and routed in `playground/app.py`.
- Parses browser "Copy as cURL" commands using `shlex` with line-continuation stripping (`\\\n`, `^\n`, `^"` caret unescaping).
- Handles `-H/--header`, `-b/--cookie` ($\to$ `Cookie` header), `-A/--user-agent`, `-e/--referer`, `--compressed` (ignored), and `--url`.
- Secrets safety: Endpoint response is returned directly to caller and never logged; `spec.json` is created with mode `0600`; `runs.jsonl` preserves only header names.

#### 1c. Experiment `x-hls-to-ts` (`playground/experiments/x_hls_to_ts.py`)
- Strategy-shaped class with `id = "x-hls-to-ts"`, `label = "EXPERIMENT: HLS to TS (ffmpeg copy)"`, `auto = False` (pin-only, never auto-picked).
- `accepts`: Returns `True` for `src.protocol == "hls"` on `caps.transport == "dlna"`; returns `False` for progressive files or Cast devices.
- `start`:
  1. Starts helper's `make_hls_proxy` on loopback `127.0.0.1:0` (handling AES-128 key, disguised `.html` segments, and browser-fingerprint retry).
  2. Spawns `ffmpeg -allowed_extensions ALL -allowed_segment_extensions ALL -extension_picky 0 [-ss start_at] -i http://127.0.0.1:<port>/live.m3u8 -map 0:v:0 -map 0:a:0? -c copy -f mpegts pipe:1`.
  3. Serves stdout as continuous `video/mp2t` on LAN IP with DLNA streaming headers (`transferMode.dlna.org: Streaming`, `DLNA_LIVE_CF`).
  4. Design Choice: "Start ffmpeg per GET" was chosen over a ring buffer because HEAD requests receive DLNA headers immediately without spawning ffmpeg, and reconnects start a clean stream without risking buffer underruns.

---

### 2. Hermetic Verification (§2a)
- Created `tests/test_playground_gate15.py` with 12 hermetic test cases:
  - Chrome bash cURL parsing.
  - Chrome cmd cURL parsing with Windows caret continuations and escapes.
  - Firefox cURL parsing.
  - `-b` cookie and `-A` user-agent flags.
  - Quoted headers with semicolons and equals (`Content-Type`, `Cookie`).
  - Synthetic event DLNA classification: advance $\ge 10$s $\to$ `playing`.
  - Synthetic event DLNA classification: stuck at 0:00 for 45s $\to$ `stalled` (with exact Quest 4XVR evidence string).
  - Synthetic event DLNA classification: early `STOPPED` $\to$ `failed`.
  - DLNA worker drift guard: asserts imports of `DlnaDriver` and `_dlna_control_for`, instantiation of `DlnaDriver`, and call to `run_player_session(..., is_cast=False)`.
  - `x-hls-to-ts` accepts logic (HLS on DLNA yes, file no, Cast no).
  - `x-hls-to-ts` exclusion from auto-plan (`auto = False`).
  - `ffmpeg` command-builder validation (required flags present, zero auth/HTTP headers in argv).
- **Test Results**:
  - Python 3.13 (`uv run`): **Ran 259 tests in 45.564s — OK (skipped=2)**.
  - Python 3.15: **Ran 259 tests in 42.771s — OK (skipped=12)**.
  - Static Analysis: `uvx pyflakes playground/*.py playground/experiments/*.py tests/test_playground_gate*.py` $\to$ **0 warnings (clean)**.
  - Staging Baseline: `git diff --cached` remains 100% untouched.

---

### 3. Gate 1.5 Round 1 Corrections & Strategy Review

#### G15-1: `MediaSession` Constructor Fix
- **Root Cause**: `MediaSession.__init__` in `helper/streaming_lan_cast/core/session.py:40` does not accept a `url` keyword argument (it takes `local_url`, `mime_type`, `title`, etc.). Both `playground/worker.py` (the `raw_dlna` branch) and `playground/experiments/x_hls_to_ts.py` inadvertently passed `url=...`, causing a `TypeError`.
- **Fix**: Removed the `url` parameter from both call sites.
- **Hermetic Tests Added**:
  - `test_x_hls_to_ts_start_creates_valid_session`: Calls `strat.start(ctx)` on loopback context and confirms that `MediaSession` is instantiated cleanly without `TypeError` and shuts down properly.
  - `test_raw_dlna_session_creation`: Instantiates raw DLNA session and confirms property assignment without `TypeError`.
  - All 14 tests in `tests/test_playground_gate15.py` pass.

#### G15-2: Review of `hls_ts.py` and `hls_file.py`
- **`hls_file.py` (Seekable TS File)**:
  - Specifically handles finished HLS VODs for DLNA renderers that support native file playback and range requests (such as 4XVR on the Quest).
  - Uses `servers/hls_file.py:HlsFile` to inspect playlist segment headers via `Range: bytes=0-0` probes. Computes exact unpadded MPEG-TS file size by mapping AES-128 ciphertext length to the single multiple of 188 within `[cipher-16, cipher-1]`.
  - Serves HTTP byte-range requests directly from decrypted chunk cache with read-ahead.
  - Allows 4XVR to expose a native seek bar.
- **`hls_ts.py` (Continuous TS Stream)**:
  - Repackages HLS sources into a continuous MPEG-TS stream using `ffmpeg -c copy` from the loopback proxy (`127.0.0.1`).
  - Supports live HLS as well as VODs that cannot be mapped as seekable files.
  - Provides seeking via re-cast (`-ss` flag passed to ffmpeg).
- **Updated Live Matrix**:
  - R1: `proxied-hls` on Quest (baseline failure check)
  - R2: `live-pipe` on Quest (`caps_overrides: {"hls_vod": false}`)
  - R3: `hls-ts` on Quest (continuous TS stream)
  - R4: `hls-file` on Quest (seekable TS file)
  - H1: `hls-file` headless (`HEAD` length + `ffprobe`)

#### Test Suite Status
- Python 3.13 (`uv run`): **Ran 268 tests in 36.622s — OK (skipped=1)**.
- Python 3.15: **Ran 268 tests in 32.211s — OK (skipped=11)**.
- Pyflakes: 0 warnings.
- `git diff --cached` remains 100% untouched.




