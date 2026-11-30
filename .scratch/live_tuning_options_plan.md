# Live tuning: every option you can try while a cast is failing

Branch: `refactor/unified-media-engine`. Date: 2026-11-04.
Builds on [delivery_architecture_plan.md](delivery_architecture_plan.md) (layers, override rule) and
[sources_sites_strategies_plan.md](sources_sites_strategies_plan.md) (resolvers, Source types, strategies).
Replaces the flat "7 knobs" proposal (critique in section 8).

## 1. Goal

When a cast doesn't work on some site, you can try **every combination that could work**, change it
**during the cast**, see **what each attempt did**, and **keep** the one that works for that site and device.

Non-goals: guessing for you (that's auto-selection's job), and offering options that can't do anything.

## 2. Principles

1. **Options come from the layers, not a fixed list.** The helper knows the current cast's Sources,
   the device's capabilities and which strategies apply; the popup renders whatever it returns.
2. **Only meaningful choices are enabled.** A strategy that doesn't apply is shown greyed out *with the
   reason*. No dead combinations (e.g. header mode is hidden for `direct-url`: the renderer fetches, we send nothing).
3. **Force is always available.** Any greyed option can be forced, because capability data can be wrong
   (we believed 4XVR couldn't play AV1; it can). Forced choices are marked in the log and the history.
4. **Each strategy declares its own parameters.** New strategy or parameter in Python -> appears in the
   popup with no extension change.
5. **Pinned means pinned.** A tuned cast runs exactly the chosen combination: no automatic fallback, logged at start.
6. **Honest about switching.** DLNA can't swap a stream invisibly. A change = stop, re-push the new URL,
   seek back to the saved position (VOD). The popup says "re-casting at 12:34".
7. **Every attempt leaves evidence**: renderer state, requests and bytes served, position moving or not.

## 3. The options, by layer

| Layer | Option | Values (examples) | Applies when |
|---|---|---|---|
| 1 Resolver | resolver | `sniffed`, `streamlink`, `yt-dlp` | the site has more than one way to resolve (YouTube, Twitch, Kick; any page streamlink knows) |
| 2 Source | source | each resolved Source and alternate: "master (sniffed)", "index-f7 2160p AV1 fMP4", "2160p H.264 TS", "official master" vs "streamlink" for YouTube live | always (one entry when there's one) |
| 2 Source | rendition | variants of the chosen Source, labelled height + fps + **codec + segment type** | master playlists, DASH ladders |
| 3 Device | profile preset | registry profiles (`/profiles`) | always |
| 3 Device | capability toggles | `hls_ts`, `hls_fmp4`, `file_fmp4`, `direct_url`, codecs (`h264 hevc av1 vp9`, `aac opus eac3`) | always; changing one re-runs `applies()` |
| 4/5 Strategy | strategy | `auto`, then every strategy; non-applicable ones greyed with the reason | always |
| 5 Params | per strategy | see section 4 | that strategy is chosen |
| 6 Transport | DLNA metadata | `didl_vod` (seekable file), `didl_hls`, minimal | DLNA |
| 6 Transport | MIME | `video/mp4`, `video/mp2t`, `application/vnd.apple.mpegurl` | DLNA |
| 6 Transport | resume | `from saved position` / `from start` / `live edge` | VOD / live |

## 4. Strategy parameters (each strategy's schema)

| Strategy | Parameters |
|---|---|
| `direct-url` | url form: `media playlist` / `master` |
| `proxied-hls` | cache segments (4 / 8 / 16 / 32), read-ahead (0-6), low latency `ll` (on/off), header mode, playlist rewrite: `all variants` / `chosen variant only` |
| `stitched-mp4` | index: `sidx` / `none` / `mfra` (later), cache segments, read-ahead, header mode |
| `dash-mpd` | codec preference (`av1` / `vp9` / `h264`), header mode |
| `remux-hls` | audio: `copy` / `aac stereo`; video: `copy`; segment length |
| `transcode-h264` | encoder (`videotoolbox` / `x264`), max height, bitrate |
| `live-pipe` | tool (`streamlink` / `ffmpeg`), streamlink options (e.g. low latency) |
| `spool` | none (last resort) |

**Header mode** (any proxied strategy):
- `browser` (default): replays the browser's Referer, Origin, UA and cookies, with `Sec-Fetch-Site` computed as the browser would. This is what fixed eporner.
- `minimal`: UA only.
- `none`.

Not options, deliberately:
- **Range slice size.** The renderer picks it (4XVR asks for 1 MiB). We control cache size and read-ahead, which are listed above.
- **"H.264 sibling" URL rewriting.** Picking another rendition or Source covers it, without site-specific URL hacks.

## 5. API

### `GET /options`
For the current cast, or for a page before casting (`?url=&device=`):

```json
{
  "cast_id": "c-42",
  "current": {"resolver": "sniffed", "source": "s1", "rendition": "2160p60-av1",
              "profile": "oculus-4xvr", "strategy": "stitched-mp4",
              "params": {"index": "sidx", "cache_segments": 8},
              "transport": {"didl": "vod", "mime": "video/mp4"}},
  "resolvers": [{"id": "sniffed"}, {"id": "streamlink", "available": false, "why": "no plugin for this site"}],
  "sources": [{"id": "s1", "label": "master (sniffed)", "kind": "hls", "vod": true,
               "renditions": [{"id": "2160p60-av1", "codec": "av1", "segments": "fmp4", "muxed": true}]},
              {"id": "s2", "label": "2160p H.264 (sniffed)", "kind": "hls", "segments": "ts"}],
  "caps": {"preset": "oculus-4xvr", "hls_ts": true, "hls_fmp4": false, "file_fmp4": true,
           "direct_url": true, "codecs": ["h264", "hevc", "av1", "aac"]},
  "strategies": [
    {"id": "stitched-mp4", "applies": true,
     "params": [{"id": "index", "type": "enum", "values": ["sidx", "none"], "default": "sidx"},
                {"id": "cache_segments", "type": "enum", "values": [4, 8, 16, 32], "default": 8}]},
    {"id": "proxied-hls", "applies": false, "why": "renderer can't play fMP4 HLS (hls_fmp4=false)", "forceable": true},
    {"id": "direct-url", "applies": false, "why": "fMP4 segments; source needs Referer", "forceable": true}
  ],
  "transport": {"didl": ["vod", "hls", "minimal"], "mime": ["video/mp4", "application/vnd.apple.mpegurl"]},
  "saved": {"key": "eporner.com|oculus-4xvr", "combo": null}
}
```

`applies`/`why` come from the same `applies()` the selector uses, so the popup and auto-selection never disagree.

### `POST /tune`
Body: the subset of `current` to change, plus `force: [ids]` and `resume: "position" | "start" | "live"`.

1. Validate against `/options` (unknown values are refused; non-applicable ones need `force`).
2. Record position (DLNA `GetPositionInfo` / Cast status).
3. Stop the old pipeline (DLNA `Stop`, ~400 ms drain), start the new one with the pinned combination.
4. Re-push, `Play`, then `Seek` to the saved position when resuming VOD.
5. Start the startup-window health check (delivery plan section 5) for *reporting*, not auto-advance.

Returns the new `cast_id`. `/quality` becomes `POST /tune {"rendition": ...}`; keep `/quality` as an alias.

### `GET /attempts?cast=`
History for this page and device, newest first:

```json
[{"combo": {"strategy": "stitched-mp4", "params": {"index": "sidx"}}, "forced": [],
  "result": "playing", "evidence": "position 00:00:00 -> 00:01:12; 31 MB served; 0 upstream errors"},
 {"combo": {"strategy": "stitched-mp4", "params": {"index": "none"}},
  "result": "stalled", "evidence": "PLAYING, position frozen at 0 for 120 s; renderer read 190 segments sequentially"},
 {"combo": {"strategy": "direct-url"}, "forced": ["direct-url"],
  "result": "failed", "evidence": "NO_MEDIA_PRESENT 9 s after Play, no Stop sent"}]
```

Results: `playing`, `stalled`, `failed`, `stopped by user`, `unknown` (blind strategy, no signal yet).

### `POST /saved` and `DELETE /saved`
Save or clear the combination for **site + device** (`eporner.com|oculus-4xvr`). Stored in the helper
(`~/.streaming-lan-cast/tuning.json`), so the CLI and every browser use it. On the next cast of that
site to that device, the saved combination is pinned and the log says so. A saved combo that later fails
is reported in the popup ("saved combo failed: …") rather than silently dropped.

## 6. Popup

Casting view, collapsed by default:

```
Casting to Oculus Quest2_4XVR        stitched-mp4 · AV1 2160p · sidx
▾ Try another way
  Source      [ master (sniffed)                ▾ ]
  Rendition   [ 2160p60 AV1 fMP4                ▾ ]
  Strategy    [ stitched-mp4                    ▾ ]   proxied-hls (greyed: renderer can't play fMP4 HLS) [force]
    index     [ sidx ▾ ]   cache [ 8 ▾ ]
  Device      [ Oculus Quest 2 (4XVR) ▾ ]  [caps…]
  Transport   [ seekable file ▾ ]  [ video/mp4 ▾ ]
  [ Re-cast at 12:34 ]   [ Save for eporner.com on this device ]

  Attempts
  ✓ stitched-mp4 · sidx        playing, 31 MB served
  ✗ stitched-mp4 · no index    stalled, read 190 segments, position 0
  ✗ direct-url (forced)        NO_MEDIA_PRESENT after 9 s
```

- All controls are generated from `/options` (enum -> select, bool -> toggle).
- The same panel appears before casting ("Advanced") using `/options?url=&device=`.
- Live log viewer (already in the extension) stays; attempts are the summary, the log is the detail.

## 7. Build order

Each step ends with a headset test.

1. **`/tune` as "re-cast with overrides"** on today's code. Generalize `relaunch_current` (already used by
   `/quality`) to take `profile`, `strategy`, `force_hls` (launcher flags exist) plus position resume.
   Popup: the existing profile and strategy selectors call `/tune` while casting.
2. **Strategy parameter schemas.** Each strategy (starting with `stitched-mp4`, `proxied-hls`) declares
   params; they flow through as one `--tune` JSON argument instead of new CLI flags each time.
3. **`/options`** built from `applies()` + profile + resolved Sources; replaces the hard-coded `/strategies` list.
   Popup renders from it.
4. **Attempts + evidence**: record each combo's outcome from the health signals (renderer state, served
   bytes, position). `/attempts` + popup list.
5. **Source and resolver choice** in `/options` once resolvers return Sources (sources plan, step 2).
6. **Capability toggles and force.**
7. **Saved combos per site + device.**
8. Transport options (DIDL, MIME).

## 8. Why not the flat 7-knob panel

| Proposal | Problem | Here |
|---|---|---|
| 7 independent dropdowns | most combinations are meaningless (headers with direct handoff, slice size with direct, stitched for TS) | options generated per layer; inapplicable ones greyed with a reason, forceable |
| "Swap to H.264 sibling" | reintroduces the deleted `_h264_sibling` URL rewrite | choose a rendition / Source |
| "Range slice size" | the renderer chooses slice size, not us | cache segments and read-ahead |
| "Hot-swap without disconnecting" | impossible over DLNA | re-cast and seek to saved position, stated in the UI |
| "Remember for domain" | right combo depends on the device too | saved per site + device |
| Profile dropdown only | too coarse to test one capability | preset + capability toggles |
| Plumbed via `build_cast_args` flags | every option becomes a new flag through four files | one tuning JSON; strategies own their params |
| Missing | source/alternate choice, resolver choice, header mode, DIDL/MIME, stitched index, live `ll` / start | all in section 3-4 |

## 9. Open questions

- Should forced, failed attempts be kept across helper restarts (useful evidence for profiles) or only per session?
- Should a saved combo be suggested for other sites on the same CDN (e.g. eporner mirrors), or only exact site matches?
- When the YouTube refresh hooks exist, does `/tune` re-resolve (fresh URLs) or reuse the current Source?
