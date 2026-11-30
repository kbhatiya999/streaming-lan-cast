# Sites, Sources, Strategies: fitting YouTube, Twitch and Kick without exceptions

Branch: `refactor/unified-media-engine`. Date: 2026-11-03.
Follows [delivery_architecture_plan.md](delivery_architecture_plan.md) (layers, ordered strategies,
fallback rules). This doc answers: where do sites go, and what are the "media types".

## 1. What the current code shows

`adapters/` registry, in priority order ([adapters/__init__.py](../helper/streaming_lan_cast/adapters/__init__.py)):
YouTube, Twitch, Kick, GenericFile, GenericHls, StreamlinkPipe.

| Adapter | Site-specific part | Delivery part |
|---|---|---|
| `twitch.py` (52 lines) | `_resolve_hls_url(page)` via streamlink, retry once | `make_hls_proxy` + bind + `ll=1` + local URL: **copy of generic HLS** |
| `kick.py` (66 lines) | same resolve; reads `fallback_media`, `dvr_media` | `make_hls_proxy(..., fallbacks, dvr_urls)` + `ll=1`: **copy of generic HLS** |
| `youtube.py` (297 lines) | `_resolve_youtube` via yt-dlp (live HLS master, or split video+audio URLs, codec choice); streamlink fallback | live: `make_hls_proxy`; VOD+Cast: `_make_dash_server`; VOD+DLNA: `_start_youtube_remux` + parallel full download + `_make_dir_server`; fallback: `make_hls_proxy` |
| `generic_hls.py` | none | `make_hls_proxy` |
| `generic_file.py` | none | `make_file_vod_handler`, or remux when the moov is at the end |
| `streamlink_pipe.py` | none | streamlink MPEG-TS pipe, or the VOD spool |

So the site adapters mix two jobs: **finding the media** (site-specific, small) and **serving it**
(generic, duplicated). Twitch and Kick need nothing special to serve; YouTube's "special" serving is
really about *its media shape* (separate audio and video), which other sites can also have.

## 2. The model

```
page URL + sniffed URLs
        │
        ▼
SITE RESOLVER        knows a website; outputs Sources. No serving code.
  generic (sniffer), youtube, twitch, kick
        │
        ▼
SOURCE               a typed description of media that can be fetched. No decisions.
  HlsSource | DashSource | FileSource | PipeSource
        │
        ▼
STRATEGY SELECTOR    (Sources, DeviceCaps, override) -> ordered [(strategy, source), ...]
        │
        ▼
STRATEGY             serves one Source type to the renderer; reports health
        │
        ▼
TRANSPORT DRIVER     DLNA / Cast
```

The rule that removes exceptions: **strategies consume Source types, never sites.** A site gets
special behaviour only by producing a Source with the right fields (or extra alternates), and the
generic strategies act on those fields.

## 3. Source types ("media types")

What the code already deals with, made explicit:

### HlsSource
A playlist (master or media).

| Field | Meaning |
|---|---|
| `url`, `variants` | playlist; for a master, the renditions with height/bandwidth/codecs |
| `kind` | `live`, `vod` (`#EXT-X-ENDLIST`), `event` |
| `segments` | `ts` or `fmp4` (`EXT-X-MAP`) |
| `audio` | `muxed` or `rendition` (separate `EXT-X-MEDIA TYPE=AUDIO` with URI) |
| `low_latency` | LL-HLS parts, or a source known to suit low-latency playback (today: hard-coded `ll=1` in twitch/kick/youtube) |
| `dvr` | recording/replay URLs that cover the past of a live stream (today: Kick's `dvr_media`, YouTube's replay window) |
| `byterange`, `encrypted` | `EXT-X-BYTERANGE`, `EXT-X-KEY` |

### DashSource
Media whose audio and video are separate files, described by an MPD (sniffed or built by us).

| Field | Meaning |
|---|---|
| `mpd_url` *or* `video` + `audio` | a site's manifest, or direct representation URLs with their index byte ranges (YouTube) |
| `kind` | `vod` or `live` |
| `vcodec`, `acodec`, `height` | per representation |

YouTube VOD is the main producer today, but any sniffed `.mpd` is also a DashSource.

### FileSource
One progressive file (mp4, webm, mkv, mov).

| Field | Meaning |
|---|---|
| `url`, `size`, `mime` | from a ranged probe |
| `faststart` | moov before mdat (Cast can't start a moov-at-end file) |
| `vcodec`, `acodec` | probed |

### PipeSource
Opaque bytes only a tool can produce (streamlink `--stdout`, yt-dlp to stdout). Last resort when the
site's protocol isn't one of the above, or a resolver can't give URLs.

### Common to all Sources

| Field | Meaning |
|---|---|
| `auth` | headers to replay (Referer, Origin, Cookie, UA), and `ip_bound` (`ip=` in a signed URL) |
| `expires_at` | from `expires=` / `expire=` |
| `refresh()` | the resolver's way to get a fresh URL for the same media (today: proxy `relink`, `_dash_url_refresher`) |
| `downloader` | optional: the resolver can download the whole media to a file fast (today: YouTube's parallel `yt-dlp` download) |
| `alternates` | other Sources for the same media, best first (e.g. YouTube live: streamlink-resolved, then official master) |
| `title`, `resolver` | for the card and the log |

## 4. Fitting each site

### Generic (sniffer)
Classifies sniffed URLs into HlsSource / DashSource / FileSource (`_classify_stream`, `_classify_source`
already do most of this). eporner, Mux, Apple samples all land here.

### Twitch
- Resolver: streamlink resolves the page to an HLS URL (as today), retried once.
- Output: `HlsSource(kind=live, low_latency=True, refresh=re-resolve)`.
- Serving: generic `proxied-hls` (or `live-pipe` for a renderer without HLS). **No Twitch strategy.**
- Twitch-only concerns stay in the resolver: streamlink options such as ad handling.

### Kick
- Resolver: streamlink resolve as today, plus the page's recording URLs.
- Output: `HlsSource(kind=live, low_latency=True, dvr=[recording URLs], alternates=[fallback_media])`.
- Serving: generic `proxied-hls`, whose replay-window feature reads `dvr`. **No Kick strategy.**

### YouTube

| YouTube state | Resolver output |
|---|---|
| live | `HlsSource(kind=live, muxed, low_latency=True)` from streamlink, **alternate** `HlsSource` from yt-dlp's official master (tested: the streamlink one plays on Cast, the official one stalled) |
| completed live (`was_live`, no DASH ladder yet) | `HlsSource(kind=vod)` (`#EXT-X-ENDLIST`); hypothesis, test before relying on it |
| normal VOD | `DashSource(video, audio, index ranges, refresh=yt-dlp, downloader=yt-dlp)`; codec choice by DeviceCaps (AV1 / H.264) |
| yt-dlp missing or failing | `HlsSource` from streamlink (today's fallback), or `PipeSource` |

Serving is generic:

- live -> `proxied-hls` (DVR window via `dvr`)
- VOD on Cast -> `dash-mpd` (works for any DashSource)
- VOD on DLNA -> `remux-hls` (ffmpeg copy of video + audio into one muxed stream; works for any
  DashSource), using `downloader` when present for free seek once the file lands
- URL expiry -> the strategy calls `source.refresh()`, whatever the site

**No YouTube strategy needed today.** What used to look YouTube-specific is "DashSource" plus the
optional `refresh` and `downloader` hooks.

### When a specialised strategy *is* justified

Allowed, under three conditions:

1. it consumes a Source type (it doesn't reach into a site's page itself);
2. no generic strategy can serve that Source, and adding a field wouldn't fix that;
3. it's named, lives in `strategies/`, declares `applies()`, and sits in the ordered list like any other.

Likely future case: if YouTube serves some videos only through a protocol yt-dlp can download but
not hand out as URLs, the resolver emits a `PipeSource` (yt-dlp to stdout), and a generic `pipe-*`
strategy serves it. Even then the site stays in the resolver.

## 5. Strategies by Source type

| Source | Strategies (selector filters by DeviceCaps and orders) |
|---|---|
| HlsSource | `direct-url`, `proxied-hls` (+ segment cache), `stitched-mp4` (VOD, fmp4, muxed), `live-pipe`, `transcode-h264` |
| DashSource | `dash-mpd` (Cast), `remux-hls` (DLNA), `remux-file` (later: one fMP4 file, e.g. AV1 to 4XVR) |
| FileSource | `direct-url`, `file-proxy` (ranges), `file-remux` (moov at end, for Cast) |
| PipeSource | `live-pipe` (live), `spool` (VOD, last resort: downloads all) |

## 6. Examples end to end

| Page | Device | Sources (resolver) | Ordered strategies |
|---|---|---|---|
| eporner AV1 | 4XVR | HlsSource vod fmp4 muxed av1, `auth=headers` | `stitched-mp4` -> `transcode-h264` |
| eporner H.264 | 4XVR | HlsSource vod ts muxed | `direct-url` -> `proxied-hls` |
| Twitch live | Cast | HlsSource live LL | `proxied-hls` |
| Twitch live | DLNA TV without HLS | HlsSource live LL | `live-pipe` |
| Kick live | Cast | HlsSource live LL + dvr | `proxied-hls` (Live/Start buttons via dvr) |
| YouTube live | Cast | HlsSource (streamlink) + alt HlsSource (official) | `proxied-hls[streamlink]` -> `proxied-hls[official]` |
| YouTube VOD | Cast | DashSource | `dash-mpd` |
| YouTube VOD | 4XVR | DashSource (H.264, or AV1 since 4XVR plays it) | `remux-hls` (H.264); AV1: `remux-file` later |
| site with mp4 file | 4XVR | FileSource | `direct-url` -> `file-proxy` |

## 7. Migration from today's code

Behaviour-preserving steps; each ends with a cast test.

1. **Add `core/source.py`** with the four Source dataclasses and common fields.
2. **Resolvers return Sources**: `resolvers/generic.py` (from `_classify_stream`/`_classify_source`),
   `resolvers/twitch.py` and `resolvers/kick.py` (their resolve parts, ~20 lines each),
   `resolvers/youtube.py` (`_resolve_youtube`, the live alternates, `refresh`, `downloader`).
3. **Strategies take a Source**: move serving out of the adapters:
   - `generic_hls.py` -> `strategies/proxied_hls.py` (reads `low_latency`, `dvr`, `alternates`)
   - YouTube DASH -> `strategies/dash_mpd.py`; YouTube remux -> `strategies/remux_hls.py`
   - `generic_file.py` -> `strategies/file_proxy.py` + `strategies/file_remux.py`
   - `streamlink_pipe.py` -> `strategies/live_pipe.py` + `strategies/spool.py`
4. **Selector** builds the ordered list (from the delivery plan) and replaces `ADAPTER_REGISTRY`.
5. **Delete** `adapters/twitch.py`, `adapters/kick.py`, and the serving half of `adapters/youtube.py`.
6. **New strategies** from the delivery plan (`stitched-mp4`, `direct-url`, segment cache) slot in
   without touching any resolver.

## 8. Open questions

- Does the extension need to know about Sources (to show "AV1 fMP4 / H.264 TS" per quality), or only
  the chosen strategy?
- Kick's `fallback_media` from the page: an `alternate` (another Source for the same media) or a
  proxy-internal retry? Proposed: alternates, so the switch is logged by the selector.
- YouTube post-live and throttling behaviour: untested; mark the fields as hypotheses until a cast
  proves them.
- `PipeSource` VOD (`spool`) downloads everything; keep only as the last resort, never for HLS
  (matches commit `8d681dd`).
