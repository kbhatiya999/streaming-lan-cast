# Handover: Phase 5 (and what's left after it)

Branch: `refactor/unified-media-engine` (local only; don't push, don't open PRs, don't create worktrees).
Date: 2026-11-04. Written for whoever picks this up next.

**Read first, in this order:**
1. This file.
2. [unified_source_strategy_plan.md](unified_source_strategy_plan.md): the plan. Phases 0–4 are marked DONE.
3. [documenting-thoughts.md](documenting-thoughts.md) §8 (why the redesign) and §9–§13 (what each phase
   did, bugs found, what was verified on real devices).

## 0. Rules for this handover

- **Everything up to Phase 4 is staged** (`git add -A`, nothing committed). Leave your work **unstaged**,
  so `git diff` shows exactly your changes and `git diff --cached` shows the baseline. Don't commit.
- When done, write `.scratch/handover_phase5_summary.md`:
  - what you changed, file by file;
  - what you deleted;
  - test count before and after;
  - which casts you ran and what the logs said (paste the key log lines);
  - anything you weren't sure about or left out.
- Keep appending dated findings to `.scratch/documenting-thoughts.md` (new section §14+). Mark facts
  **[verified]** (seen in code, logs or a cast) or **[hypothesis]**.
- If logs don't explain a failure, add INFO/DEBUG logs rather than guessing. The owner prefers that.

## 1. Where things stand (after Phase 4)

The cast path today:
```
control/server.py _cast  ── probe (media/probe.py) ── choose (media/renditions.py) ── _handoff -> SOURCE_FILE
        │ spawn worker: --source FILE (+ --strategy pin)
        ▼
cli.py run_cast/run_proxy -> core/engine.prepare_media_server
        _load_handoff -> args.source_obj (Source), args.media_url (target)
        for adapter in ADAPTER_REGISTRY:            <-- Phase 5 replaces this loop
            adapter.prepare(...)  builds Source + StrategyContext -> strategies.run(ctx, pin)
        _publish_session -> SESSION_FILE (core/session_record.py) -> /status
```
- `core/source.py`: flat `Source` (protocol, url, renditions, `Timeline`, `Auth`, alternates, dvr_urls,
  playing_url, refresh/downloader hooks) + `Rendition`; JSON round trip.
- `media/probe.py`: URLs -> Source (one fetcher, `servers/fetch.FetchClient`).
- `media/renditions.py`: `choose`, `playable`, `ladder`, `filter_master`, `bounded_request`,
  `streamlink_selection`. Every quality decision.
- `strategies/`: registry and selector (`select`, `run`, `options`), with 10 strategies. Each has
  `accepts`, `provides`, `params`, `start`.
- `resolvers/` (generic, youtube, twitch, kick): return Sources, but **aren't on the cast path yet**.
  They are tested only by unit tests.
- `adapters/` still exist. They now only resolve (YouTube via yt-dlp, Twitch/Kick via streamlink,
  generic HLS via probe) and then call `strategies.run`. **The resolving half duplicates `resolvers/`.**

## 2. Phase 5: what to do

Goal: one orchestrator; resolvers on the real path; `adapters/` deleted. Site code keeps only
resolving, `refresh`, `downloader` and `alternates`.

### Steps (each ends with tests, then a real cast, see §4)

1. **Write `core/orchestrator.py`**: `cast_session(args, ip, caps, tv) -> MediaSession`, replacing
   `engine.prepare_media_server`'s adapter loop:
   - The Source comes from `args.source_obj` (the control server's handoff) when present, else
     `ResolverRegistry.resolve(page_url or media_url, hmap, caps, quality, extra)`.
   - Rendition: `choose()` when the worker picks (no handoff and a named quality; "best" pins nothing
     for HLS, see `adapters/generic_hls.py`).
   - Build `StrategyContext` and call `strategies.run(ctx, pin)`. Then try `src.alternates` in order
     when it returns None and nothing is pinned (YouTube live: streamlink first, official master second).
   - Keep, from `engine.prepare_media_server`: the header config file handling (`_write_header_config`,
     the ExitStack cleanup ownership), `_load_handoff`, `_publish_session`.
   - Keep, from `adapters/generic_hls.py`: the codec-mismatch notice, written only when the chosen
     strategy isn't `transcode-h264`.
2. **Move each site's resolve logic into its resolver**, then delete the adapter. Order: generic HLS,
   generic file, Twitch, Kick, YouTube, streamlink pipe. Details to carry over:
   - **Generic HLS:** today's worker probe with `guess=want_pick` (only hunt a master when the worker
     itself picks a named quality); `fallback_media`/`dvr_media` as alternates and `dvr_urls`.
   - **Twitch/Kick:** streamlink resolve retried once after 1.5–2 s; `_resolve_hls_url(url, quality,
     hmap, caps)` (caps applies the height limit); Source live + `low_latency=True`; extras
     `{"didl": "none"}` (they sent no DIDL; keep it).
   - **YouTube:**
     - live: streamlink first, official master as an alternate (AirScreen can't pair the official
       master's separate audio); keep the "separate TS audio on a profile that can't" WARNING; extras
       `{"didl": "vod-or-clean"}`.
     - was_live: HLS VOD.
     - VOD: DASH Source from `_resolve_youtube(page, caps, request, codecs)`, with `extras["yt"]` (the
       yt dict that `dash-mpd`/`remux-hls` read) and `extras["page_url"]`.
     - fallback: streamlink HLS live.
     - Move `_resolve_youtube` and `_yt_rendition` from `adapters/youtube.py` into `resolvers/youtube.py`
       (`control/qualities.py` imports `_yt_rendition`; `tests/test_resolvers.py` patches
       `adapters.youtube._resolve_youtube`, so update both).
   - **Files:** Source(protocol="file").
   - **Streamlink pipe:** universal fallback, Source(protocol="pipe"), vod from the handoff.
   - **Fix while moving:** `resolvers/youtube.py` builds the VOD Source without `extras["yt"]`, and
     its live Source has no `audio="separate"` for the official master. Make the resolver produce what
     the strategies need. Consider a `Source.extras` field (not serialised, like the hooks) instead of
     smuggling it through StrategyContext.
3. **Delete** `adapters/` and `ADAPTER_REGISTRY`, the YouTube/Twitch/Kick "can_handle" checks (the
   resolver registry decides by URL), and `StreamlinkPipeAdapter` (now the `pipe` Source fallback).
4. **Failover:** when nothing is pinned and the first strategy fails to start, `strategies.run` already
   falls through. Add the alternates loop (step 1). Log every switch.
5. **Tests:**
   - `tests/test_orchestrator.py`: handoff path (no probe), resolver path, alternates fallback, pin
     with no fallback.
   - Update the tests that construct adapters (`tests/test_dlna_vod_seek.py` uses `GenericHlsAdapter`).
   - **Never let a test hit the network or write the real logs.** See §5.

### Acceptance

- `grep -rn "adapters" helper/streaming_lan_cast` finds nothing but history comments.
- All tests pass. The count is 192 now; write down yours.
- Cast matrix (§4) passes, or each failure is explained in the summary with logs.

## 3. After Phase 5 (not part of this handover; listed so nothing is lost)

- **Phase 6:** tuning on the real path. Attempts with evidence (`/attempts`), saved combo per
  site+device. The drawer API exists; params already flow through the handoff.
- **Phase 7:** live seek windows. YouTube live: measure the window of streamlink vs the official master
  vs live-from-start; `Timeline.window_s` -> `provides.seek="window"`.
- **Open items** (documenting-thoughts §11–§13):
  - `h264_max_height` in config.ini and `SLC_H264_MAXH` load but drive nothing.
  - The popup doesn't refresh ⚠ quality marks when the device changes.
  - VP9 YouTube formats are listed but dash-mpd can't serve WebM.
  - A quality change restarts the receiver from 0.
  - Tests write to the real `~/.streaming-lan-cast/logs/daemon.log`.
  - `PROXY_ERR_FILE` is still a separate temp file. Fold it into the session record once fatal
    pre-session errors have a home.
  - YouTube's session record has no rendition label.

## 4. Devices and the cast matrix

| Device | Address | Transport | Profile |
|---|---|---|---|
| Pixel Fold (AirScreen) `AS-Pixel10ProFold[Cast]` | 192.168.50.177 | Cast | AirScreen Receiver: H.264/VP9 only, max 720p, `live_low_latency=False`, no separate TS audio |
| Quest 2 (4XVR) | 192.168.50.62 | DLNA | Oculus Quest (4XVR): AV1/HEVC/H.264, no fMP4 playlists (stitched-mp4), clean URLs |

Run each and record the log lines `strategies:`, `engine: session =`, `playing` or the error:

| Case | Device | Expect |
|---|---|---|
| BBB `https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8` | Pixel | proxied-hls, 720p, seek works |
| YouTube VOD `https://www.youtube.com/watch?v=T3Nx2mPq4Z4` | Pixel | dash-mpd, 720p H.264 |
| YouTube live `https://www.youtube.com/watch?v=eC4LfEVxvKg` | Pixel | proxied-hls (streamlink), no `ll=1`, buffer >10 s |
| eporner AV1 (page `https://www.eporner.com/video-Q2vuehgc9WD/-/`) | Pixel | transcode-h264 720p (needs fresh signed URLs from the extension) |
| eporner AV1 | Quest | stitched-mp4 with sidx; **not run since Phase 0** |
| YouTube VOD | Quest | remux-hls; **not run since ffmpeg was fixed** |
| a progressive .mp4 | Quest + Pixel | file-proxy (Pixel: file-remux if the moov is at the end) |
| Twitch or Kick live | Pixel | proxied-hls, height ≤720 via `--stream-sorting-excludes` |

### How to drive a cast without the popup
```bash
T=$(cat ~/.streaming-lan-cast/token); H="X-LanCast-Token: $T"
curl -s -H "$H" localhost:9988/status            # ALWAYS first: the owner may be casting
curl -s -H "$H" localhost:9988/devices >/dev/null # fills the device cache after a daemon restart
M=https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8
curl -s -H "$H" -X POST localhost:9988/cast --data-urlencode "url=$M" --data-urlencode "media=$M" \
  --data-urlencode "medias=[\"$M\"]" --data-urlencode "device=192.168.50.177" --data-urlencode "quality=best"
curl -s -H "$H" "localhost:9988/rewind?seek=1&t=200"   # seek (GET)
curl -s -H "$H" "localhost:9988/quality?value=480p"     # quality change (GET)
curl -s -H "$H" localhost:9988/stop
```
`/cast` is POST with a form body; `device` must be the IP (not `cast:<uuid>`). Logs:
`~/.streaming-lan-cast/logs/cast.log` (truncated at each cast) and `daemon.log`.

## 5. Gotchas (each one cost time)

- **Install:** `rsync -a --exclude __pycache__ helper/streaming_lan_cast/ ~/.local/share/streaming-lan-cast/streaming_lan_cast/`.
  Delete removed modules from the install dir too (rsync doesn't).
  - Worker-only changes need no restart: each cast is a new process.
  - Control-server changes need `launchctl kickstart -k gui/$(id -u)/com.fabriziosantidev.streaming-lan-cast`.
  - **Check `/status` first and ask if a cast is running:** a restart stops the owner's cast.
- **Tests:** run from the repo root:
  `PYTHONPATH=.:helper ~/.local/share/streaming-lan-cast/venv/bin/python -m unittest tests/test_*.py`
  (tests import `helper.streaming_lan_cast`; there is no `venv/` in the repo).
- **launchd PATH** is `/usr/bin:/bin:/usr/sbin:/sbin`. Anything found via PATH in your shell may not be
  found by the helper. `_ffmpeg_bin()` was broken this way until Phase 4.
- **MagicMock args** make every `getattr(args, "x", default)` truthy. A test passed for months on
  `args.src_kind` being a MagicMock, and hit the network doing it. Set every attribute the code reads
  (`source_obj=None`, `handoff={}`, `strategy=""`).
- **Static check** after every move: `uvx pyflakes helper/streaming_lan_cast | grep -E "undefined|before assignment"`.
  It caught a local variable shadowing an import (`probe`) and a missing `threading` import.
- **Circular imports:** `media/probe.py` imports `servers`; `servers/hls_proxy.py` imports `media.probe`
  lazily inside the function that needs it. Keep `core` free of `servers` imports (codec naming lives
  in `core/codecs.py` for this reason).
- **Signed URLs:** eporner URLs carry `hash/expires/ip`, bound to the owner's public IP. Logs redact
  values but keep the parameter names.
- **The Pixel sometimes drops the first cast after a stop** (back to its Backdrop screen). The cast
  driver retries `start_app`; a second attempt usually works. Don't read one drop as a regression.
- **`docs/receiver/index.html`** is the Cast receiver (remote, versioned `rx=1.47`). Don't change it as
  part of this phase.

## 6. Review checklist (what the owner will check)

- `git diff` contains only Phase 5 work; nothing new is staged or committed.
- No new temp-file side channels; state goes through Source / StrategyContext / session record.
- No duplicated resolve or serving logic left between `resolvers/`, `strategies/` and anything else.
- Every behaviour change is named in the summary, with the reason.
- Real casts were run, with log excerpts, and failures are explained, not hidden.
