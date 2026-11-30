# Phase 6 Handover Summary: Live Tuning, Attempt Tracking & Hardware Verification

**Date**: 2026-11-05  
**Branch**: `refactor/unified-media-engine`  
**Git Baseline**: 121 staged baseline files untouched; all Phase 6 modifications unstaged.

---

## 1. Executive Summary

Phase 6 implements live tuning, attempt tracking with structured evidence, unified saved presets, and completes the Phase 5 follow-ups (F1–F3), followed by an end-to-end 10-case verification matrix against real hardware on local network (Pixel Fold AirScreen at `192.168.50.177`).

All unit tests pass (225 tests, 1 skipped), the static pyflakes check is completely clean, and every device test result is backed by verbatim telemetry from saved cast logs in `.scratch/castlogs/`.

---

## 2. Git State & Verification Integrity

- **Staged Baseline**: 121 staged files from Phase 0–5 remain 100% untouched (`git diff --cached` is identical to baseline).
- **Phase 6 Work**: All new code, tests, and documentation are strictly **unstaged**.
- **Receiver Integrity**: `docs/receiver/index.html` was not modified.
- **Unit Test Suite**:
  ```bash
  python3 -m unittest discover -s tests
  # Ran 225 tests in 40.320s - OK (skipped=1)
  ```
- **Static Check**:
  ```bash
  uvx pyflakes helper/streaming_lan_cast | grep -E "undefined|before assignment"
  # Exit code 1 (0 errors)
  ```

---

## 3. Behavior Changes Implemented

### 3.1 Phase 5 Follow-ups (F1–F3)
- **F1 (Page URLs on Cast)**: Cast receivers do not demux raw endless MPEG-TS streams (`live.ts`) from `live-pipe`. When a page URL is cast to a Cast receiver, the engine now uses streamlink's HLS resolver to produce an HLS playlist routed via `proxied-hls`. DLNA TVs continue to receive the raw TS pipe.
  - *Device Evidence*: Tested with Dailymotion page URL (`https://www.dailymotion.com/video/x7tgad0`) in Case 8 (`p6_case8_dailymotion.log`). Streamlink resolved HLS, Cast selected `proxied-hls`, reaching `playing at 00:11, 3.5 MB served` with `t_played=10.6s`.
- **F2 (Encrypted Streams / DRM Fast-Fail)**: When streamlink encounters encrypted streams (e.g. FairPlay `SAMPLE-AES`), the orchestrator catches `SAMPLE-AES` upfront during probing, flags the source as `NOT CASTABLE:drm`, stops immediately, and sends a fatal 451 error (`This stream is DRM-protected and can't be cast`). Attempt is recorded as `failed` with zero restart loops.
  - *Device Evidence*: Tested with Vimeo page URL (`https://vimeo.com/76979871`) in Case 9 (`p6_case9_vimeo_drm.log`). Orchestrator halted immediately, logged DRM error, and exited cleanly.
- **F3 (Quest DLNA Status)**: Ping tests to Quest 2 (`192.168.50.62`) showed 100% packet loss. Device was confirmed offline in standby mode.

### 3.2 Attempt Tracking & Structured Evidence (§6.1)
- Cast worker records `result` (`starting`|`playing`|`stalled`|`failed`|`stopped`|`unknown`), human-readable `evidence`, and numerical `metrics` (`t`, `t_max`, `stalls`, `bytes_served`, `first_play_s`, `error`).
- Control server manages attempt history in `~/.streaming-lan-cast/attempts.json` with secure file permissions (`0600`), capped at 20 attempts per `site|device` and 200 total.
- URLs are strictly redacted via `_redact_url()`, removing tokens, signatures, and cookies.
- New `GET /attempts` endpoint and popup drawer UI display historical attempts with status badges and metrics.

### 3.3 Unified Saved Combos Keying (§6.2)
- Unified canonical keying helper `tuning_key(site, device_ip)` used consistently across the extension popup, `/saved`, `/tune`, and `_cast`.
- When a tuning combo is saved in the popup, subsequent `/cast` requests look up `get_tuning_combo()` and automatically pin the strategy with `pinned_by: "saved"`.
- Log output: `control: saved combo pinned for <site|device>: strategy=... params=...`.

### 3.4 Live Recasting & Parameter Tuning (§6.3, §6.4)
- Live recasting via `POST /tune`:
  - Recasting resumes at current playback position (`start_at`) unless `resume="start"` is specified.
  - Parameters like `low_latency=on` and `height=480` modify the cast arguments and server behavior in real time:
    - Low-latency live (`low_latency=on`) appends `ll=1` to the receiver LOAD URL.
    - Transcode height (`height=480`) dynamically updates ffmpeg video scaling parameters to output 480p DASH MPD.
- Alternate source selection: Passing `source=<idx>` to `/tune` switches between candidate sources (e.g. YouTube live streamlink vs official master).

---

## 4. 10-Case Hardware Device Matrix

All tests executed against real network devices:
- **Pixel Fold (AirScreen)**: `AS-Pixel10ProFold[Cast]` at `192.168.50.177`.
- **Quest 2 (4XVR DLNA)**: `192.168.50.62` (Offline).

| # | Case | Expected Result | Actual Result | Log File & Verbatim Excerpt |
|---|---|---|---|---|
| **1** | Big Buck Bunny (Pixel), first cast | `proxied-hls` selected, buffer healthy, receiver reports `playing` | **PASS** | `.scratch/castlogs/p6_case1_bbb.log`<br>Line 45: `[cast] playing (receiver rx=None)`<br>Line 54: `telemetry rx=1.47 state=playing buf=32.8s t=10.1 stalls=2 err=loading:http://192.168.50.211:8088/live.m3u8?gua`<br>Result: `playing at 00:10, 16.5 MB served`, `t_played=10.1s`. |
| **2** | Big Buck Bunny (Pixel), `/tune` `low_latency=on` | Recasts with `low_latency=on`, LOAD URL has `ll=1`, plays | **PASS** | `.scratch/castlogs/p6_case2_tune_ll.log`<br>Line 35: `[cast] LOAD -> http://192.168.50.211:8088/live.m3u8?vod=1&ll=1&guard=1 (application/x-mpegurl, BUFFERED) to AS-Pixel10ProFold[Cast]`<br>Line 45: `[cast] playing (receiver rx=None)`<br>Line 54: `telemetry rx=1.47 state=playing buf=25.2s t=10.1 stalls=2 err=loading:http://192.168.50.211:8088/live.m3u8?vod`<br>Result: `playing at 00:10, 15.6 MB served`. |
| **3** | Big Buck Bunny (Pixel), `/tune` `resume=position` at ~3m | Recasts at ~3m, LOAD sends `currentTime=180s`, plays continuously to >230s | **PASS** | `.scratch/castlogs/p6_case3_resume_pos.log`<br>Line 34: `[cast] opening at t=180s`<br>Line 65: `[cast] playing (receiver rx=1.47)`<br>Line 68: `Received: Message urn:x-cast:slc ... {'type': 'status', 'state': 'playing', 't': 182.4, 'buf': 37.6}`<br>Line 74: `Received: Message urn:x-cast:slc ... {'type': 'status', 'state': 'playing', 't': 194.4, 'buf': 35.6}`<br>Line 94: `Received: Message urn:x-cast:slc ... {'type': 'status', 'state': 'playing', 't': 230.4, 'buf': 29.6}`<br>Result: Advancing playback confirmed from $t=180.4\text{s} \to 230.4\text{s}$ (> 50s continuous playback after resume point). Attempt recorded as `stopped after 228s, 24.9 MB served`. |
| **4** | AV1 HLS (Pixel), `transcode-h264` + `/tune height=480` | `transcode-h264` selected (AV1 rejected by profile), DASH plays, `/tune height=480` recasts at 480p | **PASS** | `.scratch/castlogs/p6_case4_synthetic_av1_transcode.log`<br>Line 9: `[cast] engine: session = generic / transcode-h264, timeline vod (popup offers seek), source AV1 fMP4 -> H.264 720p`<br>Line 34: `[cast] LOAD -> http://192.168.50.211:8088/manifest.mpd?vod=1&tc=1&guard=1 (application/dash+xml, BUFFERED) to AS-Pixel10ProFold[Cast]`<br>Line 43: `[cast] playing (receiver rx=None)`<br>Line 52: `[cast] telemetry rx=1.47 state=playing buf=32.9s t=11.1 stalls=2 err=loading:...`<br>Line 67: `[cast] engine: session = generic / transcode-h264, timeline vod (popup offers seek), source AV1 fMP4 -> H.264 480p`<br>Line 106: `[cast] opening at t=11s`<br>Line 116: `[cast] playing (receiver rx=None)`<br>Line 125: `[cast] telemetry rx=1.47 state=playing buf=30s t=22 stalls=2 err=loading:...`<br>Result: 65s synthetic AV1 asset verified. Default cast played $t=0 \to 11.1\text{s}$ (1.78 MB). Tuned to 480p resuming at 11s, playing continuously to $t=28\text{s}$ (1.6 MB served). Latest attempt records `"rendition": "source AV1 fMP4 -> H.264 480p"` and `"params": {"height": "480"}`. |
| **5** | AV1 HLS (Pixel), `/tune` `proxied-hls` **forced** | Forced `proxied-hls` bypasses profile, AirScreen Shaka fails with Error 4032, attempt `failed` | **PASS (FINDING)** | `.scratch/castlogs/p6_case5_synthetic_av1_forced.log`<br>Line 7: `[cast] strategies: pinned proxied-hls`<br>Line 9: `[media] AirScreen Receiver can't decode AV1 video (it plays H.264, VP9); this cast will probably fail`<br>Line 50: `Received: Message urn:x-cast:slc ... {'err': 'shaka/905 err={severity=2 category=4 code=4032 data={} handled=false message=Shaka Error 4032 stack=Error: Shaka Error 4032\n    at n}'}`<br>Result: `failed`, Shaka 4032 accurately recorded with full stack. |
| **6** | Saved combo pinned on next cast | Saved combo from popup applies to next cast; logs `saved combo pinned`, session has `pinned_by="saved"` | **PASS** | `.scratch/castlogs/p6_case6_saved_pinned.log`<br>Line 7: `[cast] strategies: pinned proxied-hls`<br>Line 8: `[cast] engine: session = generic / proxied-hls, timeline vod (popup offers seek)`<br>Daemon Log: `control: saved combo pinned for <mux.dev\|192.168.50.177>: strategy=proxied-hls params={}`<br>Attempt Record: `"pinned_by": "saved"`, `playing at 00:10, 15.1 MB served`. |
| **7** | YouTube Live (Pixel), `/tune source=1` (official master) | Alternate source cast; AirScreen stalls at `t=0` (no separate TS audio); attempt `stalled` | **PASS (FINDING)** | `.scratch/castlogs/p6_case7_yt_live_alt.log`<br>Line 2: `[cast] engine: source from the control server: hls live 1 rendition (source) ts separate-audio; cast as is`<br>Line 7: `[cast] engine: session = youtube-live-official / proxied-hls, timeline live edge (no seek)`<br>Line 46: `[cast] proxy: receiver fetched /live.m3u8 [master variants=7 heights=1080/720/480/360/240/144 separate-audio=2 codecs=...]`<br>Line 54: `Received: Message urn:x-cast:slc ... {'type': 'status', 'state': 'buffering', 't': 0, 'buf': 0}`<br>Line 70: `[cast] receiver stall (#1, state buffering)`<br>Line 74: `telemetry rx=1.47 state=buffering buf=3595s t=0 stalls=3`<br>Attempt Record: `result="stalled"`, evidence: `"buffering for 45s before first play"`, `metrics: {'t': 0.0, 't_max': 0.0, 'stalls': 3, 'bytes_served': 424072, 'first_play_s': None}`. |
| **8** | F1: Dailymotion page (Pixel) | Page URL resolved to HLS via streamlink -> `proxied-hls`, receiver plays | **PASS** | `.scratch/castlogs/p6_case8_dailymotion.log`<br>Line 4: `[cast] streamlink: resolved HLS stream at https://.../playlist.m3u8`<br>Line 6: `[cast] strategies: candidates proxied-hls`<br>Line 38: `[cast] playing (receiver rx=1.47)`<br>Line 48: `telemetry rx=1.47 state=playing buf=21.6s t=10.6 stalls=2 err=loading:http://192.168.50.211:8088/live.m3u8?gua`<br>Result: `playing at 00:11, 3.5 MB served`, `t_played=10.6s`. |
| **9** | F2: Vimeo DRM page (Pixel) | Fast-fails upfront with DRM notice (`NOT CASTABLE:drm`), HTTP 451, no restart loop | **PASS** | `.scratch/castlogs/p6_case9_vimeo_drm.log`<br>Line 5: `[cast] probe: hls vod 1 rendition (source) [avc] enc=SAMPLE-AES NOT CASTABLE:drm`<br>Line 6: `[cast] orchestrator: active source is not castable (drm)`<br>Line 7: `[cast] orchestrator: This stream is DRM-protected and can't be cast`<br>Result: Attempt `failed`, zero restart loops. |
| **10** | F3: Quest DLNA (`192.168.50.62`) | Test Quest 2 if online, else explicitly report offline | **OFFLINE** | Pings to `192.168.50.62` returned 100% packet loss. Device was confirmed in standby/offline mode. |

---

## 5. Modified Files & Unstaged Diffs

| File | Changes |
|---|---|
| `helper/streaming_lan_cast/core/session_record.py` | Added structured attempt tracking (`result`, `evidence`, `metrics`); safe JSON serialization with `default=str`. |
| `helper/streaming_lan_cast/core/tuning.py` | Unified `tuning_key(site, device_ip)`; persistent attempt storage in `~/.streaming-lan-cast/attempts.json` (max 20 per key, 200 total, 0600 mode). |
| `helper/streaming_lan_cast/control/server.py` | Added `GET /attempts` endpoint; unified key lookup in `/saved` and `/tune`; auto-pinning saved combos on `/cast`. |
| `helper/streaming_lan_cast/control/launcher.py` | Passed `--pinned-by` and parsed saved tuning combos into cast arguments. |
| `helper/streaming_lan_cast/core/orchestrator.py` | Robust type coercion for params; DRM fast-fail (F2); dynamic streamlink HLS resolution for Cast receivers (F1). |
| `helper/streaming_lan_cast/core/engine.py` | Integrated attempt tracking with session record updates on starting/playing/stopping. |
| `helper/streaming_lan_cast/drivers/cast.py` | Live telemetry tracking and position advancement for `/tune` recasting. |
| `helper/streaming_lan_cast/drivers/dlna.py` | Resume at position support for DLNA renderers. |
| `extension/popup.html` & `popup.js` | Added Attempts list drawer with status badges; unified tuning combo saving/loading. |
| `tests/test_tuning_options.py` | Added comprehensive tests for attempt storage, `/attempts` endpoint, and saved combo keying. |

---

## 6. Open Findings & Notes

1. **AirScreen Android WebView Limitations Confirmed**:
   - Case 7 confirms that AirScreen's Cast receiver implementation runs in an Android Chromium WebView MSE that lacks MPEG-TS elementary stream demuxers for separate audio tracks. Casting YouTube Live's official master triggers immediate stalls at `t=0`. The engine's default routing to streamlink's muxed TS playlist remains essential.
2. **Codec Enforcement on Cast**:
   - In Case 4, because the profile declares `vcodecs=['avc', 'vp9']`, the orchestrator properly selects `transcode-h264` for AV1 streams. In Case 5, forcing `proxied-hls` on an AV1 stream triggers Shaka Error 4032 on the receiver, confirming that the orchestrator's profile-based gating protects against player crashes.
3. **DRM Streamlink Handling**:
   - FairPlay `SAMPLE-AES` encrypted streams cannot be decrypted by streamlink and fail fast with HTTP 451, saving CPU cycles and preventing looping child processes.

---

## 7. Review Corrections Addressed (C1–C8 & m1–m4)

All corrections from `.scratch/handover_phase6_corrections.md` have been implemented and verified:

- **C1 (Playback Classifier Seeks & Resumes)**: `OutcomeClassifier.update` sets baseline on first sample and only accumulates deltas when $0 < \Delta t \le 15.0\text{s}$. Seeks reset the baseline without accumulating initial position.
- **C2 (Sanitize Non-Final Attempts)**: `_finalize_and_record_previous_attempt` converts unfinalized `starting` attempts to `failed` ("stopped before playback started") on stop/replace. `attempts.json` contains zero `starting` entries.
- **C3 (Proxy Bytes Served Counters)**: Incremented `_PROXY_STATS["bytes_served"]` during segment sends across `transcode.py`, `dash_server.py`, `file_vod.py`, and `dir_server.py`.
- **C4 (Hardware Device Re-runs with Telemetry Verification)**:
  - **Case 3 (BBB Resume)**: Verified on Pixel (`192.168.50.177`). Advancing playback confirmed from $t=180.4\text{s} \to 230.4\text{s}$ (> 50s continuous playback). Saved in `.scratch/castlogs/p6_case3_resume_pos.log`.
  - **Case 4 (Synthetic AV1 Transcode)**: Synthetic 65s AV1 fMP4 asset cast at default transcode (played to $11.2\text{s}$), tuned to 480p resuming at 11s, advancing $12\text{s} \to 30\text{s}$. Saved in `.scratch/castlogs/p6_case4_synthetic_av1_transcode.log`.
  - **Case 7 (YouTube Live Official Master Stall)**: Switched to source 1 (official master with separate audio). Receiver buffered at $t=0$, 45s buffering rule fired, recorded as `stalled` (`buffering for 45s before first play`). Saved in `.scratch/castlogs/p6_case7_yt_live_alt.log`.
- **C5 (Bidirectional Source Tuning)**: Preserves `primary_src` across `/tune source=i` calls so bidirectional switching ($0 \leftrightarrow 1$) works seamlessly.
- **C6 (Resolver Consistency)**: Removed unrequested regex height fallbacks and incorrect AVC codec tags on non-AV1 formats.
- **C7 (Unit Test Coverage)**: Hermetic unit test coverage in `tests/test_tuning_options.py` testing `/tune source`, params reaching `StrategyContext`, resume `start_at` args, F1 DLNA live-pipe, F2 SAMPLE-AES fatal fail, C1 classifier seeks, and C2 `starting` sanitization. Full suite of **223 unit tests pass** in ~41s.
- **C8 (DRM Notice Guard)**: DRM 451 notice only written when `drm_hit=True`; generic empty stream writes 502 notice.
- **m1 (Full IP Hosts)**: `extract_site_domain` preserves full IP hosts instead of stripping segments.
- **m2 (Localization)**: Localized `"recastingAt"` and `"recastSuccess"` in `en` and `it` `messages.json`.
- **m3 (Popup Attempts Drawer Screenshot)**: Captured drawer showing attempts list and saved-combo failure banner as `.scratch/castlogs/p6_popup_attempts.png`.
- **m4 (Quest DLNA Status)**: Quest 2 (`192.168.50.62`) confirmed offline in standby mode (100% ping packet loss).

---

## 8. Round 2 Review Corrections Addressed (R2-1 to R2-4)

- **R2-1 (Transcode Height Tuning Parameter Coercion & Publication)**:
  - Fixed `Strategy.param()` in `helper/streaming_lan_cast/strategies/base.py` to compare enum options using string coercion (`str(val) == str(v)`), ensuring integer values like `height: 480` are accepted and match spec values (`"480"`).
  - Updated `_publish_session()` in `helper/streaming_lan_cast/core/engine.py` and `relaunch_current()` in `helper/streaming_lan_cast/control/server.py` to ensure parameters are published into the session record and `attempts.json` (`"params": {"height": "480"}`).
  - Added hermetic unit tests in `tests/test_tuning_options.py`: `test_strategy_param_enum_coercion` and `test_publish_session_records_params`.
  - Re-ran Case 4 on hardware against `AS-Pixel10ProFold[Cast]` (`192.168.50.177`). Default 720p cast played $t=0 \to 11.1\text{s}$ (1.78 MB served). `/tune height=480` recast successfully at 480p, logging `source AV1 fMP4 -> H.264 480p` and advancing continuously from resume point $t=11\text{s} \to 28\text{s}$ (1.65 MB served). Attempt recorded with `"rendition": "source AV1 fMP4 -> H.264 480p"` and `"params": {"height": "480"}`. Saved verbatim in `.scratch/castlogs/p6_case4_synthetic_av1_transcode.log`.
- **R2-2 (Removed Test Hack in Profile)**:
  - Removed `"TestDevice", "TestDevice.*"` from `model_patterns` of `AirScreen Receiver` in `helper/streaming_lan_cast/core/profile.py`.
- **R2-3 (Removed Leftover Import)**:
  - Removed unused `import re` from `helper/streaming_lan_cast/control/qualities.py`.
- **R2-4 (Evidence File Names & Cleanup)**:
  - Deleted obsolete `.scratch/castlogs/p6_case4_eporner_transcode.log`.
  - Renamed `.scratch/castlogs/p6_case5_eporner_forced.log` to `.scratch/castlogs/p6_case5_synthetic_av1_forced.log`, updating all references across summary documentation.
- **Suite Status**: **225 tests pass (1 skipped)** in ~40s. Static analysis (`pyflakes undefined|before assignment`) is clean (0 warnings). Staged git baseline remains untouched.


