# Plan: one Source through the whole pipeline

Branch: `refactor/unified-media-engine`. Date: 2026-11-04.
Evidence and reasoning: [documenting-thoughts.md](documenting-thoughts.md) (sections 2, 6, 7, 8).
Supersedes the build orders in [sources_sites_strategies_plan.md](sources_sites_strategies_plan.md) §7
and [live_tuning_options_plan.md](live_tuning_options_plan.md) §7; their goals stand.

## 1. The problem in one sentence

No single object carries the media facts through the pipeline, so every stage (popup list, control
layer, worker, adapters, `/options`, `/status`) re-derives them its own way, and they disagree.

## 2. Target design

```
page + sniffed URLs
      │
      ▼
RESOLVER (site)        youtube / twitch / kick / generic. Only finds media. Output: Source.
      │
      ▼
PROBE (generic)        URLs -> Source with renditions, timeline, codecs. One fetcher (FetchClient).
      │                Resolved once, in the daemon; the popup's quality list reads it.
      ▼
RENDITION CHOICE       Source + DeviceCaps + user pick -> Rendition (+ reasons). One module.
      │
      ▼
STRATEGY REGISTRY      each strategy: accepts(source, rendition, caps) -> (ok, why).
      │                Selector and /options both call it. Ordered list, pinned on override.
      ▼
STRATEGY.run           serves the rendition; declares what it provides (seek, quality switch).
      │
      ▼
SESSION RECORD         session.json: strategy, rendition, seek kind, live window, params applied.
      │                /status and the popup read it. Replaces the temp marker files.
      ▼
DRIVER                 DLNA / Cast (unchanged contract: URL + mime + metadata + seekable).
```

### 2.1 Source model (`core/source.py`, rewritten)

```python
@dataclass
class Rendition:
    url: str                    # media playlist / file / representation URL
    height: int = 0
    fps: float = 0
    bandwidth: int = 0
    vcodec: str = ""            # "avc" | "hevc" | "av1" | "vp9" | "" (unknown)
    acodec: str = ""            # "aac" | "opus" | "eac3" | ""
    container: str = ""         # "ts" | "fmp4" | "mp4" | "webm"
    audio: str = "muxed"        # "muxed" | "separate" (+ audio_url)
    audio_url: str = ""
    index_ranges: dict = None   # DASH/YouTube byte ranges
    label: str = ""             # "720p60 AV1 fMP4" for the popup

@dataclass
class Timeline:
    kind: str = "vod"           # "vod" | "live" | "event"
    duration: float = 0
    window_s: float = 0         # live/event: how far back it can seek (0 = edge only)
    low_latency: bool = False

@dataclass
class Source:
    protocol: str               # "hls" | "dash" | "file" | "pipe"
    url: str                    # master / mpd / file / page
    renditions: list[Rendition]
    timeline: Timeline
    auth: Auth                  # headers, ip_bound, expires_at
    resolver: str = "generic"
    title: str = ""
    alternates: list["Source"] = ()
    refresh: Callable | None = None      # site hook: fresh signed URLs
    downloader: Callable | None = None   # site hook: fast full download
    pipe_cmd: list[str] = ()             # protocol == "pipe" only
```

- **Flat, not a hierarchy.** Protocol says how it's addressed; everything that cuts across protocols
  (container, codecs, timeline) is a field. A single file is a Source with one Rendition.
- JSON-serialisable (minus the hooks, which the worker rebuilds from `resolver` + page URL).

### 2.2 Device caps (`core/profile.py`, `core/session.py`)

Rename transport-specific flags to what they mean, valid for any transport:

| Today | New |
|---|---|
| `dlna_hls_fmp4` | `hls_fmp4` |
| `dlna_direct_hls` | `direct_url` |
| `can_dlna_hls_vod` | `hls_vod` |
| `supports_demuxed_ts` | `hls_separate_audio` |
| `supported_codecs` | `vcodecs`, `acodecs` |
| (new) | `live_low_latency` (AirScreen: False) |
| `max_height` | unchanged |

The popup's profile override becomes per device (it's global today).

### 2.3 Strategy contract (`strategies/base.py`)

```python
class Strategy:
    id: str
    observability: ObservabilityLevel
    params: list[ParamSpec] = []

    def accepts(self, src: Source, r: Rendition, caps: DeviceCaps) -> tuple[bool, str]: ...
    def provides(self, src: Source, r: Rendition) -> Provides: ...   # seek: none|vod|window, quality_switch: inplace|recast, pause
    def start(self, src, r, caps, params, ctx) -> Endpoint: ...      # URL, mime, DIDL, httpd, cleanups
```

- `accepts` lives next to the serving code, so rules and behaviour change together.
- The selector is a loop over the registry in preference order; `/options` calls the same `accepts`.
- A pinned strategy that doesn't accept: refused unless forced; forced runs are logged as such.
- A strategy that isn't implemented yet **isn't in the registry**, so the popup can't offer it.

### 2.4 Who declares what

| Declares | What | Where |
|---|---|---|
| Resolver (site) | page -> Source; `refresh`, `downloader`, `alternates` | `resolvers/<site>.py` |
| Probe (generic) | renditions, codecs, container, timeline, window | `media/probe.py` |
| Device profile | caps (table 2.2) | `core/profile.py` |
| Strategy | `accepts`, `provides`, `params` | `strategies/<id>.py` |
| Rendition choice (generic) | which rendition, and why others were skipped | `media/renditions.py` |
| Session record | what is actually running | `core/session_record.py` |

A site override replaces one hook or adds alternates. It never copies serving code.

### 2.5 Module layout after migration

```
core/source.py           Source, Rendition, Timeline, Auth
core/profile.py          DeviceProfile, caps
core/session_record.py   session.json write/read (worker writes, daemon reads)
media/probe.py           URLs -> Source (from hls_proxy._resolve_sniffed_master, engine._classify_source,
                         transcode._hls_video_codec, qualities probes)
media/renditions.py      choose(source, caps, request) -> (rendition, notes)
strategies/base.py       contract + registry + selector loop
strategies/proxied_hls.py, stitched_mp4.py, direct_url.py, dash_mpd.py, remux_hls.py,
          file_proxy.py, file_remux.py, live_pipe.py, spool.py, transcode_h264.py
resolvers/               generic, youtube, twitch, kick (exist; become the real path)
servers/                 low-level HTTP servers the strategies use (hls_proxy.py split: probe code
                         leaves, serving stays)
core/orchestrator.py     resolve -> choose -> select -> start -> publish (replaces prepare_media_server)
adapters/                deleted at the end
```

## 3. Phases

Each step ends with: unit tests, then the cast matrix (§4). Each step **deletes** the code it replaces;
no step adds a parallel path that outlives it.

### Phase 0: stop the bleeding (small, independent, on today's code) — DONE 2026-11-04 (see documenting-thoughts §9)
Goal: the UI stops lying and the obvious failures get clear messages. No new architecture.

1. Quality probe uses `FetchClient` (retries, browser headers); drop the guessed sibling names
   (`/hls/v5/index.m3u8`). Fixes eporner "best available only".
2. Strategy overrides an adapter doesn't implement: WARNING in the log, and `/options` marks them
   "not available on this path" (no `forceable`). Removes the silent ignore.
3. Codec check before casting: rendition codec not in device codecs -> WARNING log + popup error
   ("this device can't decode AV1"). No transcode yet.
4. Write the seek marker again from the adapters (`vod` / `replay`), as upstream did. Temporary;
   Phase 3 replaces it with the session record.
5. Cast driver: retry `start_app` once when the first launch after a stop doesn't take.
6. AirScreen: `live_low_latency=False` profile flag drops `ll=1`; remove the `SLC_LIVE_LL` env switch.
7. Logs report what was applied (rendition actually cast), not what was intended.
8. `/options` stops guessing the Source from URL text: report "unknown" until Phase 2 gives it the real one.

### Phase 1: the model and the probe — DONE 2026-11-04 (see documenting-thoughts §10)
1. Rewrite `core/source.py` per §2.1; rename caps per §2.2 (keep old names as read-only aliases
   until the last adapter is gone).
2. `media/probe.py`: one function `probe(urls, headers) -> Source`. Uses `FetchClient` +
   `ManifestAST`. Reads master CODECS/RESOLUTION, falls back to the init segment for codecs, detects
   ENDLIST/window, container, separate audio. Handles DASH MPD and plain files.
3. Replace callers one by one: `control/qualities.py`, `adapters/generic_hls.py` variant swap,
   `engine._classify_source`, `hls_proxy._resolve_sniffed_master` / `_hls_variants`.
4. Tests: fixtures for eporner master (AV1 ladder), Mux/BBB master (H.264 TS), YouTube official
   master (separate audio), a live window, a DASH MPD, a file.

### Phase 2: one quality module — DONE 2026-11-04 (see documenting-thoughts §11)
1. `media/renditions.py: choose(source, caps, request)`: filter by codec and `max_height`, then the
   user's pick (height or exact rendition id), else best remaining. Returns notes ("2160p skipped:
   AV1 not decodable") for the log and the popup.
2. `/qualities` returns `source.renditions` with labels and a `playable` flag per rendition.
3. Delete: `_page_hls_ladder` / `_prefer_h264_codec` / `_H264_MAXH` / `picked_url` in
   `control/server.py`, `cap_quality` calls in adapters, the stitched path's own variant pick.
   YouTube's yt-dlp format list becomes renditions too (itag = rendition id).

### Phase 3: daemon <-> worker handoff — DONE 2026-11-04 (see documenting-thoughts §12)
1. The daemon resolves the Source once (it already probes for the popup) and writes it to a JSON
   file; the worker gets `--source <path>` instead of `--media-url`, `--medias`, `--src-kind`,
   `--src-vod`, `--dvr-*`, `--fallback-media`. The worker rebuilds hooks from `resolver`.
2. The worker writes `session.json` (strategy, rendition id, seek kind, live window, params
   applied, forced flags). `/status` reads it. Delete `PROXY_SEEK_FILE`, `PROXY_NOLIVE_FILE`,
   `PROXY_STRATEGY_FILE` and the Phase 0 marker writes. The seek bar works from `provides.seek`.

### Phase 4: strategies on the real path — DONE 2026-11-04 (see documenting-thoughts §13)
1. `strategies/base.py` (contract, registry, selector loop). Delete `core/selector.py`'s if-chain
   and `core/tuning.py:explain_strategy`; `/options` uses the registry.
2. Migrate one strategy per step, in this order, each switching the cast to it and deleting the
   adapter branch it replaces:
   1. `proxied-hls` (generic HLS, Twitch, Kick, YouTube live)
   2. `stitched-mp4` (eporner AV1 on 4XVR)
   3. `direct-url`
   4. `dash-mpd` (YouTube VOD on Cast)
   5. `remux-hls` (YouTube VOD on DLNA)
   6. `file-proxy`, `file-remux`
   7. `live-pipe`, `spool`
   8. `transcode-h264`: wire `servers/transcode.py`; accepts when the rendition codec isn't
      decodable. This is what plays eporner AV1 on the Pixel.
3. Params: `start(..., params)` reads the strategy's own `ParamSpec`s; `/tune` passes them in the
   session JSON. A param a strategy doesn't declare is refused.

### Phase 5: resolvers on the real path, adapters deleted — DONE 2026-11-04 (see documenting-thoughts §14)
1. `core/orchestrator.py` replaces `prepare_media_server`: resolver -> probe -> choose -> select ->
   start -> publish, with startup failover over the ordered list (no hidden fallback when pinned).
2. Move sites one at a time (generic, Twitch, Kick, YouTube). Site code keeps only resolving,
   `refresh`, `downloader`, `alternates`. Delete `adapters/<site>.py` as each moves; delete
   `adapters/` and `ADAPTER_REGISTRY` at the end.

### Phase 6: tuning on the real path — DONE 2026-11-05 (see documenting-thoughts §17, §24)
`/options` from the real Source + registry; `/tune` = re-cast with a pinned combo and resume;
attempts with evidence; saved combo per site + device. Most of the API exists; this phase connects
it.

### Playground track (before Phase 7.0)
Planned 2026-11-05; plan in `.scratch/playground_plan.md`. A localhost FastAPI + Gradio playground that
imports the helper, with a run per subprocess, isolation through `TMPDIR` and a new `SLC_HOME`, a local
receiver harness mirroring receiver 1.47, and a Bruno collection as the device regression suite.

### Phase 7: strategy restructure (input × transform × output)
Planned 2026-11-05; full plan in `.scratch/strategy_restructure_plan.md`. Routes with declared traits,
one `allowed_outputs(caps, src)`, a ranking planner, 5 user-facing methods plus an output option, and
legacy ids kept working. It also closes gaps G1–G4, where today's selection picks an output the device
can't play.

### Phase 8: live seek windows
After the YouTube diagnosis (queue item 2): a resolver may offer a live alternate with a longer
window (official master or live-from-start); `Timeline.window_s` drives `provides.seek=window`.
The user picks "edge, low latency" vs "seekable window" as two alternates.

## 4. Cast matrix (run at the end of each phase)

| Device | Case | Expect |
|---|---|---|
| Pixel (Cast) | Big Buck Bunny master (H.264 TS) | 720p, plays, seek bar |
| Pixel | YouTube VOD | DASH 720p, plays, seek bar |
| Pixel | YouTube live | plays, no `ll=1`, buffer >10 s |
| Pixel | eporner AV1-only | Phase 0-3: clear "can't decode AV1"; Phase 4.8+: transcode plays |
| Quest 4XVR (DLNA) | eporner AV1 fMP4 | stitched-mp4 with sidx, starts quickly, seeks |
| Quest | H.264 TS HLS VOD | direct or proxied, seeks |
| Quest | progressive mp4 file | direct or file-proxy |
| either | Twitch / Kick live | proxied-hls |
| popup | each case | quality list = playable renditions; strategy list = registry `accepts` |

## 5. Not doing
- Scaffold generator (`scripts/scaffold.py`).
- Empty strategy skeletons ahead of migration.
- Hot-swapping a stream on DLNA without a re-cast.
- A class hierarchy for Source types.

## 6. Open questions
- Should the daemon or the worker own refresh of expiring URLs once the Source is resolved in the
  daemon? Proposed: the worker (it's the one serving), rebuilt from `resolver` + page URL.
- Does eporner offer an H.264 version of AV1 videos on the page (an alternate instead of transcode)?
- Transcode on this Mac: VideoToolbox H.264 at 1080p60 real-time is likely; needs one measurement.
- Phase 0 item 4 (marker writes) is throwaway; skip it if Phase 3 follows soon.
