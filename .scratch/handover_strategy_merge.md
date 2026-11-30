# Handover: fewer strategies, safe by default, per-site switches

For: the implementer. Reviewer: Claude.
Reviews block only on correctness, safety (the owner's devices, state and privacy) and fake or missing
evidence. Testing nits go to `.scratch/deferred_testing_issues.md`. The usual rules apply: work on the
current branch, never commit, leave `git diff --cached` untouched, check `/status` before restarting
the daemon or casting, and get the owner's go-ahead before any cast to the Quest (4XVR, 192.168.50.62).
Cast runs use TestDevice (AirScreen, 192.168.50.52), not the Pixel. Thoughts log: continue in
`.scratch/documenting-thoughts.md`; summary in a new `.scratch/handover_strategy_merge_summary.md`.

Order with other work: the segment decoder (`handover_segment_decoder.md`) unifies segment fetching
and comes first or alongside; step 3 below (merging hls-file and stitched-mp4) builds on it.

## 0. Why

13 strategies, named by how they work rather than what the owner gets. Several are lesser versions of
another, and some request from the site in ways a player never does. The owner's rule:
"i don't want vrporn.com to know i am downloading", and from now on **anything that doesn't request
like a player is off on every site unless the owner turns it on for that site.**

Audit (2026-11-16, Claude):

| Strategy | Keep? | How it requests from the site | Notes |
|---|---|---|---|
| `proxied-hls` | keep | like a player (the renderer asks for each segment) | core |
| `file-proxy` | keep | like a player (renderer-paced byte ranges) | core |
| `dash-mpd` | keep | like a player (ranges of the original files) | DASH-capable receivers |
| `hls-ts` | keep | like a player (ffmpeg reads the proxy; the TCP pipe to the renderer paces it) | DLNA renderers whose HLS fails; seeks by re-cast |
| `live-pipe` | keep, **only for streamlink-only live** | like a player (live edge) | its HLS branch is a lesser `hls-ts`: streamlink's own fingerprint, no AES/wrapper handling, no seek |
| `transcode-h264` | keep | reads ahead (encoder speed) | only option when the device can't decode |
| `file-remux` | keep | reads ahead (ffmpeg reads the whole MP4) | only option for a moov-at-end MP4 on Cast; later replace with a proxy that moves the moov to the front |
| `remux-hls` | keep, **drop its yt-dlp download** | reads ahead (ffmpeg reads the site directly); downloads everything (the parallel yt-dlp `full.mp4`) | only option for YouTube DASH on HLS-only receivers |
| `hls-file` | **merge** with stitched-mp4 | measures (a `bytes=0-0` read of every segment, every cast) | seekable file from a TS playlist |
| `stitched-mp4` | **merge** with hls-file | measures (first cast of each video; sizes are saved after) | seekable file from an fMP4 playlist; the only path for AV1 on the Quest |
| `direct-url` | keep, locked | outside the VPN (the renderer fetches the site itself, home IP, no Referer/Cookie) | refused whenever `vpn_only` is on; never per-site |
| `spool` | **delete** | downloads everything (streamlink to disk) | only runs for a non-playlist streamlink VOD, which file-proxy or dash-mpd serve paced |

## 1. Request tags and the safe default

### 1a. Each strategy declares a tag (`strategies/base.py`)
Add `requests: str` to `Strategy` (next to `observability`). Values:
- `"player"`: requests only what the renderer asks for, in its order and at its pace.
- `"reads-ahead"`: reads faster than playback (ffmpeg or an encoder pulling the source).
- `"measures"`: reads part of every segment before playing (size sweeps).
- `"downloads"`: downloads the whole video.
- `"outside-vpn"`: the renderer fetches the site itself.

Tags from the table above. `stitched-mp4` with all sizes already saved (`hls_stitch._load_index` hits)
counts as `player` for that cast: decide it in `accepts()` (or a `requests_for(src)` method) and log
which case applied.

### 1b. The per-site switch (`config/models.py`, `config/loader.py`)
New section in `config.ini`:
```ini
[site_allow]
# site = tags allowed beyond "player" (comma separated): reads-ahead, measures, downloads
# eporner.com = measures
# youtube.com = reads-ahead, downloads
```
- Match on the page's site (the cast URL's registrable domain, `www.` stripped, subdomains included),
  not the CDN host. Fall back to the media host only when there is no page URL.
- `player` is always allowed. `outside-vpn` is never accepted here (log a WARNING if someone writes
  it); `direct-url` stays governed by `vpn_only` alone.
- Empty section = every site safe. Add a commented example block to the config template the installer
  writes.

### 1c. The selector enforces it (`strategies/__init__.py`)
- `select()` gets the site; a strategy whose tag isn't allowed is skipped with the reason
  `"measures every segment; not allowed on eporner.com (config.ini [site_allow])"`. The existing
  "declined" log line then shows it with no extra work.
- **A pinned strategy obeys it too.** Pinned + not allowed → the cast fails with that reason (no
  silent fallback, no FORCED run). FORCED stays for "accepts() says no" only.
- `options()` adds `"requests": tag` and `"allowed": bool` (+ `"blocked_why"`) per strategy for the
  popup.
- Nothing accepted and allowed → the cast fails with one line naming what would have worked:
  `"nothing safe can play this on Quest: stitched-mp4 would work but measures every segment; allow
  'measures' for eporner.com to use it"`. This message reaches the popup (the `/cast` error path).

### 1d. Tune and popup (`extension/popup.js`, `extension/options.html`, `_locales/en/messages.json`)
- Show the tag next to each choice ("like a player", "reads ahead", "measures", "downloads").
- A blocked choice shows its reason and an **"Allow on this site"** button that calls a new control
  endpoint `POST /site_allow {site, tag}`, which writes `[site_allow]` in `config.ini` (keep comments
  and other sections; atomic write) and reloads settings. Also a way to remove it.
- `formatStrategy()` in `popup.js` gets the new names (§3) and the old ones keep a label.
- Show internal strategy names only under an "advanced" disclosure; the main list uses the outcome
  names from §3.

### 1e. A hard limit on how far ahead we fetch (owner, 2026-11-18)
"we should have strict restriction how much ahead we download as it would look like streaming."
Today nothing limits it: a renderer that reads greedily (many DLNA renderers pull large ranges as fast
as the network allows), ffmpeg in `hls-ts`/`transcode-h264`, and our own read-ahead all fetch as fast as
they can, so the site sees a download rate, not a playback rate.

**The pacer is a core abstraction (owner, 2026-11-18), not a feature of one server.** Like the
VPN guard, it sits under every fetch from a site, so no strategy, server or future code can go around
it.
- New `core/pacer.py`:
  ```
  class PlaybackClock:            # one per cast session
      def report(pos_s, at=None)  # renderer position (DLNA RelTime / Cast current_time)
      def seek(pos_s)             # moves the position (and so the window)
      def position() -> float     # reported, or wall-clock fallback when stale (>10 s)
  class Pacer:
      def __init__(clock, max_ahead_s=180)
      def admit(media_t, what) -> float   # seconds to wait before fetching media at media_t (0 = go);
                                          # capped per wait; logs the hold-back
      def drip_rate(bitrate_bps) -> float|None  # bytes/s to stream at while ahead, None = full speed
      def summary() -> str                # for the stop log
  NullPacer                       # admits everything; only for hermetic tests and LAN-only fetches
  ```
- **The session owns it.** The cast session (`CastSession`/`MediaSession`, whichever lives for the
  whole cast in the fetching process) creates the clock and the pacer. Strategies receive them in
  `StrategyContext` and pass them to the servers they start. The renderer drivers (`drivers/dlna.py`
  monitor, `drivers/player.py`) call `clock.report()`/`clock.seek()`.
- **One site-fetch entry point.** Every site request goes through one function or class that applies,
  in order: the VPN check, the browser session (fingerprint and headers), then the pacer. Extend
  `servers/fetch.py` `FetchClient` to take `pacer=` and `media_t=`/a byte-range-to-time mapper, rather
  than building a parallel client. Then move onto it the fetchers that bypass it today:
  - the proxy's own `_fetch`/`_fetch_ranged` (`servers/hls_proxy.py`);
  - `servers/file_vod.py`;
  - `hls_file`, `hls_stitch` and `segment_cache.prefetch`;
  - the bare `urlopen` calls in `servers/transcode.py` and `servers/dash_server.py`.
  Playlist and key fetches carry no media time and pass the pacer untouched.
- **Mandatory, not optional.** The site-fetch entry point requires a pacer argument with no default.
  Code with no session (probe, `/options`) passes `NullPacer` explicitly: it fetches playlists and
  heads only, never media bytes, so make `NullPacer` refuse bodies above a small size (e.g. 1 MB), so it
  can't become a back door. A test greps `servers/` and `strategies/` for `urlopen(`/`requests.get(` on
  site URLs outside the entry point.
- **Subprocesses** (ffmpeg, streamlink, yt-dlp) can't be paced from inside. A strategy may only hand a
  subprocess a site URL if its tag is not `player`. Otherwise the subprocess reads through the local
  proxy, which is paced.

What the pacer does (the rule and its behaviour):
- **The rule:** media time fetched may be at most `max_ahead_s` past the playback position. Within
  the window, fetch at full speed; past it, hold back (below). There is no separate start allowance:
  after play or a seek the window is empty, so it fills at full speed by itself.
  - Default **180 s (3 min, owner's choice 2026-11-18)**, `[playback] max_ahead_s = 180` in
    `config.ini`. Not per site: it applies everywhere, always.
  - For reference, web players buffer less by default (hls.js `maxBufferLength` 30 s; video.js VHS
    30-60 s). So the first minutes after a start or seek pull up to 3 min of video at full speed. That's
    the owner's trade for smoother playback; don't change it without asking.
- **Position:** the renderer's reported position (DLNA `RelTime` poll in `drivers/dlna.py`, Cast
  `current_time` in `drivers/player.py`). Find where each lives relative to the servers (worker vs
  daemon) and feed one shared position object to the pacer in the process that fetches. When the
  position is unknown or stale (>10 s old), fall back to wall clock since play started plus the
  start/seek offset, never to "unlimited". A seek moves the position, and the window with it.
- **Media time of a request:**
  - HLS segments: from the playlist's `#EXTINF` sums (the segment's start time).
  - Byte ranges of a file (file-proxy, seekable-file): `offset / bytes_per_second`, with
    `bytes_per_second` from the duration and the total size (or the stitched/laid-out index). For a
    file with an unknown duration, cap the rate at 2x the measured average instead.
- **How it holds back:** never hold a response silent long enough for the renderer to time out.
  - Segments: delay the request only until it is within the limit, at most ~8 s per wait. If it's
    still ahead, serve it at a drip rate (the segment's bitrate × 1.2) rather than stall.
  - Byte streams: drip at bitrate × 1.2 while ahead of the limit, at full speed while behind. The
    connection stays open, so the renderer sees a slow network, not a stall.
  - Our own read-ahead (`prefetch`, `hls_file.prefetch(ahead=2)`) obeys the same limit and is simply
    skipped when ahead.
- **Live streams** are paced by the live edge already; the pacer only stops a DVR window from being
  read faster than real time.
- **Logs:** one INFO line per cast with the limit, and a DEBUG line each time it holds back (`pacer:
  segment 141 at 532s is 193s ahead of playback (339s); waiting 4.0s`). Keep a per-cast summary in the
  stop log: `pacer: held back 37 times, longest 6.1s, peak 181s ahead`.
- **Effect on tags:** a strategy whose every site request passes through the pacer can't run ahead,
  so `hls-ts` and `transcode-h264` (both read through the proxy) become `player`. `file-remux` and
  `remux-hls` stay `reads-ahead` until their ffmpeg reads through the proxy (§2). Then they become
  `player` too.
- **Measuring sweeps are separate:** they read every segment's head regardless of position, so the
  pacer doesn't fix them. `measures` stays opt-in.

## 2. Removals and trims

- **Delete `spool`** (`strategies/live_pipe.py` `Spool`, `VodSpool` and `make_vod_handler` in
  `servers/live_pipe.py` if nothing else uses them, the `VOD_SPOOL_DIR` constant). Before deleting,
  check the streamlink resolver path: when streamlink resolves a non-playlist VOD, the Source must carry
  the underlying URL (protocol `file` or `dash`) so file-proxy or dash-mpd serve it. If streamlink only
  exposes a pipe for some plugin, report which and keep the case refused with a clear reason.
- **`live-pipe`:** remove the `src.protocol == "hls"` branch in `accepts()`. HLS on a renderer that
  can't play HLS goes to `hls-ts`. Live-pipe keeps `src is None` and `protocol == "pipe"` (Twitch,
  Kick, YouTube live through streamlink).
- **`remux-hls`:**
  - drop the parallel yt-dlp download (`yt_dl`, `full.mp4`, the `yt_fname` extra and whatever serves or
    swaps to it); seeking re-casts at the new time like `hls-ts` (`seek_via="recast"`, `t_offset`).
  - ffmpeg reads the two YouTube URLs through the local proxy (bound to 127.0.0.1, like `hls-ts`), not
    directly with only `-user_agent`. If that's a large change, report it and tag the strategy
    `reads-ahead` either way.
- **`direct-url`:** no code change beyond the tag; confirm it is refused while `vpn_only` is on (test).

## 3. Merge `hls-file` + `stitched-mp4` into `seekable-file`

One strategy, `seekable-file` ("Seekable file"), that lays a finished playlist out as one file:
- TS segments → what `servers/hls_file.py` does now;
- fMP4 segments → what `servers/hls_stitch.py` does now (sidx, saved sizes).
Keep both servers as they are internally if merging them is risky; the merge is the strategy, the
selector entry, the options entry and the tag. The segment decoder's shared fetch path is where the two
servers can later share code.
- `accepts()` = the union of today's two, with their reasons kept (AV1 only in fMP4, VOD only, DLNA
  only, etc.).
- Tag: `measures`, except fMP4 with all sizes saved → `player` (§1a). Consider saving TS sizes the same
  way (`stitch-index` cache): then repeat casts of a TS video measure nothing either. Do it if it's
  small; report if not.

## 4. Old names keep working

Saved choices (`core/tuning.py` `get_tuning_combo`/`save_tuning_combo`), `config.ini`, the options page
(`deliveryStrategy`), `?strategy=` on `/cast`, CLI flags and the extension's stored settings may hold
old ids. Add one alias map in `strategies/__init__.py` used by `get()`:
```
"hls-file" -> "seekable-file", "stitched-mp4" -> "seekable-file", "spool" -> "auto"
```
- An alias logs once at DEBUG (`strategies: 'stitched-mp4' is now 'seekable-file'`).
- `"spool"` → automatic choice, logged at INFO with the reason.
- Rewrite saved combos lazily: when a combo with an old id is read, save it back with the new one.
- grep for every literal (`grep -rn "stitched-mp4\|hls-file\|spool\|live-pipe" helper extension tests`;
  today: `cli.py`, `core/session.py`, `core/orchestrator.py`, `servers/hls_stitch.py`,
  `servers/live_pipe.py`, `servers/hls_file.py`, `extension/popup.js`, `extension/options.html`,
  `_locales/en/messages.json`, and several tests) and update or alias each.

## 5. Prove

### 5a. Hermetic tests (`tests/test_site_allow.py` + updates)
1. Every strategy in `REGISTRY` declares a `requests` tag from the allowed set (a test, so a new
   strategy can't ship without one).
2. `[site_allow]` parsing: empty, one site, several tags, `www.`/subdomain matching, `outside-vpn`
   rejected with a warning, an unknown tag ignored with a warning.
3. Selector, with no `[site_allow]`: an fMP4 AV1 VOD on the Quest profile → nothing allowed, and the
   error names `seekable-file` and `measures`; a TS VOD on the Quest → `hls-ts` or `proxied-hls`, never
   `seekable-file`; with `eporner.com = measures` → `seekable-file` is a candidate.
4. Pinned `seekable-file` on a site without `measures` → fails with the reason, no FORCED run, no
   fallback.
5. `stitched` sizes saved for the video → `seekable-file` counts as `player` and is allowed with no
   `[site_allow]` (use the `_index_cache_file`/`_save_index` helpers).
6. `live-pipe` no longer accepts an HLS source; `hls-ts` does.
7. `remux-hls` starts no yt-dlp process (patch `pipeline.spawn`, assert no `tool="yt-dlp"`).
8. Aliases: `get("stitched-mp4")` and `get("hls-file")` return `seekable-file`; `get("spool")` → auto; a
   saved combo with `stitched-mp4` is rewritten on read.
9. `POST /site_allow` writes the section and keeps the rest of `config.ini` byte-identical (comments
   included); remove works; the token is required.
10. `direct-url` refused with `vpn_only` on, whatever `[site_allow]` says.
11. Pacer, with a fake clock and a fake position:
   - segments within 180 s of the position are fetched at once, and one 200 s ahead waits, then is
     served once the position advances;
   - a byte stream ahead of the limit is dripped at bitrate × 1.2 (measure bytes per fake second);
   - no wait exceeds the per-wait maximum;
   - a seek moves the window to the new position;
   - a stale position falls back to wall clock (not unlimited);
   - `prefetch` is skipped when ahead;
   - the summary line counts the hold-backs.
12. An end-to-end run through the proxy with a local HLS fixture and a renderer stub that requests
    greedily: the stub's requests never run more than `max_ahead_s` + one segment past the reported
    position.
- The full suite on 3.13 and 3.15; pyflakes clean on changed files (install it into a temp venv if the
  helper venv lacks it; say so).

### 5b. Live, with the owner present (ask in chat first; check `/status` first)
| Run | What | Expected | Evidence |
|---|---|---|---|
| M1 | eporner H.264 (AV1 off in eporner's player) on the Quest, no `[site_allow]` | plays via `hls-ts` or `proxied-hls`; the log shows `seekable-file` declined with the `measures` reason; no size sweep in `cast.log` | `cast.log`, owner's report |
| M2 | eporner AV1 on the Quest, no `[site_allow]` | refused; popup shows the reason and "Allow on this site" | screenshot or owner's report, `daemon.log` |
| M3 | M2 after "Allow on this site" (measures) | plays via `seekable-file`; config.ini has the line | `cast.log`, `config.ini` diff |
| M4 | BBB on TestDevice | plays via `proxied-hls` (unchanged) | `cast.log` + `/status` |
| M5 | a saved combo with `stitched-mp4` | casts as `seekable-file`, combo rewritten | `daemon.log`, the tuning file |
| M6 | a 20+ min VOD on the Quest (any strategy), play 5 min, seek once | upstream bytes fetched track playback: never more than ~180 s ahead; seek still starts within a few seconds; no renderer timeout | `cast.log` pacer lines and stop summary; owner's report |

Save logs under `.scratch/castlogs/sm_M1_eporner_h264_quest.log` etc. The owner's confirmation of what
the headset showed counts as evidence alongside positions.

Note: whether the Quest plays eporner H.264 as `proxied-hls` is the open test 2 in
`.scratch/test_plan_no_sweep.md`. If it fails, M1 should land on `hls-ts`; record which.

## 6. Out of scope
- Moving a moov-at-end MP4's index to the front inside the proxy (would let `file-remux` go).
- The Python-urllib fallbacks and the 403 second-fingerprint retry (separate handover; they affect
  every strategy).

## 7. Acceptance
- §1–§4 built; 5a passing with counts for both suites; pyflakes clean.
- `REGISTRY` has 11 entries, every one tagged; with an empty `[site_allow]`, only `player` strategies
  run.
- `core/pacer.py` exists as specified; every site fetch passes the single entry point with a pacer
  (the grep test passes; any exception listed with its reason); `max_ahead_s` defaults to 180.
- Build order: §1e (pacer and entry point) first, since §1a's tags for `hls-ts`/`transcode-h264` depend
  on it.
- `git diff --cached` unchanged.
- M1–M5 evidence, or a clear note of which runs the owner couldn't do and why.
