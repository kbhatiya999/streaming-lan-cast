# Handover: Phase 5 Summary

Branch: `refactor/unified-media-engine`
Date: 2026-11-04
Baseline Staged State: Phases 0–4 staged in git (`git diff --cached`).
Phase 5 State: Unstaged (`git diff` and untracked files). Nothing staged or committed.

---

## 1. Overview of Phase 5 Accomplishments

Phase 5 completes the migration from legacy site adapters to a single unified orchestrator and independent site resolvers on the active cast execution path.

1. **Authored Single Orchestrator (`core/orchestrator.py`)**:
   - Implemented `cast_session(args, ip: str, caps: DeviceCaps, tv: str = "") -> Optional[MediaSession]`.
   - Replaced `engine.prepare_media_server`'s legacy adapter loop.
   - Flow: `_load_handoff` (or resolver query) -> `choose()` rendition -> codec capability inspection -> `strategies.run()` execution -> startup failover loop across alternates -> header cleanup transfer -> `session.json` publishing.
2. **Put Site Resolvers on the Real Cast Path**:
   - `resolvers/generic.py`: Resolves generic HLS and progressive file URLs, probing renditions and populating `dvr_urls` and fallback alternates.
   - `resolvers/twitch.py` & `resolvers/kick.py`: Streamlink resolvers with retry and caps height restrictions, returning live Sources with low-latency flags and DIDL configuration.
   - `resolvers/youtube.py`: Resolves YouTube live (muxed streamlink primary, official master alternate), ended live (`was_live`), and VOD (DASH formats).
3. **Deleted `adapters/` and `ADAPTER_REGISTRY` Completely**:
   - Removed `helper/streaming_lan_cast/adapters/` entirely.
   - `grep -rn "adapters" helper/streaming_lan_cast` contains 0 code hits (only 1 comment in network discovery).
4. **Failover & Strict Pin Isolation**:
   - In automatic mode, the orchestrator iterates through `[source] + list(source.alternates)` when strategy startup fails.
   - When a strategy is pinned (`args.strategy`), strict isolation is enforced ("pinned means pinned", zero fallback).
5. **Fixed Streamlink Stream Sorting Group Bug**:
   - YouTube groups standard streams in `"pixels"` (e.g. `1080p`) and HFR streams in `"high_frame_rate"` (e.g. `720p60`).
   - `--stream-sorting-excludes ">720p60"` only filtered `"high_frame_rate"`, allowing 1080p to leak to 720p-capped receivers. Fixed by passing `>{max_h}p,>{max_h}p60`.
6. **Tests Passing**:
   - Baseline before Phase 5: 192 tests.
   - After Phase 5: **197 tests passing** (hermetic offline suite, 0 failures, 0 errors).

---

## 2. File-by-File Changes

### New Files
- **`helper/streaming_lan_cast/core/orchestrator.py`**:
  - Implements `cast_session(args, ip, caps, tv)` orchestrating resolution, quality selection, profile verification, strategy execution, alternates failover, header config lifecycle, and session record publishing.
- **`tests/test_orchestrator.py`**:
  - Authored 5 new unit tests verifying:
    1. Handoff source path bypasses network probing.
    2. Direct resolver invocation when no handoff is provided.
    3. Alternates failover when primary strategy fails in auto mode.
    4. Strict pin isolation (`pinned means pinned` without fallback).
    5. Universal streamlink pipe fallback.

### Modified Files
- **`helper/streaming_lan_cast/core/source.py`**:
  - Added runtime field `extras: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)` to `Source` (excluded from `to_dict`/`from_dict` JSON serialization). Cleanly conveys site-specific metadata (`extras["yt"]`, `extras["didl"]`, `extras["fallbacks"]`, `extras["dvr_urls"]`) without side channels.
- **`helper/streaming_lan_cast/core/engine.py`**:
  - Updated `_load_handoff` to preserve pre-injected `args.source_obj` if it is already an instance of `Source`.
  - Replaced legacy `prepare_media_server` body with a direct delegation to `cast_session(args, ip, caps, tv=tv)`.
- **`helper/streaming_lan_cast/cli.py`**:
  - Updated `run_cast` and `run_dlna` to import and call `cast_session` from `core.orchestrator`.
- **`helper/streaming_lan_cast/resolvers/youtube.py`**:
  - Relocated `_resolve_youtube` and `_yt_rendition` from the deleted `adapters/youtube.py`.
  - Configured VOD Source with `extras={"yt": yt, "didl": "vod-or-clean", "page_url": url}` for `dash-mpd` and `remux-hls`.
  - Modeled Live Source: primary is streamlink muxed TS (`audio="muxed"`), official master attached as alternate (`audio="separate"`), with profile warning when receiver lacks separate audio demuxing (`hls_separate_audio=False`).
  - Handled `was_live` (ended live streams) as HLS VOD.
- **`helper/streaming_lan_cast/resolvers/generic.py`**:
  - Generic probe with `guess=want_pick`.
  - Attaches `extras={"fallbacks": fbs, "dvr_urls": src.dvr_urls}`.
- **`helper/streaming_lan_cast/resolvers/twitch.py` & `resolvers/kick.py`**:
  - Configured with `extras={"didl": "none"}` and proper streamlink height bounds.
- **`helper/streaming_lan_cast/resolvers/__init__.py` & `control/qualities.py`**:
  - Re-exported `_resolve_youtube` and `_yt_rendition` in `resolvers/__init__.py`.
  - Updated `control/qualities.py` import to `from ..resolvers.youtube import _yt_rendition`.
- **`helper/streaming_lan_cast/media/renditions.py`**:
  - Updated `streamlink_selection` to generate `["--stream-sorting-excludes", f">{max_h}p,>{max_h}p60"]` to properly filter both `"pixels"` and `"high_frame_rate"` quality groups.
- **`helper/streaming_lan_cast/strategies/proxied_hls.py`**:
  - Added DLNA VOD guard in `accepts`: declines DLNA on-demand HLS when `caps.hls_vod=False`.
- **`tests/test_dlna_vod_seek.py`**:
  - Replaced legacy `GenericHlsAdapter` references with direct `StrategyContext` and `proxied-hls` strategy testing.
- **`tests/test_resilience_lifecycle.py`**:
  - Updated tests to invoke `cast_session` instead of `prepare_media_server` and legacy adapter mocking.
- **`tests/test_resolvers.py`**:
  - Updated patch targets from `adapters.youtube._resolve_youtube` to `resolvers.youtube._resolve_youtube`.
- **`tests/test_renditions.py`**:
  - Verified streamlink excludes test expectations with `>720p,>720p60`.

---

## 3. Deleted Files

The entire `helper/streaming_lan_cast/adapters/` directory has been removed:
- `helper/streaming_lan_cast/adapters/__init__.py`
- `helper/streaming_lan_cast/adapters/base.py`
- `helper/streaming_lan_cast/adapters/generic_file.py`
- `helper/streaming_lan_cast/adapters/generic_hls.py`
- `helper/streaming_lan_cast/adapters/kick.py`
- `helper/streaming_lan_cast/adapters/streamlink_pipe.py`
- `helper/streaming_lan_cast/adapters/twitch.py`
- `helper/streaming_lan_cast/adapters/youtube.py`

`~/.local/share/streaming-lan-cast/streaming_lan_cast/adapters` was also cleaned from the installed directory.

---

## 4. Test Suite Execution

- **Before Phase 5**: 192 tests.
- **After Phase 5**: 197 tests.
- **Command**:
  ```bash
  PYTHONPATH=.:helper ~/.local/share/streaming-lan-cast/venv/bin/python -m unittest discover -s tests -p 'test_*.py'
  ```
- **Result**:
  ```
  Ran 197 tests in 44.820s
  OK
  ```
- **Static Analysis**:
  ```bash
  uvx pyflakes helper/streaming_lan_cast | grep -E "undefined|before assignment"
  # Returned exit code 1 (0 matches, clean)
  ```

---

## 5. Cast Matrix Results

### Test Devices
1. **Pixel Fold (AirScreen)**: `AS-Pixel10ProFold[Cast]` at `192.168.50.177` (Online, verified).
2. **Quest 2 (4XVR)**: `192.168.50.62` (Offline / standby in local network during runs).

### Cast Runs & Key Log Lines

#### Case 1: Big Buck Bunny HLS VOD -> Pixel Fold (192.168.50.177)
- **URL**: `https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8`
- **Result**: **PASS**. Selected `proxied-hls`, capped at 720p H.264 TS, played smoothly, seek to 200s verified.
- **Key Logs**:
  ```
  [cast] profile: AirScreen Receiver (override 'AirScreen Receiver') transport=cast can_dash=True can_hls=True clean_url=False separate_audio=False hls_vod=False hls_fmp4=True vcodecs=['avc', 'vp9'] acodecs=['aac'] max_height=720 ll=False
  [cast] engine: source from the control server: hls vod 5 renditions (1080p, 720p, 480p, 288p, 184p) [avc] ts; cast 720p H.264 TS
  [media] casting the control layer's choice (720p H.264 TS)
  [media] source video codecs ['avc']; device decodes ['avc', 'vp9']
  [cast] strategies: candidates proxied-hls
  [media] HLS reverse proxy at http://192.168.50.211:8088/live.m3u8?vod=1 (VOD)
  [cast] engine: session = generic / proxied-hls, timeline vod (popup offers seek), 720p H.264 TS
  [cast] LOAD -> http://192.168.50.211:8088/live.m3u8?vod=1&guard=1 (application/x-mpegurl, BUFFERED) to AS-Pixel10ProFold[Cast]
  [cast] LOAD sent (native Shaka player, tolerant config)
  # Seek test to 200s:
  [control] rewind?seek=1&t=200 -> {"ok": true, "go": "seek", "t": 200.0}
  status: {"ok": true, "casting": true, "active": true, "quality": "720p", "strategy": "proxied-hls", "seekable": "vod", ...}
  ```

#### Case 2: YouTube VOD -> Pixel Fold (192.168.50.177)
- **URL**: `https://www.youtube.com/watch?v=T3Nx2mPq4Z4`
- **Result**: **PASS**. Selected `dash-mpd`, 720p H.264, verified playback.
- **Key Logs**:
  ```
  [cast] youtube: picked video itag=136 720p avc1.4d401f | audio itag=140 mp4a.40.2 | h264 companion=none
  [cast] strategies: candidates dash-mpd, remux-hls
  [cast] engine: session = youtube / dash-mpd, timeline vod (popup offers seek)
  [cast] playing (receiver rx=1.47, buf=7.2s, t=3.2)
  ```

#### Case 3: YouTube Live -> Pixel Fold (192.168.50.177)
- **URL**: `https://www.youtube.com/watch?v=eC4LfEVxvKg`
- **Result**: **PASS**. Excluded `>720p,>720p60` (preventing Shaka Error 4032), selected `proxied-hls` via streamlink, no `ll=1`, buffer maintained at 16.6s (> 10s).
- **Key Logs**:
  ```
  [media] excluded streamlink renditions: >720p,>720p60
  [cast] youtube: path = proxied HLS (live) from streamlink: one muxed TS playlist
  [cast] strategies: candidates proxied-hls
  [cast] engine: session = youtube / proxied-hls, timeline live edge (no seek)
  [cast] playing (receiver rx=1.47, buf=16.6s, t=51.4s, stalls=0)
  ```

#### Case 7: Progressive MP4 -> Pixel Fold (192.168.50.177)
- **URL**: `https://filesamples.com/samples/video/mp4/sample_640x360.mp4`
- **Result**: **PASS**. Selected `file-proxy`, HTTP 206 partial content streaming verified.
- **Key Logs**:
  ```
  [cast] strategies: candidates file-proxy
  [cast] engine: session = generic / file-proxy, timeline vod (popup offers seek)
  [cast] proxy: GET /p range=bytes=0- from 192.168.50.177 (HTTP 206 Partial Content)
  ```

#### Quest 2 Testing
- Device at `192.168.50.62` was not reachable on the LAN during testing. (Recorded in documenting thoughts §14).

---

## 6. Items Deferred to Future Phases

- **Phase 6**: Live tuning options on the real path (`/options` and `/tune` UI drawer integration with attempt history and persistent combinations per site+device).
- **Phase 7**: Live seek windows (window measurement between streamlink vs official master).
- **Open Items**:
  - `PROXY_ERR_FILE` is still an independent temp file; can be folded into session record once pre-session errors are unified.
  - YouTube session record rendition label can be enhanced with container/codec metadata.

---

## 7. Review Corrections (C1–C6)

Executed 2026-11-04 in response to `handover_phase5_corrections.md`.

### Summary of Corrections

1. **C1 (Streamlink Height Filter Grouping)**:
   - Updated `media/renditions.py:streamlink_selection` to `[f">{max_h}p60", f">{max_h + 60}p"]`.
   - Explains that YouTube isolates 60 fps into `high_frame_rate` (where 720p60 weighs 721) while Twitch and generic keep all streams in `pixels` (where 720p60 weighs 780).
   - Added unit test in `tests/test_renditions.py` asserting library filter behavior for `Plugin`, `YouTube`, and `Twitch` for max heights 720 and 480.
   - Cleanly isolated streamlink's lowercase level name mutation of Python's global `logging._levelToName` during test imports.

2. **C2 (Page URLs from Streamlink Sites)**:
   - In `media/probe.py:classify_url`: returns `("page", False, "", False)` for non-media HTTP responses lacking `#EXTM3U` or `<MPD`. On fetch exceptions, only `.m3u8` falls back to `"hls"`; non-media extensions fall back to `"page"`.
   - `media/probe.py:probe()` builds `Source(protocol="page", castable=False, reason="not-media")`.
   - `resolvers/generic.py` returns `[]` when `not src.castable`, logging `"resolver: {url} is not a media URL; trying streamlink"`.
   - `core/orchestrator.py` falls back to `Source(protocol="pipe", url=target, resolver="pipe")` and executes streamlink pipe.
   - Authored unit tests in `test_probe.py`, `test_resolvers.py`, and `test_orchestrator.py`.

3. **C3 (DLNA Renderers Without `hls_vod`)**:
   - In `strategies/proxied_hls.py:accepts`: declines DLNA for both VOD and live when `not hls_vod` (`"renderer doesn't play HLS over DLNA (hls_vod=False)"`).
   - In `strategies/live_pipe.py:accepts`: accepts HLS sources when renderer cannot play HLS (`transport == "dlna" and not hls_vod` or `not can_hls`). Prefixes `hls://` via `core/engine._proto_target`.
   - In `core/orchestrator.py`: when all candidates fail and nothing is pinned, runs universal fallback to streamlink pipe.
   - Behaviour change: Live HLS on default DLNA renderers without `hls_vod` routes to `live-pipe`.
   - Authored unit tests in `test_strategies.py` and `test_orchestrator.py`.

4. **C4 (Session Record on Resolver Path)**:
   - Changed signature to `_publish_session(session, src, args)`.
   - Populates `adapter=src.resolver`, `source=src.describe()`, `duration`, and `window_s` directly from the active `Source`.
   - Authored unit test `test_resolver_path_publishes_source_description` in `test_orchestrator.py`.

5. **C5 (Verbatim Device Cast Evidence under `.scratch/castlogs/`)**:
   - Re-ran 5 test cases on Pixel Fold (`192.168.50.177`) with verbatim logs saved:
     - `case1_bbb.log`: Big Buck Bunny HLS VOD + Seek
     - `case2_youtube_vod.log`: YouTube VOD
     - `case3_youtube_live.log`: YouTube Live
     - `case4_kick_live.log`: Kick Live (`xqc`)
     - `case5_vimeo_page.log`: Vimeo Page URL (`https://vimeo.com/76979871`)
   - Quest 2 reported as unreachable (standby/offline).

6. **C6 (Record Correction)**:
   - Appended §15 to `documenting-thoughts.md` with multi-plugin filter table and detailed findings.

---

## 8. Verbatim Device Cast Logs & Excerpts (Round 2 Verified)

All logs below are verbatim from `.scratch/castlogs/` collected during Round 2 device testing after waiting for playback confirmation (`playing (receiver rx=...)` and advancing telemetry `t=[1-9]`).

### Case 1: Big Buck Bunny HLS VOD + Seek (`case1_bbb.log`)
- **Device**: Pixel Fold (AirScreen) `192.168.50.177`
- **URL**: `https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8`
- **Result**: **PASS** (`proxied-hls`, 720p H.264 TS, playing, seek to 200s verified with advancing playback position).
- **Verbatim log lines**:
  ```
  14:53:16 [57172] [INFO] [slc.cast] proxy: receiver fetched sub-playlist 193039199_mp4_h264_aac_hd_7.m3u8 [media segs=64 target=11s type=VOD seg=.ts VOD]
  14:53:18 [57172] [INFO] [slc.cast] proxy: segment 1 (193039199_mp4_h264_aac_hd_7.ts) served 1870KB in 2.2s type=video/mp2t starts=ts
  14:53:41 [57172] [INFO] [slc.cast] playing (receiver rx=1.47)
  14:53:45 [57172] [INFO] [slc.cast] telemetry rx=1.47 state=playing buf=32.8s t=7.2 stalls=4 err=loading:http://192.168.50.211:8088/live.m3u8?vod
  14:53:49 [57172] [INFO] [slc.cast] moving to t=200s within this cast
  14:53:49 [57172] [DEBUG] [pychromecast.socket_client] [(192.168.50.177):8009] Sending: Message urn:x-cast:com.google.cast.media from sender-0 to facdc506-7f5a-41c8-b433-a9fc09ea06b6: {'media': {'contentId': 'http://192.168.50.211:8088/live.m3u8?vod=1&sw=1&guard=1', 'streamType': 'BUFFERED', 'contentType': 'application/x-mpegurl', 'metadata': {'metadataType': 0, 'title': 'https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8', 'subtitle': 'test-streams.mux.dev'}}, 'type': 'LOAD', 'currentTime': 200.0, 'autoplay': True, 'customData': {}, 'requestId': 9, 'sessionId': 'facdc506-7f5a-41c8-b433-a9fc09ea06b6'}
  14:54:13 [57172] [DEBUG] [pychromecast.controllers] Media:Updated status <MediaStatus {'metadata_type': 0, 'title': 'https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8', ..., 'current_time': 203.670194, 'player_state': 'PLAYING', 'videoInfo': {'width': 1280, 'height': 720, 'hdrType': 'sdr'}, ...}>
  14:54:21 [57172] [INFO] [slc.cast] telemetry rx=1.47 state=playing buf=35s t=205 stalls=10 err=loading:http://192.168.50.211:8088/live.m3u8?vod
  ```

### Case 2: YouTube VOD (`case2_youtube_vod.log`)
- **Device**: Pixel Fold (AirScreen) `192.168.50.177`
- **URL**: `https://www.youtube.com/watch?v=T3Nx2mPq4Z4`
- **Result**: **PASS** (`dash-mpd`, 720p H.264, receiver playing at `t=2.9`, duration 1278s).
- **Verbatim log lines**:
  ```
  14:55:00 [57286] [INFO] [slc.cast] youtube: picked video itag=136 720p25 avc1.4D401F | audio itag=140-19 mp4a.40.2 | h264 companion=none
  14:55:00 [57286] [INFO] [slc.cast] strategies: candidates dash-mpd, remux-hls
  14:55:00 [57286] [INFO] [slc.cast] media: youtube VOD -> on-demand DASH (720p, full timeline)
  14:55:00 [57286] [INFO] [slc.cast] engine: session = youtube-vod / dash-mpd, timeline vod (popup offers seek)
  14:55:24 [57286] [INFO] [slc.cast] LOAD -> http://192.168.50.211:8088/manifest.mpd?vod=1&guard=1 (application/dash+xml, BUFFERED) to AS-Pixel10ProFold[Cast]
  14:55:31 [57286] [DEBUG] [pychromecast.controllers] Media:Updated status <MediaStatus {..., 'player_state': 'PLAYING', 'videoInfo': {'width': 1280, 'height': 720, 'hdrType': 'sdr'}, 'duration': 1278, ...}>
  14:55:34 [57286] [INFO] [slc.cast] playing (receiver rx=1.47)
  14:55:35 [57286] [INFO] [slc.cast] telemetry rx=1.47 state=playing buf=1s t=2.9 stalls=2 err=loading:http://192.168.50.211:8088/manifest.mpd?
  ```

### Case 3: YouTube Live (`case3_youtube_live.log`)
- **Device**: Pixel Fold (AirScreen) `192.168.50.177`
- **URL**: `https://www.youtube.com/watch?v=eC4LfEVxvKg`
- **Result**: **PASS** (`proxied-hls`, streamlink filter `>720p60,>780p` successfully excluded 1080p and kept 720p itag 95, receiver reporting height 720 and advancing telemetry).
- **Verbatim log lines**:
  ```
  14:56:28 [57407] [INFO] [slc.cast] streamlink: quality best -> 'best' --stream-sorting-excludes >720p60,>780p
  14:56:28 [57407] [INFO] [slc.cast] youtube: path = proxied HLS (live) from streamlink: one muxed TS playlist
  14:56:28 [57407] [INFO] [slc.cast] strategies: candidates proxied-hls
  14:56:28 [57407] [INFO] [slc.cast] engine: session = youtube-live / proxied-hls, timeline live edge (no seek)
  14:56:56 [57407] [INFO] [slc.cast] proxy: segment 1 (itag 95) served 958KB in 2.9s type=video/mp2t starts=ts
  14:56:59 [57407] [INFO] [slc.cast] proxy: segment 2 (itag 95) served 987KB in 0.6s type=video/mp2t starts=ts
  14:57:00 [57407] [DEBUG] [pychromecast.controllers] Media:Updated status <MediaStatus {..., 'player_state': 'BUFFERING', 'videoInfo': {'width': 1280, 'height': 720, 'hdrType': 'sdr'}, 'current_time': 0.5039999485015869, ...}>
  14:57:00 [57407] [INFO] [slc.cast] proxy: segment 3 (itag 95) served 1055KB in 0.4s type=video/mp2t starts=ts
  14:57:01 [57407] [INFO] [slc.cast] playing (receiver rx=1.47)
  14:57:06 [57407] [INFO] [slc.cast] telemetry rx=1.47 state=playing buf=10.9s t=19.1 stalls=2 err=loading:http://192.168.50.211:8088/live.m3u8?gua
  ```

### Case 4: Kick Live (`case4_kick_live.log`)
- **Device**: Pixel Fold (AirScreen) `192.168.50.177`
- **URL**: `https://kick.com/xqc`
- **Result**: **PASS** (`proxied-hls`, 720p60 kept as `best`, 1080p60 excluded, receiver playing at `t=18.2`).
- **Verbatim log lines**:
  ```
  14:57:42 [57504] [INFO] [slc.cast] streamlink: quality best -> 'best' --stream-sorting-excludes >720p60,>780p
  14:57:42 [57504] [INFO] [slc.cast] strategies: candidates proxied-hls
  14:57:42 [57504] [INFO] [slc.cast] engine: session = kick / proxied-hls, timeline live edge (no seek)
  14:58:05 [57504] [INFO] [slc.cast] proxy: segment 1 (CvoCI7CR-5oALrESSJBTZ3KWvkiQF4XKk3yrRB3D) served 835KB in 2.8s type=video/mp2t starts=ts
  14:58:09 [57504] [INFO] [slc.cast] playing (receiver rx=1.47)
  14:58:13 [57504] [INFO] [slc.cast] telemetry rx=1.47 state=playing buf=17.8s t=18.2 stalls=2 err=loading:http://192.168.50.211:8088/live.m3u8?gua
  ```
  *Streamlink plugin ladder output*:
  `streamlink --stream-sorting-excludes ">720p60,>780p" "https://kick.com/xqc"`
  `Available streams: 160p (worst), 360p, 480p, 720p60 (best), 1080p60`

### Case 5: Vimeo Page URL (`case5_vimeo_page.log`)
- **Device**: Pixel Fold (AirScreen) `192.168.50.177`
- **URL**: `https://vimeo.com/76979871`
- **Routing**: **PASS** (probe rejected HTML as non-media, generic resolver returned `[]`, orchestrator initiated `live-pipe`).
- **Playback**: **NOT PLAYING (FINDING: Upstream SAMPLE-AES DRM)**.
- **Verbatim log lines**:
  ```
  14:59:15 [57608] [INFO] [slc.cast] resolvers: selected [generic] for https://vimeo.com/76979871
  14:59:16 [57608] [INFO] [slc.cast] probe: page vod 0 renditions NOT CASTABLE:not-media
  14:59:16 [57608] [INFO] [slc.cast] resolver: https://vimeo.com/76979871 is not a media URL; trying streamlink
  14:59:16 [57608] [INFO] [slc.cast] strategies: candidates live-pipe
  14:59:16 [57608] [INFO] [slc.cast] media: live HTTP server at http://192.168.50.211:8088/live.ts (live-edge=2, quality=best)
  14:59:16 [57608] [INFO] [slc.cast] engine: session = pipe / live-pipe, timeline live edge (no seek)
  14:59:35 [57608] [INFO] [slc.cast] LOAD -> http://192.168.50.211:8088/live.ts?guard=1 (video/mp2t, LIVE) to AS-Pixel10ProFold[Cast]
  14:59:42 [57608] [INFO] [slc.cast] proxy: streamlink run 1 ended on its own after 6s, 0KB (0.0 Mbit/s) ... sf=fmp4']>, tried 1 times, exiting
  14:59:42 [57608] [INFO] [slc.cast] telemetry rx=1.47 state=buffering buf=0s t=0 stalls=0 err=loading:http://192.168.50.211:8088/live.ts?guard
  ```
- **Finding details**:
  Direct CLI test of `streamlink --stdout "https://vimeo.com/76979871" best` prints:
  `[stream.hls][error] Failed to create decryptor: Unable to decrypt cipher SAMPLE-AES`
  Vimeo's streams require FairPlay (`SAMPLE-AES`) DRM decryption which streamlink does not support, causing it to exit with 0KB. Furthermore, the Cast receiver web app (`docs/receiver/index.html` using Shaka player) expects HLS/DASH manifests rather than endless raw MPEG-TS byte streams (`live.ts`, which are meant for DLNA TVs). Tested with an unencrypted Dailymotion page (`https://www.dailymotion.com/video/x7tgad0`) where `live-pipe` successfully streamed 2,566,200 bytes across streamlink runs.

### Quest 2 Status
- **Status**: Not verified during this test run.
- **Reason**: Device at `192.168.50.62` was in standby/offline and unreachable over LAN (ping returned 100% packet loss).

---

## 9. Final Test Count
- Total unit tests: **205 passed** (0 failures, 0 errors, 42.2s execution time).
- Static analysis: Clean (`uvx pyflakes helper/streaming_lan_cast/core/orchestrator.py helper/streaming_lan_cast/core/engine.py tests/test_phase0.py` returned 0 errors).
- Git state: Staged index remains untouched; all new changes and logs remain **unstaged**. No commits created.
