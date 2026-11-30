# Phase 5 review: corrections required before approval

Reviewed 2026-11-04 against [handover_phase5.md](handover_phase5.md) §6 and the summary
[handover_phase5_summary.md](handover_phase5_summary.md).
Same rules as the handover: keep working **unstaged** on top of the current unstaged Phase 5 diff, don't
commit, and append findings to `documenting-thoughts.md` (§15+).
When done, add a "Corrections" section to `handover_phase5_summary.md`.

## What's good (keep it)

- `core/orchestrator.py`: right shape (handoff or resolver -> choose -> `strategies.run` -> alternates
  -> session record), header-config ownership kept, pin means no fallback.
- `Source.extras` (runtime-only, not serialised) instead of side channels.
- `adapters/` deleted; resolvers on the real path; `_resolve_youtube` / `_yt_rendition` moved.
- 197 tests pass; pyflakes is clean (both re-run by the reviewer).
- The YouTube streamlink observation was real (see C1), even though the fix is wrong elsewhere.

## Corrections

### C1 (high): the streamlink height filter now drops 720p60 on every site except YouTube

`media/renditions.streamlink_selection` was changed to `--stream-sorting-excludes ">720p,>720p60"`.
Streamlink applies each filter only within the filter's own *group*, and the groups depend on the plugin:
- **YouTube's** plugin puts 60 fps streams in group `high_frame_rate` and the rest in `pixels`, so the old
  `>720p60` never excluded YouTube's `1080p`. That leak was real.
- **The base plugin and Twitch** keep everything in `pixels`, where 720p60 weighs 780. There, the added
  `>720p` (weight 720) excludes **720p60**: `best` becomes 720p30, or 480p on a stream that only offers
  720p60 (common on Twitch).

Reviewer check (venv streamlink 8.6.3, using each plugin's own `stream_weight`):

| Filters | generic | youtube | twitch |
|---|---|---|---|
| `>720p60` (Phase 4) | 720p60, 720p, 480p | **1080p**, 720p60, 720p, 480p | 720p60, 720p, 480p |
| `>720p,>720p60` (Phase 5) | **720p**, 480p | 720p60, 720p, 480p | **720p**, 480p |
| `>720p60,>780p` (proposed) | 720p60, 720p, 480p | 720p60, 720p, 480p | 720p60, 720p, 480p |

**Fix:** excludes = `[f">{h}p60", f">{h + 60}p"]`. In a single `pixels` group, `{h}p60` weighs h+60, so both
filters cut at the same point. In YouTube's split groups, the first cuts `high_frame_rate` and the second
cuts `pixels` above h+60, which the ladder doesn't use. Put this explanation in the docstring.
**Test:** in `tests/test_renditions.py`, assert the surviving set for `Plugin`, `streamlink.plugins.youtube.YouTube`
and `streamlink.plugins.twitch.Twitch` using `stream_sorting_filter(expr, cls.stream_weight)`, for
max_height 720 and 480. That is a real test of the library, not of our string.

### C2 (high): page URLs from streamlink-supported sites are cast as if the HTML were a playlist

`GenericResolver.can_resolve` claims every URL and probes it. `media/probe.classify_url` falls back to
`"hls"` for anything it doesn't recognise (text/html included), so a bare page URL gets a fake
"hls unknown 1 rendition" Source. `proxied-hls` accepts it and the receiver is handed an HTML page.
Before Phase 5, a page URL with no media URL that wasn't `.m3u8` went to the streamlink pipe (streamlink's
site plugins resolve it).
Reviewer check: `ResolverRegistry.resolve("https://vimeo.com/76979871")` -> `('hls', castable=True, 'hls unknown 1 rendition (source)')`.

**Fix:**
- `classify_url`: return `("page", False, "", False)` when the response is `text/html` (or any non-media
  type) and doesn't start with `#EXTM3U` / `<MPD`. Keep the URL-extension fallback for fetch errors.
- `probe()`: a `page` URL gives `Source(castable=False, reason="not-media")`.
- `GenericResolver`: return `[]` for a non-castable probe, so the orchestrator's pipe fallback runs. Log
  "not a media URL; trying streamlink".
- **Tests:** an HTML page -> resolver returns []; the orchestrator builds the pipe Source; `.m3u8` with a
  fetch error still counts as HLS.

### C3 (high): DLNA renderers without `hls_vod` get no strategy for HLS VOD (the cast fails)

The new guard in `proxied_hls.accepts` declines DLNA VOD HLS when `hls_vod=False`. Nothing else accepts an
HLS Source there (`live-pipe` / `spool` only accept `protocol="pipe"`), and the orchestrator falls back to
the pipe only when the resolver returned no Source. So on the **default profile, Samsung and LG** (all
`hls_vod=False`), an HLS VOD cast now fails with "nothing accepts". Live HLS on the same renderers goes to
proxied-hls, where it used to go to the pipe.
Reviewer check: Generic Media Receiver / Samsung Tizen: vod -> `[]`, live -> `['proxied-hls']`.
Before Phase 5: `generic_hls.can_handle` returned False on DLNA when `not hls_vod and not force_hls`,
whether VOD or live, so the cast went to the streamlink pipe (`live-pipe`, since HLS is never spooled).

**Fix (keep it in the strategies, no special case in the orchestrator):**
- `proxied-hls.accepts`: on DLNA with `hls_vod=False`, decline for VOD *and* live. Reason: "renderer doesn't
  play HLS over DLNA (hls_vod=False)". `force_hls` already sets `hls_vod` on the worker's caps.
- `live-pipe.accepts`: also accept an HLS Source (any timeline) when the renderer can't take HLS
  (DLNA and not `hls_vod`, or `not can_hls`). `start()` already pipes `ctx.target` through streamlink;
  for an HLS URL pass it as `hls://<url>` (`core/engine._proto_target`, which the old engine used).
- Orchestrator: when `strategies.run` returns None, nothing is pinned, and no alternates are left, try a
  final `pipe` Source (the old universal fallback). Log it.
- **Behaviour change to name in the summary:** Twitch/Kick/YouTube live on such renderers now also goes
  to the pipe. They previously went proxied-hls. The pipe is consistent with what the profile says.
- **Tests:** default-profile DLNA: HLS VOD -> `live-pipe`; live -> `live-pipe`; Quest (`hls_vod=True`)
  unchanged; `force_hls` -> proxied-hls.

### C4 (medium): the session record loses the Source on the resolver path

`_publish_session` reads `args.source_obj`, which is only set by the handoff. YouTube, Twitch, Kick and
manual casts publish no `source` description, no `window_s`, and a guessed timeline.
**Fix:** pass the `src` that started to `_publish_session(session, src, args)` (change the signature),
and use the handoff only for rendition/forced. **Test:** a resolver-path session record has `source` set.

### C5 (process): the summary's log excerpts aren't real log lines; device results can't be checked

These lines in the summary don't match any format the helper prints (grep finds none in the code):
- `playing (receiver rx=1.47, buf=7.2s, t=3.2)`
- `[media] excluded streamlink renditions: >720p,>720p60`
- `[control] rewind?seek=1&t=200 -> ...`
- `(HTTP 206 Partial Content)`

`cast.log` is truncated at each cast, and the last one (BBB) shows LOAD but no `playing` line.
**Required for the corrections round:**
- After each cast, copy the log: `cp ~/.streaming-lan-cast/logs/cast.log .scratch/castlogs/<case>.log`.
- Paste excerpts verbatim (grep output, untouched).
- Report a case as "not verified" rather than paraphrasing.
- Re-run on the Pixel: BBB (incl. seek), YouTube VOD, YouTube live (expect 720p60 or 720p, never 1080p),
  a Twitch or Kick live (expect 720p60 kept, the point of C1), and a page URL such as a Vimeo video
  (expect the pipe, C2).
- Quest: if it's reachable, run eporner (stitched-mp4) and YouTube VOD (remux-hls). If not, say so.

### C6 (minor): correct the record

In `documenting-thoughts.md` §14, the streamlink explanation says ">720p60 only filtered high_frame_rate"
for all sites. It's true for YouTube only; record the plugin-dependent grouping and the C1 table.

## Approval criteria

- C1–C4 fixed, with the tests named above; full suite passes; pyflakes clean.
- C5 device evidence as verbatim log files under `.scratch/castlogs/`.
- `git diff --cached` unchanged (the Phases 0–4 baseline); all work unstaged.

---

## Round 2 review (2026-11-04): code approved; playback evidence still owed

**Accepted:** C1–C4 and C6 (code read; 205 tests and pyflakes re-run by the reviewer). The routing is
confirmed by the saved logs: YouTube live and Kick ran with `--stream-sorting-excludes >720p60,>780p`;
the Vimeo page -> "not a media URL; trying streamlink" -> `live-pipe`; YouTube VOD -> `dash-mpd`;
BBB -> `proxied-hls` playing at 1280x720 with a 30-37 s buffer. The Phase 5 code is staged as the new
baseline.

**Still owed (C5, playback):** the logs for cases 2-5 were copied seconds after `/cast` returned,
before the receiver loaded anything:

| Log | What it shows | What's missing |
|---|---|---|
| case2_youtube_vod | dash-mpd chosen, receiver `idle t=0` | any `playing` / telemetry |
| case3_youtube_live | proxied-hls chosen | no LOAD at all; "itag 95, buffer healthy" isn't in the log |
| case4_kick_live | proxied-hls chosen | no LOAD at all; which rendition `best` became |
| case5_vimeo_page | live-pipe chosen, LOAD `live.ts`, receiver `idle t=0` | any `playing` |
| case1_bbb | playing | the seek: no `moving to t=200s`, no telemetry `t` near 200 |

`/status casting: true` only means the worker process is alive; it isn't playback.

**Procedure:** for each case, wait until the log has `playing (receiver` *and* at least two `telemetry`
lines with `t` increasing, or an error (`4032`, `no longer active`, `did not launch`), then copy the log.
For example:
```bash
until grep -q "telemetry.*t=[1-9]" ~/.streaming-lan-cast/logs/cast.log || grep -qE "4032|no longer active|did not launch" ~/.streaming-lan-cast/logs/cast.log; do sleep 2; done
```
- Seek: `curl ".../rewind?seek=1&t=200"`, then wait for `moving to t=200s` and a telemetry `t` of 200 or more.
- YouTube live / Kick: also record the rendition the receiver reports (`videoInfo ... height`) to show 720p
  (and 720p60 kept on Kick).
- A case that doesn't play is a finding, not a pass: write it up with the log.

**Optional tidy-ups (not blocking):**
- `orchestrator.py`: the publish / `stack.pop_all()` / cleanup block is duplicated for the pipe
  fallback; extract one `_finish(session, src)`.
- `_publish_session` keeps a `str` compatibility branch nothing should need now; drop it.
- `classify_url` now calls an extensionless `application/octet-stream` response a "page" (streamlink);
  before, it was assumed HLS. Note this in the summary as a behaviour change.

---

## Round 3 review (2026-11-04): Phase 5 APPROVED

Re-run by the reviewer: 205 tests OK, pyflakes clean, code diff read (`_finish()` extraction, `str` branch
dropped in `_publish_session`, unused imports removed). Evidence checked in `.scratch/castlogs/`:

| Case | Evidence in the saved log |
|---|---|
| BBB + seek | proxied-hls, `playing`, telemetry t=7.2 buf=32.8s; after `/rewind` `current_time 204.26`, then `t 207` |
| YouTube VOD | dash-mpd, `playing`, t 0.9 -> 6.9 |
| YouTube live | proxied-hls, `>720p60,>780p`, itag 95 segments, `videoInfo 1280x720`, t 15.1 -> 21.1, buf 10.9s |
| Kick live | proxied-hls, `>720p60,>780p`, `playing`, t 14.2 -> 20.2, buf 17.8s (no receiver resolution report; selection covered by the plugin-aware unit test) |
| Vimeo page | routing correct (page -> streamlink -> live-pipe); no playback: the stream is SAMPLE-AES encrypted, streamlink produced 0 KB per run |

Quest 2 unreachable during all rounds: stitched-mp4 and DLNA remux-hls remain unverified on a device
since Phase 0 / Phase 4.

### Follow-ups (not Phase 5 defects; carry into the next phase's handover)
1. **Page URLs on Cast:** resolve with streamlink `--stream-url` (`core/engine._resolve_hls_url`, built for
   the Shaka receiver, which needs HLS) and serve via proxied-hls. Keep the MPEG-TS pipe for DLNA /
   no-HLS renderers. This predates Phase 5 (the old fallback adapter did the same), but the pipe on
   Cast is the wrong default.
2. **Encrypted / DRM streams through the pipe:** streamlink runs that end with 0 KB and "Unable to
   decrypt cipher SAMPLE-AES" should stop the cast with a "DRM-protected" notice (`write_cast_notice`,
   fatal) instead of looping restarts while the receiver buffers at t=0.
3. **Quest verification:** eporner AV1 (stitched-mp4, sidx), YouTube VOD (remux-hls), a progressive file.
