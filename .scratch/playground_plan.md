# Plan: casting playground + local receiver harness

Status: planned 2026-11-05. A separate track that runs **before Phase 7 step 7.0**: Phase 7's measurements
and device matrix get done in it. Background: `.scratch/documenting-thoughts.md` §21–§22.

## 0. Goal, non-goals, principles

**Goal.** One place where the owner (through a UI) and the AI (through Bruno on the command line) can try
anything on a discovered device:
- a source, a strategy, its params, capability overrides, a raw Cast LOAD or DLNA metadata;
- see the receiver's telemetry and an outcome;
- compare runs;
- iterate until it's right, then port it into the helper.

It also has a local **receiver harness**: the receiver's player logic in a Chrome tab, for player problems
that don't need the device.

**Non-goals:**
- Not a second product. It doesn't replace the daemon or the extension.
- No changes to how the daemon casts.
- No own Cast App ID: no $5, so the real device keeps upstream's receiver 1.47. Optional later (§9).

**Principles:**
1. **Partially independent.** It imports `helper.streaming_lan_cast` as a library and copies none of its
   logic. Its own process, ports, state dir and dependencies.
2. **Experiments are written against the real contracts** (`Source`, `DeviceCaps`, `Strategy` /
   Phase 7 routes, `StrategyContext`). Porting means moving one file and adding a test.
3. **The evidence rule is built in.** An outcome comes from telemetry through the same `OutcomeClassifier`
   as Phase 6, and "playing" means t advanced ≥10 s.
4. **One core, two front-ends:** FastAPI REST, for Bruno and the AI, plus a Gradio UI mounted on the same
   server. Both call the same functions.

## 1. Shape

```
playground/  (uv project, Python 3.12/3.13, localhost only, port 7870)
  app.py ── FastAPI ──┬── REST /api/...  ◀── Bruno (bru run) / curl  ◀── AI
                      ├── Gradio UI /ui  ◀── owner
                      └── static /harness ◀── Chrome tab (receiver harness)
  core.py ── library layer over helper.streaming_lan_cast (discover, probe, plan, runs, results)
  worker.py ── one subprocess per run: resolve → strategy.start → (driver | headless) → telemetry
  experiments/*.py ── strategy-shaped experiments, registered only in the playground
```

## 2. Isolation from the daemon (P0, the only change to helper code)

The helper keeps its state in two places:
- `tempfile.gettempdir()`: PIDFILE, STATEFILE, SESSION_FILE, SOURCE_FILE, PROXY_* files;
- `TOKEN_DIR = ~/.streaming-lan-cast`: logs, config, token, tuning.json, attempts.json.

A playground run that writes to either would collide with the daemon.
- **Temp files:** `worker.py` sets `TMPDIR=playground/results/<run>/tmp` before importing the package.
  `tempfile` honours it, so no helper change is needed.
- **`TOKEN_DIR`:** add one env override in `config/__init__.py`:
  `TOKEN_DIR = os.environ.get("SLC_HOME") or os.path.join(os.path.expanduser("~"), ".streaming-lan-cast")`.
  - (Correction: `~/.streaming-lan-cast` is built in five places; see `handover_playground.md` C-a.)
  - The playground sets `SLC_HOME=playground/results/<run>/home` (copy `config.ini` in if present).
  - This also fixes the open item "tests write to the real daemon.log": the test suite sets `SLC_HOME`
    to a temp dir.
  - P0 includes that test-harness change.
- **Ports:** the worker binds from 18100 upward (`--port`). The daemon owns 9988 and its workers start at
  8088.
- **Device contention:** before any run on a device, `core.device_busy(ip)` asks the daemon's `/status`
  (token from the real `~/.streaming-lan-cast/token`, read-only). If the daemon is casting to that device,
  the run is refused unless `force=true`. A forced run's result notes that it pre-empted a daemon cast.
  - On Cast, launching our receiver takes the device over. The daemon's cast is not restarted by us.

## 3. Components

### 3.1 `core.py`: the library layer
All are plain functions, used by both REST and Gradio.

| Function | Uses (helper) | Returns |
|---|---|---|
| `devices()` | `control/discovery.discover_all_devices()` | name, ip, kind (cast/dlna), model, matched profile |
| `caps(ip, overrides={})` | `DeviceProfileRegistry` + `DeviceCaps` | the effective caps, with overridden fields marked |
| `probe(url or urls, headers={})` | `media/probe.probe`, `resolvers.registry.ResolverRegistry` | `Source.describe()`, renditions, timeline, alternates, as JSON |
| `plan(source, caps, pin=None)` | `strategies.options()` / Phase 7 `planner.plan()` | each strategy/route: applies, why, traits, params |
| `start_run(spec)` | spawns `worker.py` | run id |
| `wait(run, until, min_advance, timeout)` | the run's telemetry stream | outcome + metrics + last telemetry |
| `stop(run)` | signals the worker; it stops the driver | final outcome |
| `runs()` / `run(id)` | `results/runs.jsonl` | history, log paths |

### 3.2 `worker.py`: one subprocess per run
It mirrors `cli.run_cast` / the DLNA run path and calls the same functions:
`AppLifecycle.bootstrap`, `core/orchestrator.cast_session`, `cli.run_player_session` with
`CastDriver` / `DlnaDriver`. Differences:
- **Spec in, events out.** It reads a JSON run spec and writes one JSON line per event to
  `results/<run>/events.jsonl`: `resolved`, `strategy`, `served`, `telemetry`, `outcome`, `stopped`.
  - Telemetry comes from the Cast driver's `slc.last` and the DLNA position monitor. These are the same
    signals the Phase 6 classifier reads.
- **Capability overrides.** `spec.caps_overrides` is applied to `DeviceCaps` before planning, e.g.
  `{"hls_fmp4": false, "vcodecs": ["avc"]}`.
- **Headless mode** (`spec.device = null`): it starts the strategy's server and prints `local_url`, with
  no driver. The receiver harness or any player then plays that URL. The device-free path for every
  strategy.
- **Experiments.** `spec.experiment = "name"` loads `experiments/name.py`. It registers extra strategies
  or routes (§3.5) into the registry for this process only.
- **Raw mode** (low-level tests, still in the worker):
  - `spec.raw_cast_load = {...}`: our receiver with a hand-written LOAD (contentType, streamType, custom
    URL marks).
  - `spec.raw_dlna = {mime, didl}`: SetAVTransportURI with hand-written metadata.
- **Logging.** Logs go to `results/<run>/cast.log` through the helper's normal logging (because of
  `SLC_HOME`).

**Drift guard:** the test `test_worker_uses_cli_paths` asserts that worker.py imports and calls
`cast_session` and `run_player_session`, rather than having its own copies.

### 3.3 REST API (FastAPI, `127.0.0.1:7870`)

| Method / path | Body / query | Notes |
|---|---|---|
| GET `/api/devices` | | discovery, cached 30 s; `?refresh=1` |
| GET `/api/devices/{ip}/caps` | `?overrides=` | |
| POST `/api/probe` | `{url}` or `{urls, headers}` | |
| POST `/api/plan` | `{probe_id or url, ip, overrides, pin}` | |
| POST `/api/runs` | run spec (§3.2) | 409 if the device is busy and not forced |
| GET `/api/runs/{id}` | | spec, state, outcome, last telemetry |
| POST `/api/runs/{id}/wait` | `{until: playing\|stalled\|failed\|any, min_advance: 10, timeout: 90}` | **blocks** server-side; returns the outcome. This is what makes Bruno assertions possible |
| POST `/api/runs/{id}/stop` | | |
| GET `/api/runs/{id}/events` | `?since=` | the events.jsonl tail |
| GET `/api/runs/{id}/log` | `?tail=200` | |
| GET `/api/runs` | `?device=&limit=` | history |
| POST `/api/harness/{id}/status` | telemetry JSON | the harness reports here (§3.6) |

Run spec (JSON):
```json
{"url": "...", "headers": {}, "device": "192.168.50.52" | null, "strategy": "auto" | "<id>",
 "params": {}, "quality": "best", "caps_overrides": {}, "start_at": -1,
 "experiment": null, "raw_cast_load": null, "raw_dlna": null, "label": "free text", "force": false}
```

### 3.4 Gradio UI (`/ui`)
- **Devices:** the discovered list, profile, effective caps, and override toggles per cap field.
- **Source:** URL (or pasted URLs and headers) → probe → renditions, timeline, alternates.
- **Plan:** the strategy list with applies/why/traits. Pick one, set params, start.
- **Run:** live telemetry (t, buf, stalls, err, as a small chart of t over time), outcome badge, log tail,
  stop. "Re-run with changes" clones the spec.
- **Harness:** opens `/harness?run=<id>` (or any URL) in a new tab, with a profile emulation picker.
- **History:** a table of runs (label, device, strategy, params, overrides, outcome, first_play_s, MB). Two
  selected runs can be diffed side by side.

### 3.5 Experiments
`experiments/<name>.py` defines a class in the shape of a `Strategy` (later a Phase 7 route), plus a
`register(registry)` hook.

```python
class SegmentedMp4ForCast(Strategy):   # e.g. G5: progressive MP4 -> HLS on AirScreen
    id = "x-segmented-mp4"; label = "EXPERIMENT ..."; auto = False
    def accepts(self, src, caps): ...
    def start(self, ctx): ...          # reuses helper servers/pipelines
def register(reg): reg.insert(0, SegmentedMp4ForCast())
```

- Experiment ids start with `x-` and are never auto-picked (pin only).
- **Porting** = move the class to `strategies/`, drop the `x-`, add it to `REGISTRY`, write a unit test,
  and keep the Bruno request as its device check.

### 3.6 The local receiver harness (`playground/harness/`)
**What it is.** A static page (`index.html` + `policy.js`) served at `/harness`. It reproduces in desktop
Chrome what the real receiver (`docs/receiver/index.html`, 1.47) does with a LOAD:
- **The same URL-mark policy as the receiver's LOAD interceptor:**
  - `.mp4` / `.webm` / `.mpd` / HLS content type;
  - `ts=1` segment format;
  - `vod=1` and `rp=1` → stream type;
  - `ll=1` low latency;
  - `tc=1` long timeouts.

  These come from `docs/receiver/index.html:190-262`.
- **The same Shaka config:** retry parameters, bufferingGoal 30 / 12 for LL, rebufferingGoal,
  stallEnabled/stallSkip, gapDetectionThreshold, defaultPresentationDelay 0/3/6/14.
- **Like the receiver, direct files skip Shaka:** `.mp4` / `.webm` play through a plain `<video src>`,
  as CAF does on the device. That explains the shaka/905 seen on AirScreen.
- **The receiver's telemetry shape:** `{type: "status", state, t, buf, stalls, err, cov, b0}` every 3 s.
  It's POSTed to `/api/harness/{run}/status`, so the same classifier, `wait` endpoint and Bruno
  assertions work for harness runs.

**Shaka version.** CAF loads its own bundled Shaka on the device. The harness pins
`shaka-player@4.x` from cdnjs, the closest to what CAF v3 ships.
- Record the exact device version once, if the receiver exposes it (`shaka.Player.version` in the
  telemetry needs the $5 receiver). Until then, note it as a known difference.

**Profile emulation (closes most of the "Chrome decodes more than AirScreen" gap):**
- `?emulate=airscreen` wraps `MediaSource.isTypeSupported` and `HTMLMediaElement.canPlayType` so that
  only the profile's `vcodecs`/`acodecs` pass (AirScreen: avc, vp9 / aac). An AV1 source then fails as it
  does on AirScreen (TestDevice).
- Shaka restrictions get `maxHeight = caps.max_height`.
- The profile JSON comes from `/api/devices/{ip}/caps` or a profile name.
- Separate-audio refusal: emulate `hls_separate_audio=False` by failing the load when the manifest has
  audio-only variants. Label it "emulated", because AirScreen's real failure mode is a stall, not an
  error.

**Drift guard.** `policy.js` starts with `MIRRORS_RX = "1.47"`. A test reads `RX_VERSION` from
`docs/receiver/index.html` and fails when they differ, so a receiver update forces a harness review.

**Limits, stated in the UI:**
- It's not the device's webview: no CAF, no remote keys, no real decoder limits beyond the emulation.
- Device-only problems (AirScreen's own player bugs, thermal, Wi-Fi) still need the device.

**Automation (P4, optional).** For harness runs without a human, Playwright drives **Google Chrome**
(`channel="chrome"`, because Playwright's bundled Chromium has no H.264/AAC). It opens the harness
headless and waits.

### 3.7 Bruno collection (`playground/bruno/`)
- `bruno.json`, `environments/lan.bru` (`base=http://127.0.0.1:7870`, `airscreen=192.168.50.52` (TestDevice),
  `quest=192.168.50.62`), `environments/headless.bru` (`device` empty).
- Folders:
  - `00-health` (devices, caps);
  - `10-probe` (BBB, eporner fixture, YouTube VOD/live, Dailymotion, Vimeo);
  - `20-matrix` (one request chain per device case: start → wait → assert → stop);
  - `30-harness`;
  - `90-experiments`.
- Assertions in the `.bru` files, e.g. `res.body.outcome.result: eq playing`,
  `res.body.outcome.metrics.t_advance: gte 10`, `res.body.strategy: eq transcode-h264`.
- Chains use `bru.setVar("run", res.body.id)` between start/wait/stop.
- Run: `bru run bruno/20-matrix --env lan --output results/bruno-<date>.json`.
  - That JSON plus each run's `cast.log` **is** the evidence for future phase reviews, replacing hand-made
    `run_case*.py` scripts and copied logs.
- Install: `npm i -g @usebruno/cli` (not installed yet).

### 3.8 Results store
- `playground/results/` (gitignored): `runs.jsonl` (one line per run: spec, outcome, metrics, paths) and
  `<run>/` (events.jsonl, cast.log, tmp/, home/).
- Pruning: keep the last 200 runs, or prune with `?prune=`.
- Secrets: headers are stored only in `<run>/spec.json` (0600), never in `runs.jsonl`. URLs in
  `runs.jsonl` are redacted with `utils._redact_url`.

## 4. Safety
- **Localhost only:** uvicorn `--host 127.0.0.1`, Gradio `share=False`. No auth beyond that.
- **Never writes the daemon's files** (§2). Reads the daemon token only to ask `/status`.
- **Busy-device refusal by default** (§2).
- **Dependencies stay out of the helper:** `playground/pyproject.toml` (fastapi, uvicorn, gradio,
  playwright optional), `requires-python = ">=3.12,<3.14"`, run with
  `uv run --project playground app.py`. The helper is imported from the repo path, not installed.
- **The worker's subprocesses are killed with the run** (process group). Startup reaps orphaned workers
  older than the playground.

## 5. Steps

**P0. Isolation hook:**
- Add `SLC_HOME` to `config/__init__.py`.
- The test suite sets `SLC_HOME` to a temp dir (fixes tests writing to the real logs).
- Test: `TOKEN_DIR` follows `SLC_HOME`; nothing is created under the real home during the suite.

**P1. Core + worker + REST, Cast and headless:**
- `devices`, `caps`, `probe`, `plan`, `runs` (start/wait/stop/events/log).
- worker.py on the cli paths, with headless mode.
- Tests (hermetic): spec validation, busy-device refusal, the wait logic on a synthetic events.jsonl, the
  drift guard.

**P2. Gradio UI:** the tabs in §3.4, except Harness. A screenshot as `.scratch/castlogs/pg_ui.png`.

**P3. Receiver harness:**
- `policy.js` mirrored from 1.47, the Shaka config, telemetry POST, profile emulation, the drift-guard
  test.
- Device-free check: BBB headless + harness → `playing`.
- Emulated AirScreen + eporner AV1 → fails the way AirScreen (TestDevice) does.

**P4. Bruno + DLNA + raw modes:**
- The collection in §3.7, with the Phase 6 matrix cases as requests.
- DLNA runs (the Quest), `raw_cast_load`, `raw_dlna`.
- Optional Playwright harness automation.

**P5. First experiments, which feed Phase 7:**
- G5: progressive MP4 → HLS on AirScreen.
- G1: separate-audio live muxed to TS HLS on AirScreen.
- Measure whether real Chromecast hardware plays progressive MP4, if one is available.
- Results go in `documenting-thoughts` and the Phase 7 plan.

## 6. Tests (hermetic; `tests/test_playground_*.py`, skipped if fastapi isn't importable)
- Spec validation and defaults; redaction in `runs.jsonl`; headers only in `spec.json` with 0600.
- Busy-device logic with a mocked daemon `/status` (busy → 409, forced → allowed and noted).
- `wait`: a synthetic telemetry sequence → `playing` only after ≥10 s of advance (it reuses
  `OutcomeClassifier`, including the Phase 6 C1 resume fix), plus stalled, failed and timeout.
- The worker drift guard (§3.2) and the harness drift guard (§3.6).
- `SLC_HOME` isolation (P0).

## 7. Acceptance
- From Bruno alone, the AI can:
  - cast BBB to TestDevice, wait, assert `playing` with ≥10 s advance, and stop;
  - do the same headless through the harness.
- The owner can do the same from the Gradio UI. Screenshot.
- While the playground runs a headless case, the daemon still casts normally, and its logs, tuning.json
  and attempts.json are untouched (checked by mtime before and after).
- The emulated AirScreen harness rejects AV1 the way the device does.
- The full suite still passes. pyflakes `undefined|before assignment` is empty.

## 8. Open questions (decided 2026-11-05: handed to the implementer through `handover_playground.md`; Bruno in `playground/bruno/`; cited evidence copied to `.scratch/castlogs/`)
- **Q1. Who builds it?** The owner, me, or a handover like Phases 5–6. It's mostly new files, so a
  handover is easy to review: everything is under `playground/`, plus the `SLC_HOME` change (C-a).
- **Q2. Should Bruno files live in `playground/bruno/` (proposed) or at the repo root?**
- **Q3. Should `playground/results/` keep bruno JSON outputs** that phase reviews cite? Proposed: copy
  the cited ones into `.scratch/castlogs/`, as now.

## 9. Later (not in this plan)
- **Own Cast receiver ($5 App ID)** pointing at the fork's GitHub Pages, or at a Tailscale Funnel URL to
  the Mac for instant reloads. The harness `policy.js` and the real receiver would then share one file,
  and the receiver could report `cd` (codecs) and `ve` (element error), as in 1.50. See §22.
- Device-reported codecs feeding `DeviceCaps` (needs the above).
