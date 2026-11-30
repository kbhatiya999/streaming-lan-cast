# Delivery architecture: hierarchy, strategies, fallbacks

Branch: `refactor/unified-media-engine`. Date: 2026-11-03.
Builds on [dlna_hls_strategies_plan.md](dlna_hls_strategies_plan.md) and
[youtube_architecture_and_lifecycle_deep_dive.md](youtube_architecture_and_lifecycle_deep_dive.md).

## 1. The answer in one paragraph

Use all three, each at its own level:

- a **hierarchy of layers** that decides *who answers which question* (site, stream, device, delivery, transport);
- **separate, named strategies** as the units of delivery, each self-contained and testable alone;
- **fallback only as an ordered list of strategies chosen up front**, advanced on a *detected, logged* failure,
  never hidden inside a strategy.

Plus a manual override (extension dropdown or a file/env switch) that pins one strategy for testing.

## 2. Why: what today's debugging taught

| Lesson | Evidence from this branch | Design rule |
|---|---|---|
| Hidden fallbacks hide causes | every upstream failure became a bare `502`; `_h264_sibling` "proceeding with original"; the proxy's single silent retry | a fallback is a visible step with a log line naming the failure and the next strategy |
| The stream's *format* decides the outcome, not the site | eporner H.264 (MPEG-TS segments) plays; eporner AV1 (fMP4 segments) fails, even fetched directly by 4XVR; Apple fMP4 H.264 fails too | describe the stream by container + segments + codecs; choose by those |
| Capabilities must be measured, not believed | "Quest 2 has no AV1 decoder" was wrong; AV1 plays as a file | each profile capability records the test that established it |
| Renderers report failure weakly | 4XVR says PLAYING for 8-20 s, then NO_MEDIA_PRESENT; no error code over DLNA | failure detection needs our own signals (requests seen, bytes served, position moving) |
| Direct handoff is blind | with the CDN URL handed straight to 4XVR, the Mac sees no requests, only transport state | a strategy declares how observable it is; blind ones get stricter health checks |
| Network faults sit below strategies | ISP resets on `*.eporner.com`; `Sec-Fetch-Site` mismatch -> decoy 302 | retries and header correctness belong in one shared fetch layer used by every strategy |
| One working path can stop working | YouTube live: refactor's official-master path stalls; the original's streamlink-resolved stream + `ll=1` plays | keep both as named strategies in an ordered list, not one replacing the other in code |

## 3. The layers (hierarchy)

```
1. SITE EXTRACTOR        page URL (+ sniffed URLs)  ->  one or more StreamSpecs
   generic sniffer, youtube (yt-dlp, streamlink), twitch, kick
                          │
2. STREAM DESCRIPTION    StreamSpec: facts about the media, no decisions
                          │
3. DEVICE PROFILE        DeviceCaps: measured facts about the renderer
                          │
4. STRATEGY SELECTOR     (StreamSpec, DeviceCaps, override)  ->  ordered [strategy, ...]
                          │
5. DELIVERY STRATEGY     serves bytes; reports health
   direct-url, proxied-hls, stitched-mp4, dash-mpd, remux-hls, live-pipe, transcode-h264
                          │
6. TRANSPORT DRIVER      DLNA (SetAVTransportURI/Play/state) or Cast (LOAD/telemetry)
```

Shared below 5: **fetch layer** (session reuse, reset retries, browser-correct headers incl. same-site,
redirect + failure logging) and **segment cache** (one CDN fetch per segment, read-ahead).

Naming: today's `adapters/` mixes layers 1 and 5 (`youtube.py` is an extractor; `generic_hls.py` is a
handler). Split into `extractors/` and `strategies/`.

### StreamSpec (layer 2), facts only

| Field | Example values |
|---|---|
| `kind` | `live`, `vod`, `post_live` (YouTube `was_live` without DASH ladder) |
| `container` | `hls`, `dash`, `file` |
| `segments` | `ts`, `fmp4`, `n/a` |
| `av` | `muxed`, `split` (separate audio rendition / DASH) |
| `vcodec`, `acodec` | `h264`, `hevc`, `av1`, `vp9`; `aac`, `opus` (probed from a segment, not the master label) |
| `auth` | `none`, `headers` (Referer/Origin/Cookie), `ip_bound` (`ip=` in signed URL) |
| `expires_at` | from `expires=`/`expire=` |
| `byterange`, `encrypted` | booleans |
| `alternates` | other StreamSpecs the extractor found (e.g. YouTube official master vs streamlink-resolved) |

### DeviceCaps (layer 3), measured facts

For 4XVR on Quest 2, from today's tests:

| Capability | Value | Test |
|---|---|---|
| `hls_ts_playlist` | yes | eporner H.264 direct + proxied; Mux sample |
| `hls_fmp4_playlist` | **no** | eporner AV1 direct + proxied; Apple fMP4 H.264 |
| `file_fmp4` (raw stitched) | yes, seekable | test 7 |
| `codecs` | h264, hevc, aac, **av1** | AV1 file plays |
| `range_slices` | 1 MiB | request logs |
| `direct_url` | yes | eporner H.264 direct |
| `url_query_ok` | no (`?vod=1` rejected) | old branch |

## 4. The strategies (layer 5)

Each is one module with: `applies(spec, caps) -> bool`, `start() -> local_url, didl/mime`,
`health() -> ok | failing(reason)`, `observability`, `cost`.

| Strategy | Serves | Applies when | Observability | Cost on the Mac |
|---|---|---|---|---|
| `direct-url` | the CDN URL itself | `auth=none` or renderer shares the IP for `ip_bound`; renderer plays that container | **blind** (transport state only) | none |
| `proxied-hls` (+ segment cache) | `/live.m3u8`, segments via proxy | HLS the renderer plays as a playlist; any auth | full (every request) | low; bandwidth |
| `stitched-mp4` | `/video.mp4` = init + fMP4 segments | VOD, `segments=fmp4`, muxed, no byterange/encryption; renderer plays fMP4 files | full | low; HEAD sizing at start |
| `dash-mpd` | `/live.mpd` | Cast; `av=split` | full | low |
| `remux-hls` | ffmpeg copy into local HLS | `av=split` to a renderer that needs muxed (YouTube VOD -> DLNA); TS-safe codecs | full | ffmpeg CPU (copy) |
| `live-pipe` | streamlink -> MPEG-TS pipe | live, renderer without HLS | full | streamlink |
| `transcode-h264` | ffmpeg encode (VideoToolbox) | codec the renderer can't decode | full | high |

## 5. Selection and fallback (layer 4)

The selector returns an **ordered list**, best first, filtered by `applies()`. Ordering rule: works with
the fewest moving parts, then observable over blind when the stream is risky (signed/expiring, flaky CDN),
then cheapest.

Examples:

| Stream | Device | Ordered list |
|---|---|---|
| VOD HLS, TS segments, `auth=none` | 4XVR | `direct-url` -> `proxied-hls` |
| VOD HLS, TS segments, needs headers | 4XVR | `proxied-hls` |
| VOD HLS, fMP4 segments (eporner AV1) | 4XVR | `stitched-mp4` -> `transcode-h264` |
| VOD HLS, fMP4 segments | Cast | `proxied-hls` (Shaka plays fMP4) |
| YouTube live | Cast | `proxied-hls[streamlink-resolved, ll]` -> `proxied-hls[official master]` |
| YouTube VOD (split DASH) | Cast | `dash-mpd` |
| YouTube VOD (split DASH) | DLNA | `remux-hls` (H.264 picked). AV1 on 4XVR would need a remux to one fMP4 file (stitching can't join split audio and video): later |
| live HLS | DLNA TV without HLS | `live-pipe` |

### When to advance to the next strategy

Only on detected failure, in two places:

1. **Preflight (before telling the renderer)**: `applies()` passed, but the strategy's own check fails:
   source playlist unreachable after retries, stitched sizing failed, direct check got a non-playlist.
   Cheap and safe: the renderer never saw the failed attempt.
2. **Startup window (first ~30 s after Play)**, from health signals:
   - observable strategies: no media request within 15 s, or requests but no position movement by 30 s
   - blind (`direct-url`): `NO_MEDIA_PRESENT`/`STOPPED` within 30 s without a user Stop, or position frozen
   - Cast: receiver `err=` or `loading:` stuck (existing auto-retry logic folds in here)

After the startup window, **no automatic switching**: mid-playback failures (expired URL, memory error,
user seeks) re-try the *same* strategy (re-resolve the URL, re-push at position), and log; they don't
silently change how the user is watching.

Every advance logs one line:
`strategy: direct-url failed (NO_MEDIA_PRESENT 9s after Play, no Stop sent) -> trying proxied-hls`.

### Override

`~/.streaming-lan-cast/dlna-hls-strategy` (or the extension dropdown) pins a strategy: the list becomes
`[pinned]` with no fallback, so a test measures exactly one strategy. Logged at cast start.

## 6. Corrections to the YouTube deep-dive

| Deep-dive claim | What we know |
|---|---|
| "Zero pip dependencies (stdlib only)" | False. The helper runs in a venv with `requests`, `curl_cffi`, `pychromecast`, `zeroconf`, `streamlink`, `yt-dlp`. |
| YouTube live: "both play the live master via `hls_proxy.py`" | The refactor's official-master path **stalled** on the Cast receiver; the original's streamlink-resolved stream with `ll=1` plays. Keep both, streamlink first (section 5). |
| "DLNA renderers expect a single continuous container" | Not 4XVR: it plays HLS playlists (TS segments) and seeks in them. True for many TVs; make it a capability, not a rule. |
| AV1 on 4XVR via stitched MP4 | Agreed and tested, but only for **muxed fMP4 HLS**. YouTube VOD is split a/v, so stitching alone can't serve it. |
| Post-live (`was_live`) handling, YouTube throttling "emulated by range slices" | Plausible, **untested** here. Mark as hypotheses until a cast proves them. |
| DLNA remux finishes "hours before token expiry" | Depends on remux speed vs length; untested for long videos. Keep the URL-refresh idea for DLNA too. |

## 7. Build order

1. **Shared fetch layer**: extract the retries, same-site headers and failure/redirect logging (already in
   `hls_proxy.py`) into one module every strategy uses (`file_vod.py`, `_fetch_playlist`, dash, stitch).
2. **Segment cache + read-ahead**; `proxied-hls` uses it (fixes the re-download-per-slice lag).
3. **`stitched-mp4`** (eporner AV1 on 4XVR).
4. **`direct-url`** as a strategy.
5. **Selector with ordered lists + preflight fallback + override**, logging every decision. Wrap the existing
   paths (dash, remux, live-pipe) as strategies without changing their insides.
6. **Startup-window health checks** and auto-advance.
7. **Split `adapters/` into `extractors/` and `strategies/`**; YouTube extractor emits StreamSpecs with
   alternates (streamlink-resolved live first).
8. **Profiles carry test evidence**; 4XVR row as in section 3.

Each step ends with a headset test (see the test table in `dlna_hls_strategies_plan.md`), restarting 4XVR
between tests when it reports memory errors.

## 8. Open questions

- 4XVR "memory full": once after 2160p use; the direct H.264 test ended right after a seek to 33:13. Unknown
  whether that was the error or a user stop. If it's 4XVR's limit at 2160p, observable strategies with
  bounded buffers (cache on the Mac) should be preferred over `direct-url` for 2160p.
- Startup-window thresholds (15 s / 30 s) are guesses; tune from logs.
- Whether the extension dropdown or a file switch is the better override for everyday use.
