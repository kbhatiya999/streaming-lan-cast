# Handover: casting playground + local receiver harness

For: the implementer (the person who did Phases 5–6). Reviewer: Claude, at three gates.
Design: `.scratch/playground_plan.md`. Read it fully first. This file adds the rules, the gates, the
corrections to the plan, and what each gate must prove. Where the two disagree, this file wins.

## 0. Rules (same as Phases 5–6, plus playground-specific ones)

1. **Branch and git.**
   - Work on `refactor/unified-media-engine` and commit nothing.
   - Everything already staged (Phases 0–6, 140+ files) is the baseline: `git diff --cached` must stay
     unchanged. Your work stays unstaged; the reviewer stages it on approval.
2. **Helper code stays as it is,** except the `SLC_HOME` change (§2, G1). Anything else you think the
   helper needs goes in the summary as a proposal, not as an edit.
3. **Never touch the daemon's state.**
   - The daemon's state is `~/.streaming-lan-cast/` (logs, token, tuning.json, attempts.json,
     config.ini) and the temp files in `tempfile.gettempdir()` (`streaming-lan-cast-*`).
   - The playground may *read* the token, only to call the daemon's `/status`.
   - Each gate proves this with mtimes (§5).
4. **Devices are shared with the owner.**
   - Before any cast, check the daemon's `/status` (header `X-LanCast-Token: <~/.streaming-lan-cast/token>`).
   - If the device is busy, don't cast. Never restart the daemon while someone is casting.
5. **Evidence:**
   - A cast "plays" only when telemetry shows `t` advancing ≥10 s after the first `playing`.
   - Logs and Bruno output are copied verbatim into `.scratch/castlogs/pg_*.{log,json}`.
   - A case that doesn't play is reported as a finding. Never edit or summarise a log in place of the
     log.
   - **Keep every script or Bruno request that produced cited evidence.** In Phase 6 the runners were
     deleted, and a wrong claim couldn't be traced.
6. **Tests:**
   - `python3 -m unittest discover -s tests` passes. Record the count; the baseline is 225 OK, 1 skipped.
   - `uvx pyflakes helper/streaming_lan_cast playground | grep -E "undefined|before assignment"` is empty.
   - New tests are hermetic: no network and no devices.
   - The playground tests are skipped when fastapi isn't importable, so the helper's suite runs without
     the playground deps.
7. **Summary:** write `.scratch/handover_playground_summary.md`, with one section per gate. List each
   claim next to its evidence file and line. Append to `.scratch/documenting-thoughts.md` as §26 onward.

## 1. Environment facts you'll need

- **Python:**
  - The default `python3` is 3.15. Gradio's dependencies may not have 3.15 wheels.
  - The playground is its own uv project, `playground/pyproject.toml` with
    `requires-python = ">=3.12,<3.14"`, run with `uv run --project playground --python 3.13 ...`.
  - The helper is imported from the repo path (put the repo root on `sys.path` in `app.py` and
    `worker.py`), not installed.
- **The daemon:**
  - It runs under launchd, so `PATH` is minimal; `_ffmpeg_bin` finds ffmpeg next to the helper.
  - Restart with `launchctl kickstart -k gui/$(id -u)/<label>`, only when idle.
- **Ports:**
  - The daemon owns 9988, and its workers start at 8088.
  - The playground uses 7870 for the app and 18100+ for its workers.
  - Your earlier synthetic-asset server used 8099. Use 18099 for test assets now.
- **Devices:**
  - **TestDevice = AirScreen `192.168.50.52`** (`TestDevice[Cast]`, model `AirScreen`, uuid `af1732f44e124f4f9eec3ee0875b476b`, receiver 1.47). The test device from 2026-11-06 on. The Pixel (`192.168.50.177`) is no longer used for evidence.
  - Quest = `192.168.50.62` (DLNA; often off, so say so if it is).
- **Test sources:**
  - BBB `https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8`.
  - The synthetic AV1 fMP4 (your ffmpeg command; keep it as `playground/assets/make_av1.sh`, with output
    gitignored).
  - YouTube live/VOD and Dailymotion as in Phase 6.

## 2. Corrections to the plan

- **C-a. `SLC_HOME` is not one line.** `~/.streaming-lan-cast` is built in five places:
  - `config/__init__.py:42`;
  - `core/lifecycle.py:105` and `:164`;
  - `config/models.py:60`, `:64` and `:69`;
  - `config/loader.py:54`.

  Fix: add one function, `config.paths.slc_home()`, which returns `os.environ.get("SLC_HOME")` or
  `~/.streaming-lan-cast`. Route all five through it (`config/__init__.py` keeps its module constants,
  computed from it). It's read at import time, so the worker must set `SLC_HOME` **before** importing
  anything from `helper.streaming_lan_cast`.
- **C-b. The test suite and `SLC_HOME`.** Set `SLC_HOME` (and `TMPDIR`) to a temp dir for the whole
  suite: a `tests/__init__.py` or a shared base. Then prove nothing under the real home or the real temp
  files changes during a full run (§5).
- **C-c. Shaka version in the harness.** Pin an exact version from cdnjs (e.g. `shaka-player@4.x.y`,
  at least two weeks old). Show it in the harness UI as "harness Shaka X; device CAF bundles its own".

## 3. Gates

### Gate 1: P0 + P1 (isolation, core, worker, REST). Stop here for review.
Build:
- C-a and C-b.
- Plan §3.1 `core.py`, §3.2 `worker.py` (Cast + headless; DLNA and raw modes wait for Gate 3), §3.3 REST
  (all endpoints except `/api/harness/*`), §3.8 results store, §4 safety.

Prove:
1. Tests, including:
   - spec validation;
   - busy-device refusal (mocked `/status`: busy → 409, forced → allowed and noted);
   - `wait` on a synthetic events.jsonl (≥10 s advance; stalled; failed; timeout; a resume jump not
     counted);
   - the worker drift guard (worker calls `cast_session` and `run_player_session`);
   - redaction (no headers in `runs.jsonl`; `spec.json` is 0600);
   - `SLC_HOME` isolation.
2. **curl only** (no Bruno yet), with the commands and outputs in the summary:
   - `GET /api/devices` lists TestDevice.
   - BBB to TestDevice: `POST /api/runs`, then `POST /api/runs/{id}/wait {until: playing, min_advance: 10}`
     returns `playing`, then stop. Copy the run's cast.log to `pg_g1_bbb_testdevice.log`.
   - BBB headless: `local_url` is printed and serves the playlist (curl the playlist and one segment).
3. **Isolation proof:**
   - Record mtimes of `~/.streaming-lan-cast/{logs/*,tuning.json,attempts.json}` and
     `$TMPDIR/streaming-lan-cast-*` before step 2.
   - Afterwards, only the daemon's own activity may differ. Paste the before/after lists.
4. While the playground ran, the daemon's `/status` stayed reachable, with `casting:false`, unless you
   pre-empted it on purpose and said so.

### Gate 2: P2 + P3 (Gradio UI, receiver harness). Stop here for review.
Build:
- Plan §3.4: all tabs.
- Plan §3.6, the harness:
  - `policy.js` mirrors `docs/receiver/index.html` 1.47: the LOAD interceptor at lines ~190–262 and the
    Shaka config at ~164–186;
  - `.mp4` / `.webm` go to a plain `<video src>`, as CAF does;
  - telemetry is POSTed in the receiver's shape;
  - profile emulation;
  - the version drift-guard test.

Prove:
1. Screenshots:
   - the UI with a run in progress, telemetry chart moving: `pg_g2_ui.png`;
   - the harness playing: `pg_g2_harness.png`.
2. Harness, headless BBB → `wait` returns `playing` (≥10 s advance) from **harness** telemetry. Log or
   events: `pg_g2_harness_bbb.log`.
3. Harness, `?emulate=airscreen` + synthetic AV1 → fails with the codec refusal, not `playing`.
   Without emulation the same source plays in Chrome, and both runs are shown.
4. The drift-guard test fails when the mirrored version is changed to something other than 1.47. Show
   that once, then revert.

### Gate 3: P4 + P5 (Bruno, DLNA/raw modes, first experiments). Final review.
Build:
- Plan §3.7, the Bruno collection.
- §3.2 DLNA runs, `raw_cast_load`, `raw_dlna`.
- Optional Playwright harness automation, with `channel="chrome"`.

P5 experiments (`playground/experiments/`, `x-` ids, pin only):
- `x-mp4-to-hls`: a progressive MP4 repackaged to HLS for AirScreen (Phase 7 gap G5).
- `x-sep-audio-mux`: a separate-audio live HLS muxed to single TS HLS for AirScreen (G1).

Prove:
1. Install `bru` (`npm i -g @usebruno/cli`).
2. `bru run playground/bruno/20-matrix --env lan --output .scratch/castlogs/pg_g3_matrix.json`, with
   assertions on outcome and t advance, covering on TestDevice:
   - BBB;
   - BBB resume at 180;
   - synthetic AV1 (transcode-h264, then height=480);
   - Dailymotion page.
3. The headless env runs the harness requests (`30-harness`) with Playwright, if built.
4. Quest DLNA cases if it's on; otherwise one line saying it was off, and no claims.
5. Experiments, each with a Bruno request and its log:
   - Plain progressive MP4 on TestDevice through `x-mp4-to-hls` → `playing`. Compare with file-proxy →
     shaka/905, the Phase 7 Q1 result reproduced.
   - The YouTube live official master through `x-sep-audio-mux` → `playing`. Compare with relay →
     `stalled` (Phase 6 case 7).
   - If an experiment doesn't play, report it as a finding with its evidence. That's still a useful
     result for Phase 7.
6. Write up for Phase 7: what each experiment showed, and what it would take to port (route,
   transform, output, traits).

## 4. Out of scope
- Any change to how the daemon or the extension cast, or to `strategies/`. Experiments live in the
  playground until Phase 7 ports them.
- An own Cast App ID ($5), and receiver changes on the device.
- Auth beyond localhost binding. Gradio `share=True` is forbidden.

## 5. Reviewer checklist (what I'll check at each gate)

- **Git:** `git diff --cached` is unchanged. The only helper changes are C-a/C-b (paths plus tests).
  `playground/results/` and any assets are gitignored.
- **Tests and pyflakes:** re-run them myself, and compare the count with the summary.
- **Isolation:** the before/after mtime lists are present, and the reviewer spot-checks
  `~/.streaming-lan-cast/attempts.json` for playground entries (there must be none).
- **Every cited log and Bruno JSON exists,** is verbatim, and shows `playing (receiver` (or harness
  `playing`) plus `t` advancing ≥10 s. The script or request that produced it still exists.
- **Code:**
  - the worker calls the real cli/orchestrator paths and has no copies;
  - `policy.js` matches receiver 1.47;
  - no secrets in `runs.jsonl`;
  - localhost binding only;
  - the worker's child processes are killed with a run.
- **The summary's claims match the evidence line for line.** Paraphrased log lines count as missing
  evidence.
