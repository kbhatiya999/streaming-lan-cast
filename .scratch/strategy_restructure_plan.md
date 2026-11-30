# Phase 7 plan: restructure the strategies (input × transform × output)

Status: planned 2026-11-05. Starts after Phase 6 is approved. Background and the owner's questions are in
`.scratch/documenting-thoughts.md` §19. This replaces "Phase 7: live seek windows" in
`unified_source_strategy_plan.md`, which moves to Phase 8.

## 0. Goal and non-goals

**Goal.** Every cast is described, chosen and shown as one plan: **how we get the bytes → what we do to
them → what the device receives**. Each plan carries visible traits: block risk, CPU cost, startup, seek,
live. The flat 10-entry list goes away. The popup offers ~5 understandable methods, plus an output option.

**Non-goals:**
- No rewrite of the serving code. `servers/` (hls_proxy, hls_stitch, dash_server, transcode, file_vod,
  live_pipe) stays as it is.
- No new delivery techniques.
- No class hierarchy by device or by live/VOD (§2.6 explains why).
- No live seek windows (Phase 8).

## 1. Why: today's selection, measured

Snapshot of `strategies.select()` on 2026-11-05. ffmpeg is present; arrows show the fall-through order.

| Source | Pixel / AirScreen (cast) | Chromecast (cast) | Quest / 4XVR (dlna) | Generic DLNA TV |
|---|---|---|---|---|
| H.264 TS HLS VOD (BBB) | proxied-hls | proxied-hls | proxied-hls | live-pipe |
| AV1 fMP4 HLS VOD (eporner) | transcode-h264 → proxied-hls | proxied-hls | stitched-mp4 | stitched-mp4 → live-pipe |
| H.264 fMP4 HLS VOD | proxied-hls | proxied-hls | stitched-mp4 | stitched-mp4 → live-pipe |
| H.264 TS HLS live (Kick) | proxied-hls | proxied-hls | proxied-hls | live-pipe |
| HLS live, separate audio (YT official) | proxied-hls | proxied-hls | proxied-hls | live-pipe |
| DASH VOD mp4 A/V (YouTube) | dash-mpd → remux-hls | dash-mpd → remux-hls | remux-hls | remux-hls |
| Progressive MP4 | file-remux → file-proxy | file-remux → file-proxy | file-proxy | file-remux → file-proxy |
| Pipe live (streamlink only) | live-pipe | live-pipe | live-pipe | live-pipe |
| Pipe VOD (streamlink only) | spool | spool | spool | spool |

### Gaps this shows: each picks an output the device can't play

Each gap exists because the capability checks are scattered across 10 `accepts()` and nobody checks
the output as a whole.
- **G1. Separate audio on AirScreen.** proxied-hls is picked for separate-audio HLS on AirScreen, which
  has `hls_separate_audio=False`. That's Phase 6 case 7's stall at t=0.
- **G2. Unplayable codec as fallback.** proxied-hls is the fallback for AV1 on AirScreen, which can't
  decode AV1. stitched-mp4 is picked for AV1 on the generic DLNA TV without checking its codecs.
- **G3. HLS over DLNA.** remux-hls (HLS output) is picked on the generic DLNA TV, which has
  `hls_vod=False`.
- **G4. Pipe sources on Cast.** live-pipe (raw TS) and spool are picked on Cast, but Shaka plays only
  HLS/DASH. F1 covers page URLs; a `pipe` Source on Cast still lands here.

### Overlaps: the same input, different outputs
- dash-mpd / remux-hls
- live-pipe / spool
- file-proxy / file-remux
- proxied-hls / stitched-mp4 / live-pipe on an HLS source

### Misleading names and checks
- dash-mpd and remux-hls accept any DASH source but need YouTube's `extras["yt"]`; elsewhere they give
  up when they start.
- live-pipe does two jobs: streamlink-only streams, and HLS for renderers that can't play HLS.
- `drivers/dlna.py` hardcodes `session.strategy == "direct-url"` to mean "blind".

## 2. Target design

### 2.1 The three axes

```
INPUT (how we get bytes)       TRANSFORM (what we do)            OUTPUT (what the device receives)
  fetch    site's HLS/DASH/file   relay      pass through           hls      HLS playlist via our server
  streamlink  streamlink makes it repackage  new wrapper, same      dash     MPD via our server
  device   device fetches CDN                codec (remux/stitch/   file     one seekable file (ranges)
                                             manifest synthesis)    ts       one endless MPEG-TS stream
                                  reencode   new codec (H.264)      direct   the CDN URL itself
```

### 2.2 Routes: today's code, re-labelled

A **route** is one working cell of that grid. It keeps an existing `start()` body, moved as it is.

| Route id | Input → transform → output | Today | Source it takes |
|---|---|---|---|
| `relay-hls` | fetch → relay → hls | proxied-hls | HLS |
| `relay-file` | fetch → relay → file | file-proxy | progressive file |
| `repack-file` | fetch → repackage → file | stitched-mp4 | fMP4 HLS VOD |
| `repack-hls` | fetch → repackage → hls | file-remux; remux-hls | moov-at-end MP4; A/V pair |
| `repack-dash` | fetch → repackage → dash | dash-mpd | A/V pair, MP4 |
| `repack-ts` | fetch → repackage → ts | live-pipe on HLS | HLS (for renderers without HLS) |
| `reencode-dash` | fetch → reencode → dash | transcode-h264 | HLS VOD |
| `streamlink-ts` | streamlink → relay → ts | live-pipe on pipe | pipe live |
| `streamlink-file` | streamlink → repackage → file | spool | pipe VOD |
| `direct` | device → relay → direct | direct-url | HLS or file |

- `repack-hls` keeps two start bodies selected by source shape (file vs A/V pair). It's one route
  because the device gets the same thing.
- The A/V-pair routes must **accept** only when the Source carries the pair. Today they accept any DASH
  Source and then fail inside `start()` because `extras["yt"]` is missing. The Source must state the pair:
  `Rendition.audio_url` is already there.

### 2.3 Traits declared on each route (data, not code paths)

```python
@dataclass(frozen=True)
class Traits:
    input: str        # fetch | streamlink | device
    transform: str    # relay | repackage | reencode
    output: str       # hls | dash | file | ts | direct
    risk: str         # low | medium | high
    risk_why: str     # e.g. "the device fetches the CDN: IP-bound, Referer or cookie URLs fail"
    cost: str         # none | low | medium | high   (CPU on the Mac)
    startup: str      # fast | slow                (slow: ffmpeg warm-up, spool buffering)
    timelines: frozenset  # {"vod"}, {"live"}, {"vod","live"}
    observability: str    # FULL | BLIND           (replaces the "direct-url" string check in dlna.py)
```

| Route | Risk | Cost | Startup | Timelines | Seek |
|---|---|---|---|---|---|
| relay-hls | low | none | fast | vod, live | vod / window / none |
| relay-file | low | none | fast | vod | vod |
| repack-file | low | low | fast | vod | vod |
| repack-hls | low | medium (ffmpeg) | slow | vod | vod |
| repack-dash | low | none | fast | vod | vod |
| repack-ts | medium (streamlink) | low | fast | vod, live | none |
| reencode-dash | low | high | slow | vod | vod |
| streamlink-ts | medium (plugin breakage) | low | fast | live | none |
| streamlink-file | medium | low (disk) | slow | vod | vod once spooled |
| direct | **high** (CDN blocks) | none | fast | vod, live | device's own |

### 2.4 One function decides what the device can receive

`core/outputs.py`:

```python
def allowed_outputs(caps, src) -> Dict[str, str]:
    """{output: ""} if allowed, else {output: "why not"}: the only place transport and caps meet."""
```

| Output | Allowed on Cast when | Allowed on DLNA when |
|---|---|---|
| hls | `can_hls` | `hls_vod` (and `hls_fmp4` when the segments are fMP4) |
| dash | `can_dash` | `can_dash` |
| file | `file_fmp4` when the file is fMP4; else no (Shaka needs HLS/DASH)* | always |
| ts | never (Shaka can't play a raw TS stream) | always |
| direct | `direct_url` (pin only) | `direct_url` (pin only) |

\* Verify on the Pixel whether the receiver plays a progressive MP4 (file-proxy runs on Cast today). Put
the measured answer in the profile, not in code.

Two cross-cutting checks also live here and apply to every route, which closes G1 and G2:
- **Codec:** the output's video codec (the source's, or H.264 after reencode) must be in `caps.vcodecs`.
  An unknown codec passes with a warning, as today.
- **Separate audio:** an hls output of a separate-audio source needs `caps.hls_separate_audio`, or the
  route must mux the audio (`repack-hls`/`repack-ts` do; `relay-hls` doesn't).

### 2.5 The planner replaces list order

`strategies/planner.py`:

```python
def plan(src, caps, pin: Optional[Pin] = None) -> List[Candidate]:
    """Every route that accepts src, with an allowed output, ranked. Candidate = (route, ok, why, rank_why)."""
```

Each route's `accepts(src)` only checks the **source** (protocol, container, timeline, A/V pair). Device
checks come from `allowed_outputs`.

Ranking is deterministic and explained:
1. **Playable without reencode beats reencode.** reencode only appears when no other route is codec-legal.
2. **Lower cost** (none < low < medium < high).
3. **Lower risk.** `direct` stays out unless pinned.
4. **Seek for VOD:** routes whose `provides.seek == "vod"` come first for a VOD source.
5. **Output preference per transport:**
   - Cast: hls > dash.
   - DLNA: hls (when allowed) > file > ts.
   - This is a profile field with these defaults, so a device can override it.
6. Ties: the order in the table in §2.2.

`run()` keeps today's semantics: auto falls through the ranked list, and a pin runs alone (pinned means
pinned) and is logged FORCED when it doesn't fit. Each candidate logs its `rank_why`, which replaces
today's "declined" line, e.g. `relay-hls: ranked 1 (no CPU, low risk, seekable)`.

### 2.6 Why not a hierarchy

- **By device:** caps already describe devices. A tree per device would copy routes for every new TV.
- **By live/file/HLS:** live vs VOD is a timeline property (a trait plus `provides.seek`), not a branch.
  relay-hls serves both and would sit in two branches.
- **Composition covers both:** source shape decides input and accepts, caps decide the outputs, and the
  ranking decides the transform.

### 2.7 What the user sees: 5 methods plus an output

| Method (popup) | Routes | Badges |
|---|---|---|
| Relay (default) | relay-hls, relay-file | low risk · no CPU |
| Repackage | repack-file, repack-hls, repack-dash, repack-ts | low risk · low/medium CPU |
| Transcode | reencode-dash | high CPU · slow start |
| Via streamlink | streamlink-ts, streamlink-file, repack-ts | depends on streamlink |
| Direct | direct | **may be blocked** · pin only · no position on DLNA |

- **Output** is a second control: "auto" plus the outputs allowed for this method, source and device.
- A pin is `{method, output?}`. With only a method, the planner picks the best output within it.
- Params move to where they apply:
  - `low_latency` → relay with hls output, live.
  - `height` → transcode.
  - `index` → repackage with file output.
- The popup shows only applicable methods, with their badges. "Show all" reveals the rest with their
  reason.

## 3. Compatibility and migration

**Legacy ids.** A map in `strategies/legacy.py`:

| Old | New pin |
|---|---|
| proxied-hls | relay / hls |
| file-proxy | relay / file |
| stitched-mp4 | repackage / file |
| file-remux, remux-hls | repackage / hls |
| dash-mpd | repackage / dash |
| transcode-h264 | transcode / dash |
| live-pipe | streamlink / ts (pipe source) or repackage / ts (HLS source) |
| spool | streamlink / file |
| direct-url | direct |

Where old ids are accepted (log once per use that the id is deprecated):
- CLI `--strategy`;
- `/cast?strategy=` and `/tune {"strategy"}`;
- `tuning.json` saved combos, which are migrated on load and rewritten on the next save;
- `attempts.json`, which is shown through the map and not rewritten.

Other changes:
- **Session record and `/status`:** `strategy` becomes the route id. Add `method` and `output`. Update
  the popup's `formatStrategy` labels and the locales (en + it) in the same step.
- **`SLC_YT_REMUX` env:** replaced by pinning `repackage/hls`. Remove it in 7.6.
- **`dlna.py`:** blindness comes from `Traits.observability`, not from a strategy name.

## 4. Steps (each one is shippable on its own; the tests stay green after each)

**7.0 Golden snapshot.** Before touching code:
- Turn §1's matrix into `tests/test_strategy_golden.py` (fixtures for these 9 sources × 4 profiles, plus
  the Bravia and webOS profiles).
- Each later step updates the expectations **only** for the G1–G4 rows, with a comment naming the gap.

**7.1 Traits, with no behaviour change:**
- Add `Traits` to the 10 existing strategies.
- `/options` returns them.
- The popup shows badges and groups by method.
- Test: every strategy declares traits, and `/options` includes them.

**7.2 `allowed_outputs` plus the cross-cutting checks:**
- Each strategy declares its output.
- Move the transport and caps checks out of each `accepts()` into `core/outputs.py`.
- Add the codec check and the separate-audio check.
- Golden diffs allowed: G1, G2, G3. G4 changes in 7.5.

**7.3 Planner:**
- Rank by §2.5 instead of list order.
- Golden: unchanged apart from rows already updated.
- Test the `rank_why` text for 3 rows.

**7.4 Routes and methods:**
- Rename to route ids; add `strategies/legacy.py`.
- `/options` returns `methods[]` (each with routes, allowed outputs, badges, params).
- `/tune` and `/cast` take `{method, output}` or a legacy id.
- Migrate saved combos.
- Popup: method list, output control, "show all".
- Tests:
  - the legacy-id round trip through `/tune` and saved combos;
  - pin semantics unchanged;
  - an `{method}`-only pin picks the best output.

**7.5 Narrow and split:**
- A/V routes accept only with an A/V pair present. `repack-dash` and `repack-hls` read the pair from the
  Source, not from `extras["yt"]`.
- If moving YouTube's data into the Source is too large here, keep `extras["yt"]` but make `accepts`
  require it. Note that in the summary.
- Split live-pipe into `streamlink-ts` and `repack-ts` (same server).
- G4: on Cast, a pipe Source has no allowed output. The orchestrator then asks streamlink for an HLS URL
  (F1's `_resolve_hls_url`) and plans again; if that fails, a clear "this stream can't be cast to this
  device" notice.

**7.6 Cleanup:**
- Remove `SLC_YT_REMUX`.
- Update the strategy names in docs, `.agents/skills/streaming-lan-cast/SKILL.md`, the popup and the
  locales.
- pyflakes clean.

## 5. Tests (hermetic: no network, no real `~/.streaming-lan-cast` writes)

- Golden matrix (7.0), with expected changes only for G1–G4.
- `allowed_outputs` table tests per transport, plus fMP4, codec and separate-audio cases.
- Planner ranking: cost before risk, reencode last, VOD seek preference, profile output preference.
- Pins: a pinned route runs alone; a forced pin is logged; a method-only pin.
- Legacy ids: CLI, `/tune`, saved-combo migration, attempts display.
- `dlna.py` blindness from traits.
- The existing `test_strategies.py` and `test_tuning_options.py` keep passing (update ids through the map
  rather than deleting tests).

## 6. Device matrix at the end of the phase

Pixel = AirScreen `192.168.50.177` (Cast). Quest = `192.168.50.62` (DLNA). Same evidence rule as Phases 5
and 6: `playing (receiver` plus telemetry with `t` advancing ≥10 s, logs verbatim under
`.scratch/castlogs/p7_*.log`. Check `/status` before restarting the daemon.

| Case | Expect |
|---|---|
| BBB (Pixel) | relay-hls, playing, seek |
| BBB (Quest) | relay-hls, playing, seek |
| eporner AV1 (Pixel) | reencode-dash, playing; **no** relay-hls fallback after it (G2) |
| eporner AV1 (Quest) | repack-file (sidx), playing, seek |
| YouTube VOD (Pixel) | repack-dash, playing |
| YouTube VOD (Quest) | repack-hls, playing |
| YouTube live official master (Pixel) | not relay-hls (G1): repack-hls/ts muxes the audio, or the streamlink alternate; playing |
| Kick live (Pixel) | relay-hls, playing |
| Progressive MP4 (Quest) | relay-file, seek |
| Popup | method list with badges; output control lists only allowed outputs; "show all" gives reasons; a saved legacy combo still pins |

## 7. Acceptance

- The golden matrix passes. Its only changes from §1 are G1–G4, each with a comment.
- No `accepts()` mentions `transport`, `hls_vod`, `can_hls`, `can_dash` or `vcodecs`; those live in
  `core/outputs.py`.
- `/options` returns methods, routes, traits and allowed outputs. The popup shows them, with a screenshot
  as `.scratch/castlogs/p7_popup.png`.
- Old strategy ids keep working everywhere (CLI, `/tune`, saved combos).
- The full suite passes (record the count). pyflakes `undefined|before assignment` is empty.
- The device matrix (§6) is logged. A case that doesn't play is reported as a finding, not marked passed.

## 8. Open questions (decided 2026-11-05)

- **Q1. Progressive MP4 on the Cast receiver.** Measured on AirScreen: a fast-start H.264/AAC MP4 via
  file-proxy fails at t=0 with `shaka/905` (attempt recorded 09:57). Decision: a profile flag
  `progressive_file` (AirScreen False), not a blanket "no file on Cast"; real Chromecast hardware is
  unmeasured. This adds gap **G5**: today a progressive MP4 on the Pixel picks file-remux → file-proxy, so
  the file-proxy fallback fails. With the flag, the file goes through `repack-hls` on AirScreen.
- **Q2. Should "Via streamlink" be a method or only an input detail?** Decided: a method.
- **Q3. Should YouTube's A/V pair move into the Source in 7.5,** or stay in `extras["yt"]` with a stricter
  `accepts`? Decided: the stricter `accepts` in 7.5; move it into the Source in Phase 8.
