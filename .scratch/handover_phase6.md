# Handover: Phase 6, tuning on the real cast path (+ Phase 5 follow-ups)

Branch: `refactor/unified-media-engine` (local only; don't push, don't open PRs, don't create worktrees).
Date: 2026-11-04.

**Read first, in this order:**
1. This file.
2. [unified_source_strategy_plan.md](unified_source_strategy_plan.md): Phases 0–5 are DONE.
3. [live_tuning_options_plan.md](live_tuning_options_plan.md) §1–§6: the goal and UX for this phase
   (its §7 build order is superseded by this file).
4. [documenting-thoughts.md](documenting-thoughts.md) §13–§15 and
   [handover_phase5_corrections.md](handover_phase5_corrections.md) (the Round 3 follow-ups are part of
   this phase, see §3 below).
5. [handover_phase5.md](handover_phase5.md) §4–§5: devices, curl recipes, gotchas. **They all still apply.**

## 0. Rules (same as Phase 5, plus the evidence rule)

- Phases 0–5 are **staged**. Leave your work **unstaged**; don't commit or stage.
- Write `.scratch/handover_phase6_summary.md`:
  - changes file by file;
  - deletions;
  - test count before (205) and after;
  - behaviour changes, named;
  - open questions.
- Append dated findings to `documenting-thoughts.md` (§16+), marked [verified] or [hypothesis].
- **Evidence rule** (enforced in the Phase 5 review):
  - A cast counts as played only if its saved log has `playing (receiver` plus at least two telemetry
    lines with `t` increasing.
  - Wait for that before copying the log:
    `cp ~/.streaming-lan-cast/logs/cast.log .scratch/castlogs/p6_<case>.log`.
  - Paste excerpts verbatim (grep output).
  - `/status casting:true` only means the worker process is alive.
  - A case that doesn't play is a finding: write it up with its log.
- Check `/status` before restarting the daemon or test-casting; the owner may be casting.

## 1. Where tuning stands today

| Piece | State |
|---|---|
| `GET /options` | Registry `strategies.options(src, caps)` against the daemon's last Source for the page (`last_src` in `control/server.py`): applies/why, forceable, provides, params. Before the first cast of a page: device-only. |
| `POST /tune` | Validates the strategy with `accepts()` (refused unless `force`), rejects undeclared params, stops the cast, relaunches via `relaunch_current` -> `_handoff` (re-chooses from the kept Source; params go in the handoff payload). Resume: `start_at` from the player position; the drivers seek (`drivers/cast.py` ~188, `drivers/dlna.py` ~155). |
| Params read by strategies | proxied-hls `low_latency` (auto/on/off), stitched-mp4 `index` (sidx/none), transcode-h264 `height` (device/1080/720/480). |
| `GET/POST /saved`, `/saved/delete` | `core/tuning.py`, `~/.streaming-lan-cast/tuning.json`, key `site|device`. `_cast` applies a saved strategy/quality/params when the request says auto. |
| Popup drawer | `extension/popup.js` ~1220–1470: strategy select (non-forceable options disabled), reason line, params rendered from the schema, resume select, Re-cast, Save/Delete. |
| Session record | `core/session_record.py`, written by the worker (`engine._publish_session`): adapter (resolver), strategy, timeline, seek, duration, window_s, rendition, forced, pinned, source. |
| Attempts / outcomes | **Nothing.** No record of what was tried or how it went. |

**None of the drawer has been tested end to end on a device.** Phases 4–5 built and unit-tested the
API; nobody has clicked through it.

## 2. Phase 6: what to do

### 6.1 Attempts with evidence (the main piece)

Goal: every cast (first cast, re-cast, tuned cast) becomes an **attempt** with a result and the evidence
behind it, so the user can see "stitched-mp4 · sidx: playing, 31 MB served" versus "direct-url (forced):
failed, NO_MEDIA_PRESENT after 9 s".

1. **The worker records the outcome in the session record** (not a new temp file). Add fields:
   - `result`: `starting` | `playing` | `stalled` | `failed` | `stopped` | `unknown`;
   - `evidence`: a short human string;
   - `metrics`: `{"t": last position, "t_max", "stalls", "bytes_served", "first_play_s": seconds from
     LOAD to playing, "error": receiver/driver error}`.

   Sources of truth, all of which already exist:
   - **Cast:** `drivers/cast.py` monitor loop; receiver telemetry `self.slc.last` (state, t, buf,
     stalls, err) and `mc.status` (player_state, current_time, idle_reason).
   - **DLNA:** `drivers/dlna.py` `monitor()` (transport state, `position_info()`, the frozen-position
     WARNING), plus the proxy's served-bytes counters.
   - **Proxy:** `servers/hls_proxy.py` (segments served / upstream errors) and the stitch server's 30 s
     summary (`servers/hls_stitch.py` `_note`). Expose a cheap counter (bytes served, upstream errors)
     on the MediaSession or a module-level stats object the driver can read; don't parse logs.
   - **Strategy start failures:** `strategies.run` (declined / failed to start / forced).

   Classification (put the thresholds in one place, with comments):
   - `playing`: position advanced ≥10 s of media while state is playing.
   - `stalled`: playing/buffering but the position frozen ≥30 s, or buffering ≥45 s before first play.
   - `failed`: receiver error (e.g. Shaka 4032), DLNA error state, the worker exits before playing, or no
     strategy accepts.
   - `stopped`: `/stop` or the user stopped it on the TV after it was playing.
   - `unknown`: a blind strategy (`direct-url` on DLNA) with no position reports.

   Update the record when the result changes (throttled; at most every few seconds) and once at exit.
2. **The daemon keeps the attempt history.** When a cast ends or is replaced (spawn, `/stop`, `/tune`),
   append the final session record to `~/.streaming-lan-cast/attempts.json`:
   - key: the same `site|device` the saved combos use;
   - newest first; at most ~20 per key and ~200 total;
   - atomic write, owner-only permissions.

   An attempt holds: time, page URL (no signed media URLs), resolver, strategy, params, quality/rendition,
   forced, pinned, result, evidence, metrics. **Never store headers, cookies or signed query values**:
   reuse `utils._redact_url` for any URL you keep.
3. **`GET /attempts?url=&device=`** returns that list. `/status` also returns the live attempt's
   `result`/`evidence` (from the session record) so the popup can show it while it happens.
4. **Popup:** an "Attempts" list under the drawer (see live_tuning_options_plan.md §6 mock): ✓/✗/… icon,
   `strategy · params`, result, evidence. Localise the new strings (`extension/_locales/en|it`).
   Rebuild with `bash build/build-extension.sh`.

### 6.2 Saved combos, verified end to end

1. **Check the key.** `_cast` looks up `get_tuning_combo(url, dev_name or device or profile)` while the
   popup's Save posts its own device value. Make both use one function
   (`tuning_key(extract_site_domain(page_url), <device IP>)`), and test that a combo saved from the popup
   is found by `_cast`.
2. **A saved combo is pinned on the next cast** of that site to that device. Log
   `control: saved combo pinned for <site|device>: ...`. The session record carries `pinned_by: "saved"`.
3. **A saved combo that fails is reported, not silently dropped:** the attempt is recorded as failed, and
   the popup shows "saved combo failed: <evidence>", offering to delete it or try auto. Don't auto-delete.

### 6.3 `/tune` re-cast at position, verified

- Cast: `/tune` with `resume=position` on a VOD -> the receiver loads at the saved time (`start_at`). Check
  telemetry `t` near the old position.
- DLNA: the resume seek after Play (`drivers/dlna.py`; the missing `threading` import was fixed in
  Phase 1, but this path has never run on a device).
- Popup: show "Re-casting at mm:ss" during the switch.
- Params: a tuned param must change behaviour, and the evidence must show it. For example
  proxied-hls `low_latency=on` -> the LOAD URL has `ll=1`; transcode `height=480` -> session rendition
  `... -> H.264 480p`.

### 6.4 Source choice (alternates) in `/options` and `/tune`

- `/options` lists the kept Source's renditions and its `alternates`, e.g. YouTube live: "streamlink
  (muxed TS)" vs "official master (separate audio)".
- `POST /tune {"source": <index>}` casts that alternate: the daemon hands the alternate over as the Source.
- Today alternates are only tried automatically by the orchestrator after a failed start; this makes them
  selectable.
- Keep it simple: index into `[primary] + alternates`, labelled from `Source.describe()` and `resolver`.

### 6.5 Out of scope for Phase 6

- Capability toggles (overriding single caps from the popup).
- DIDL/MIME transport options.
- Cross-site combo suggestions.

## 3. Phase 5 follow-ups (do these first; they're small and affect what tuning can show)

### F1. Page URLs on Cast should resolve to HLS, not the TS pipe
Today a page URL with no media URL (any streamlink-supported site, e.g. Dailymotion) is classified
"page" -> GenericResolver returns [] -> the orchestrator's pipe Source -> `live-pipe` serves raw MPEG-TS
(`live.ts`). That's meant for DLNA TVs; the Cast receiver (Shaka) needs HLS/DASH. This predates Phase 5.
- In `resolvers/generic.py`: for a page URL, try `core/engine._resolve_hls_url(url, quality, hmap, caps)`
  (streamlink `--stream-url`, which applies the device height filter).
- If it yields an HLS URL, return `Source(protocol="hls", url=<it>, timeline from probe(guess=False))`,
  with the probed facts. proxied-hls then serves it on Cast. On DLNA without `hls_vod`, live-pipe still
  takes HLS (C3), so DLNA behaviour stays the same.
- If streamlink gives nothing, return [] as today (pipe fallback).
- Test: page URL + mocked `_resolve_hls_url` -> HLS Source; on Cast caps -> proxied-hls; on default DLNA
  caps -> live-pipe.
- Device: a Dailymotion video page on the Pixel must reach `playing` with telemetry.

### F2. Encrypted streams: stop with a clear message instead of looping
Vimeo (case5 in `.scratch/castlogs/`): streamlink ran repeatedly, each run ending with 0 KB and "Unable to
decrypt cipher SAMPLE-AES", while the receiver buffered at t=0 indefinitely.
- In the pipe server (`servers/live_pipe.py`, which logs "streamlink run N ended on its own after Ns, 0KB"):
  after 2 consecutive 0 KB runs, or when streamlink's stderr mentions `decrypt`, `DRM` or `SAMPLE-AES`,
  stop restarting.
- Write a fatal notice (`utils.write_cast_notice("This stream is DRM-protected and can't be cast",
  code=451, fatal=True)`). The popup's existing `perror` handling stops the cast and shows it.
- Record the attempt as `failed` with that evidence.
- Also check `media/probe.py`: an HLS with `METHOD=SAMPLE-AES` already sets `reason="drm"`. Make sure F1's
  streamlink-resolved HLS goes through the same check, so DRM is caught before casting where possible.

### F3. Quest verification (it was offline through all of Phase 5)
If the Quest (192.168.50.62, DLNA, 4XVR) is on, run and log:
- eporner AV1 -> stitched-mp4 with sidx, starts quickly, seek works;
- YouTube VOD -> remux-hls;
- a progressive .mp4 -> file-proxy;
- a `/tune` re-cast at position (6.3, DLNA).

If it's off, say so in the summary. Don't mark these verified.

## 4. Tests to add (hermetic: no network, no writes to real logs or `~/.streaming-lan-cast`)

- Outcome classifier: synthetic telemetry sequences -> playing / stalled / failed / stopped / unknown.
- Attempts store: append, bounds, redaction (no headers, no signed query values), keying.
- `/attempts` endpoint and the `result`/`evidence` fields in `/status`.
- Saved combo: the key round trip popup -> `_cast`; pinned on the next cast; failure reported.
- `/tune`: `source` index selects an alternate; params reach `StrategyContext.params`; resume `start_at`
  reaches the build args.
- F1 / F2 as listed above.
- Patch `TUNING_FILE` / the attempts path / `SESSION_FILE` to temp dirs in every test that touches them.

## 5. Device matrix for this phase

Pixel = AirScreen `192.168.50.177` (Cast). Quest = `192.168.50.62` (DLNA). Save each log under
`.scratch/castlogs/p6_*.log`.

| Case | Expect |
|---|---|
| BBB (Pixel), first cast | attempt `playing`, evidence includes position and MB served |
| BBB (Pixel), `/tune` proxied-hls `low_latency=on` | LOAD URL has `ll=1`; new attempt recorded; the old one is `stopped` |
| BBB (Pixel), `/tune` resume=position at about 3 min | telemetry `t` ≈ 180 s after the re-cast |
| eporner AV1 (Pixel; fresh signed URLs from the extension) | transcode-h264 `playing`; `/tune` transcode `height=480` -> rendition `-> H.264 480p` |
| eporner AV1 (Pixel), `/tune` proxied-hls **forced** | attempt `failed` (Shaka 4032), marked forced, evidence names the error |
| Save combo from the popup, then cast the same site again | log `saved combo pinned`; session `pinned_by: saved` |
| YouTube live (Pixel), `/tune source=1` (official master) | the alternate is cast; on AirScreen expect a stall at t=0 (no separate-audio support): attempt `stalled`/`failed` with evidence. That is the correct outcome to record |
| Dailymotion page (Pixel) | F1: HLS via streamlink -> proxied-hls, `playing` |
| Vimeo page (Pixel) | F2: stops with the DRM notice, attempt `failed`, no restart loop |
| Quest cases | F3, if reachable |

## 6. Acceptance

- `/attempts` shows real attempts with results that match the saved logs.
- The popup lists them.
- Saved combos pin, and their failures are reported.
- `/tune` resume and params are proven by evidence.
- F1–F2 done with tests and device logs; F3 done or explicitly not run.
- The full test suite passes (count recorded); `uvx pyflakes helper/streaming_lan_cast | grep -E "undefined|before assignment"` is empty.
- `git diff --cached` unchanged; all work unstaged.

## 7. Review checklist (what the owner will check)

- The outcome comes from structured signals (telemetry, counters, driver state), not from parsing log text.
- No new temp-file side channels: the session record carries live state; `attempts.json` is the one
  persistent history.
- No secrets in `attempts.json` or `tuning.json` (headers, cookies, signed query values).
- One function builds the `site|device` key, used by saved combos and attempts alike.
- Every popup control changes behaviour, and that change is shown in evidence.
- Log excerpts are verbatim; unplayed cases are reported as findings.
