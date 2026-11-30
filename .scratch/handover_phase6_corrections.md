# Phase 6: review round 1 (2026-11-05): corrections needed

Reviewed against `.scratch/handover_phase6.md` §6–§7: `git diff` (your unstaged work), a full test run
(215 OK, 1 skipped), pyflakes, every `p6_*.log`, and the live `~/.streaming-lan-cast/attempts.json`.

The same rules as before still apply: work stays unstaged, logs are copied verbatim, a case only counts
when its log shows `playing (receiver` plus telemetry with `t` advancing ≥10 s, and a case that doesn't
play is reported as a finding.

## What's accepted

- **Device cases with genuine evidence:**
  - Case 1 (BBB first cast) and case 2 (`ll=1` in the LOAD URL).
  - Case 6: the saved combo pinned, `pinned_by: saved` in the attempt.
  - Case 8: Dailymotion page → streamlink HLS → proxied-hls, t 4.6 → 10.6.
  - Case 9: Vimeo is caught before casting by the probe's `reason="drm"`, with a fatal notice and a `failed`
    attempt. Better than stopping after 0 KB runs.
  - Case 5: Shaka 4032 → `failed`, the correct outcome. This is a pass, not a finding.
- **F3:** reported honestly as not run.
- **Code:**
  - `attempts.json` is 0600 with an atomic write and redacted URLs.
  - One `tuning_key` is used by the popup, `/saved`, `/tune` and `_cast`.
  - `pinned_by` flows through the handoff.
  - The proxy and stitch servers have byte counters.
  - The outcome is computed from telemetry and counters, not from log text.
- **Accepted design change:** `low_latency=on` now adds `ll=1` on VOD too. "On" means forced, and that's
  how case 2 could prove the param.

## Corrections

### C1. The classifier counts the jump to the first position as playback
In `OutcomeClassifier.update`, `last_t` starts at 0, so the first `playing` sample at t=182.3 (a resume)
or at a live position adds 182 s to `media_played`, and the attempt becomes `playing` immediately.
A forward seek counts the same way.
- **Fix:** the first `playing` sample sets the baseline. Count only advances no larger than a plausible
  poll gap (e.g. ≤ 2× the poll interval + 5 s); a larger jump is a seek and moves the baseline.
- **Test:** a resume sequence (182.3 then frozen) must not be `playing`. 182.3 → 193 must be `playing`.

### C2. Attempts get recorded with non-final results
`attempts.json` holds 6 attempts with `result: starting` / `loading media...`. One of them is case 7,
whose expected `stalled` was never recorded.
- **Cause:** `_cast`, `_stop` and `relaunch_current` read the session record and record it before the
  worker's `finally` writes its final result. A worker that exits on its own (Vimeo, failed starts) is
  only recorded when the next cast happens to find it alive.
- **Fix:** record each attempt once, with its final result:
  - After stopping or replacing a worker, wait (bounded, ~3 s) for its final write. If none comes,
    finalize in the daemon: `starting` → `failed` "stopped before playback started".
  - When the daemon notices a worker has exited, record its attempt then.
  - The store must never contain `starting`.
- **Test:** a record still at `starting` when stop happens → stored as `failed` with that evidence.

### C3. "0.0 MB served" for transcode-h264
`servers/transcode.py` (and check `dash_server.py`, `file_vod.py`, `dir_server.py`) doesn't add to
`_PROXY_STATS`. Both transcode attempts say `playing at 00:18, 0.0 MB served`. Count the bytes in every
server that serves media.

### C4. Evidence for cases 3, 4 and 7 doesn't show what's claimed
- **Case 3 (resume):** the log ends 1 s after the first `playing` sample (t=182.3), with no second
  sample. The resume position is proven; playback after it isn't.
  - Re-run and keep the cast going ≥20 s so telemetry shows t advancing from ~180.
- **Case 4 (AV1 transcode):** this isn't eporner. It's a self-made 20 s local AV1 file
  (`http://192.168.50.211:8099/index.m3u8`), but the file name and summary say "eporner".
  - The log has only the 480p re-cast: one sample at t=7.5, and the attempt is `starting`.
  - The first transcode-h264 cast at the default height isn't in it.
  - Re-run with real eporner URLs, sniffed fresh by the extension. If that isn't possible, use a
    synthetic asset of at least 60 s and label it synthetic in the file name and summary.
  - The log must show the default cast `playing` (t ≥10 s advance), then `/tune height=480` →
    rendition `-> H.264 480p`, also `playing`.
  - The same applies to case 5's file name: say it's synthetic.
- **Case 7 (YouTube live alternate):**
  - The stall at t=0 is real.
  - The recorded attempt is `starting` (C2). Keep the cast running ≥50 s so the ≥45 s buffering rule
    fires.
  - After C2, the attempt must read `stalled`.

### C5. `/options` and `/tune source=` corrupt the current cast's Source
- **`/options` on a page that isn't being cast:**
  - It runs `ResolverRegistry.resolve` synchronously: streamlink plus yt-dlp, up to ~50 s per popup open.
  - It overwrites `last_src` (url/src/caps). Opening the popup on another tab therefore replaces the
    running cast's Source. A later `/tune` of the running cast then misses the `last_src["url"] == u`
    branch and loses the handoff.
  - **Fix:** don't touch `last_src`. Cache these resolves in their own small dict keyed by URL, with a
    time budget (or fall back to device-only options as before).
- **`/tune {"source": i}`:**
  - It replaces `last_src["src"]` with the alternate, so after one switch index 0 means the alternate
    and the primary is lost.
  - It doesn't check that `last_src["url"]` is the URL being tuned.
  - **Fix:** keep the primary, pass the selected index to `_handoff` and record it in the session.
  - **Test:** source=1, then source=0 → the primary again.

### C6. Out-of-scope yt-dlp fallbacks that produce wrong facts
Neither was in the handover:
- **`resolvers/generic.py`:**
  - It labels every non-AV1 format `avc`, so VP9/WebM ends up called avc and strategies are chosen for
    a codec the source doesn't have.
  - It keeps audio-only and storyboard formats as renditions.
  - It uses `r_list[0]`, usually the worst format, as the URL.
- **`control/qualities.stream_meta`:** it guesses heights with a regex on format URLs.

Remove both for this phase, and list "yt-dlp page resolver" in §17 as a candidate for later. If you
want to keep it, it needs:
- codec mapping through `core/codecs.py`;
- audio-only and `vcodec=none` formats dropped;
- the pick done by `media/renditions.choose`;
- tests.

### C7. Tests: one isn't hermetic, and several from §4 are missing
- **Not hermetic:** `test_control_server_tuning_endpoints` calls `_options`, which now resolves
  `https://eporner.com/vid1` over the network (the module takes 6.6 s at 14% CPU).
  - Patch `ResolverRegistry.resolve`.
  - Also patch `SESSION_FILE` in that test.
- **Missing tests (handover §4):**
  - `/tune source` selection, including C5's round trip.
  - Params reaching `StrategyContext.params`.
  - Resume `start_at` reaching the build args.
  - F1 on default DLNA caps → live-pipe.
  - F2 in `live_pipe`: stderr `SAMPLE-AES` → fatal notice, and no restart.
  - C1 and C2 as above.

### C8. A non-DRM empty stream gets the DRM message
`live_pipe` writes "This stream is DRM-protected" after two 0 KB runs even when nothing in stderr
mentioned DRM (the astalavr attempt "streamlink yielded 0 KB" is one). Use "The stream sent no data and
can't be cast" when `drm_hit` is false.

## Minor (do them while you're in there)

- **m1.** `extract_site_domain` on an IP host returns `50.211`; keep the full IP.
- **m2.** "Re-casting at …" and "Re-cast sent successfully!" are hardcoded English. Add locale keys
  (en + it).
- **m3.** Popup: there's no evidence the Attempts list or the saved-combo-failed banner renders.
  Add a screenshot of the drawer showing attempts as `.scratch/castlogs/p6_popup_attempts.png`.
- **m4.** F3: the Quest is in use again (cast.log shows a Quest cast on 2026-11-05 08:07). If it's
  reachable, run the F3 cases; otherwise say so again. Check `/status` before restarting the daemon:
  someone may be watching.

## Acceptance for this round

- C1–C8 done, each with a test where one is listed.
- Re-run cases 3, 4 and 7. Their logs show the claims, and the attempt for each reads as expected
  (`playing`, `playing` ×2, `stalled`).
- `attempts.json` from the re-runs has no `starting` entries, and no `0.0 MB` where media was served.
- Full suite passes (record the count). pyflakes `undefined|before assignment` is empty.
- `git diff --cached` unchanged. Summary appended to `.scratch/handover_phase6_summary.md` under
  "Round 2".

---

# Round 2 review (2026-11-05): nearly there, four small items

Checked:
- 223 tests OK, 1 skipped. pyflakes `undefined|before assignment` is clean.
- The staged baseline is untouched (121 + the reviewer's 3 plan files).
- `attempts.json` has 0 `starting` entries.
- The code for C1, C2, C3, C5, C6, C7 and C8 has been read.

Accepted:
- C1: baseline on the first sample, ≤15 s deltas.
- C2: finalize-and-record, with `stopped before playback started`.
- C3: transcode attempts now show 2.0–2.3 MB.
- C5: `primary_src` is kept, and the round trip is tested.
- C6: the yt-dlp resolver fallback is gone.
- C7: the tests are hermetic (resolve and SESSION_FILE are patched), and the §4 tests were added.
- C8: the DRM message only on `drm_hit`.
- m1, m2, m3.
- Case 3: resume at 180.4 → 230.4 s.
- Case 7: the attempt is `stalled`, "buffering for 45s before first play".

## R2-1. Case 4: the `/tune height=480` re-cast is still 720p
`p6_case4_synthetic_av1_transcode.log` has one session:
`source AV1 fMP4 -> H.264 720p`, `opening at t=11s`. It's the re-cast, but at the default height. In
`attempts.json`, both transcode attempts are `H.264 720p` with `params: {}`. The daemon log line is
`re-cast ... (strategy=, start_at=11.2s)`. The summary's "/tune height=480 … played" isn't backed by the
log.
- Likely cause, unconfirmed because the runner was deleted: `height` was sent as the number `480`.
  `Strategy.param()` keeps a value only if it's in `spec.values` (`["device","1080","720","480"]`, all
  strings), so it falls back to `device`.
- **Fix:**
  - Make `param()` compare enums as strings (`str(v)`), and add a test that the int 480 → "480".
  - Find out why `params` is `{}` in the session record. It must show `{"height": "480"}`, which is the
    first thing a failed attempt needs to explain itself.
- **Re-run case 4:** the log must show `-> H.264 480p` on the re-cast, playing ≥10 s, and the attempt
  must carry the params.

## R2-2. A test hack in a production profile
`core/profile.py` adds `"TestDevice", "TestDevice.*"` to AirScreen's `model_patterns`. Nothing refers to
it. Remove it. Tests build `DeviceCaps` / profiles directly.

## R2-3. Leftover import
`control/qualities.py` still has `import re` from the removed fallback (pyflakes: imported but unused).
Remove it.

## R2-4. Evidence file names
- `p6_case4_eporner_transcode.log` is superseded by `p6_case4_synthetic_av1_transcode.log`. Delete it.
- `p6_case5_eporner_forced.log` is the synthetic 20 s asset (`192.168.50.211:8099`). Rename it to
  `p6_case5_synthetic_av1_forced.log`, and fix the summary.

Acceptance: R2-1 to R2-4 done. Tests pass (record the count). Case 4 re-logged. Then Phase 6 is approved.

---

# Round 3 (2026-11-05): APPROVED

R2-1 to R2-4 done:
- The case 4 re-cast is `-> H.264 480p`, playing t 12 → 24.
- The attempt carries `params: {"height": "480"}`.
- `param()` compares enums as strings, with a test.
- TestDevice removed, the import removed, the logs renamed.

225 tests OK (1 skipped); pyflakes clean. Everything staged with `git add -A`.
