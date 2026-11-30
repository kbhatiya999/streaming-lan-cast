# Plan: HLS strategies for DLNA renderers (4XVR on Quest 2)

Branch: `refactor/unified-media-engine` (local only). Date: 2026-11-03.

## 1. What the tests established

All tests: eporner video 18652336, 4XVR on a Quest 2, the Mac on the same LAN.

| # | Sent to 4XVR | Through the helper? | Result |
|---|---|---|---|
| 1 | H.264 HLS (MPEG-TS segments), CDN URL direct | no | plays, seeks; no memory error over 2+ min |
| 2 | H.264 HLS (MPEG-TS), via proxy (Mux sample) | yes | plays |
| 3 | AV1 HLS (fMP4 segments, `EXT-X-MAP`), CDN URL direct | no | **fails** (PLAYING 8 s, then NO_MEDIA_PRESENT) |
| 4 | AV1 HLS (fMP4), via proxy | yes | fails |
| 5 | H.264 HLS in fMP4 (Apple sample), via proxy | yes | fails |
| 6 | AV1 single mp4 (remuxed), 1080p and 2160p | file server | plays (1080p confirmed) |
| 7 | AV1 raw stitched file (init + segments, no remux, no index) | file server | **plays and seeks** |

Conclusions:

- **4XVR plays AV1.** The old "Quest 2 has no AV1 decoder" belief was wrong (now removed from the profile).
- **4XVR's HLS player can't play playlists of fMP4 segments**, whatever the codec, even fetched directly.
- **4XVR plays fMP4 as one file**, including the raw concatenation of init + segments, and seeks in it by byte range.
- **4XVR reads every resource in 1 MiB `Range` slices** (seen in tests 2, 6, 7 and the old branch).
- **Two network problems on the Mac's path to the CDN**, both already fixed in the working tree:
  - the ISP resets about half of new TLS connections to `*.eporner.com` (fixed with retries)
  - the proxy sent `Sec-Fetch-Site: cross-site` where a browser sends `same-site`; eporner answers that with a 302 to a decoy (fixed: compare registrable domains)
- **Lag sources**: the direct path has no read-ahead and meets the resets itself; the proxied path re-downloads
  the whole segment for every 1 MiB slice (about 6x the bytes for a 5 MB segment).

## 2. Already done (uncommitted, installed)

- `servers/hls_proxy.py`: same-site `Sec-Fetch-Site`; retries on connection resets; failure logging
  (cause, timing, server, HTML page title); redirect logging; per-request DEBUG log; no silent swallow of
  upstream errors.
- `drivers/dlna.py`: renderer state transitions logged.
- `adapters/generic_hls.py`: `_h264_sibling` and the AV1 codec-swap removed; AV1 HLS is ordinary HLS.
- `core/profile.py`: Quest profile lists `av1`. `tests/test_dlna_vod_seek.py` updated; 6 tests pass.

## 3. The three strategies

For an on-demand HLS source cast to a DLNA renderer that plays HLS (`can_dlna_hls_vod`):

| Strategy | When | What 4XVR gets |
|---|---|---|
| **A. Direct handoff** | MPEG-TS segments, and the CDN needs no headers from us | the CDN playlist URL itself |
| **B. Proxied playlist + segment cache** | MPEG-TS segments, CDN needs headers or direct fails | `http://mac:8088/live.m3u8`, segments via the proxy |
| **C. Stitched file** | fMP4 segments (`EXT-X-MAP`) and the renderer can't do fMP4 HLS | `http://mac:8088/video.mp4`, one virtual file |

Live HLS is out of scope: it keeps today's path.

## 4. Work items

### Step 1: profile flags (small)

`core/profile.py` `DeviceProfile` + `core/session.py` `DeviceCaps`:

- `dlna_hls_fmp4: bool = True`: renderer plays HLS whose segments are fMP4. Quest/4XVR: `False`.
- `dlna_direct_hls: bool = False`: renderer can be handed a CDN playlist URL directly. Quest/4XVR: `True`.
- Pass both through `DeviceCaps` like `can_dlna_hls_vod`.

### Step 2: segment cache + read-ahead in the proxy (strategy B, also feeds C)

New module `servers/segment_cache.py`, used by `hls_proxy.py`:

- `SegmentCache(fetch, max_bytes=96 MB, read_ahead=4)`.
- `get(url) -> bytes`: one CDN fetch per segment; concurrent requests for the same segment wait on the
  in-flight fetch instead of starting another.
- `prefetch(urls)`: background fetch of the next N segments (2 worker threads), skipping cached or
  in-flight ones.
- LRU eviction by total bytes; segments behind the playhead go first.
- The proxy keeps the playlist's segment order (from `_serve_m3u8`), so on a request for segment *n*
  it prefetches *n+1 … n+4*.
- The `/p` ranged path ([hls_proxy.py](../helper/streaming_lan_cast/servers/hls_proxy.py) around the
  `body = first + r.read()` block) answers slices from the cache instead of re-downloading.
- Unranged requests from receivers that stream (Cast) keep today's streaming behaviour; caching applies
  to VOD only (live segments are read once).
- Logging: one line per cast with hit rate and read-ahead depth; WARNING when a request waits on the
  CDN (a stall the buffer didn't hide).

### Step 3: stitched file (strategy C)

New module `servers/hls_stitch.py`:

- `StitchedMp4.open(playlist_url, hdr_map, quality)`:
  - fetch the playlist (master: pick the variant by quality, default highest bandwidth)
  - accept only: VOD (`#EXT-X-ENDLIST`), one `EXT-X-MAP`, no `EXT-X-BYTERANGE`, no `EXT-X-KEY`, no
    separate audio rendition; otherwise return `None` (caller falls back to strategy B)
- `measure()` in a background thread, started before the DLNA push:
  - size of each part by `HEAD` (fallback `GET Range: bytes=0-0` -> `Content-Range` total)
  - 16 parallel workers on a keep-alive session, retries on resets
  - cumulative offsets; total length; log `stitch: 567 parts, 2.4 GB, measured in 9.3s`
  - expected cost: ~567 HEADs at ~0.2 s / 16 workers, about 7-10 s
- `read(start, end)`: bisect the offsets to the first part, then serve slices from `SegmentCache`
  (Step 2), prefetching the following parts.
- Size mismatch (a fetched part differs from its measured size): WARNING with the part number.
- Handler `make_stitch_handler(stitched, tv)`: `GET`/`HEAD` on `/video.mp4`; waits for `measure()`
  (up to 30 s) before the first response; `200`/`206`/`416` with `Content-Length`, `Content-Range`,
  `Accept-Ranges: bytes`, `contentFeatures.dlna.org: DLNA_VOD_CF`; refuses clients other than the
  renderer (same rule as `file_vod.py`).
- DIDL: `didl_vod(local_url, title, "video/mp4")` (seekable, `DLNA.ORG_OP=01`).

### Step 4: strategy selection in `GenericHlsAdapter.prepare`

For DLNA + VOD + `caps.can_dlna_hls_vod`, after the playlist is classified:

1. **fMP4 segments** and `not caps.dlna_hls_fmp4` -> **C** (stitched file); if `StitchedMp4.open`
   returns `None`, fall back to B and log why.
2. **MPEG-TS segments**, `caps.dlna_direct_hls`, and a quick direct check passes -> **A**:
   - direct check: fetch the media playlist with no Referer/Origin/Cookie; if it returns a playlist,
     the renderer can fetch it too
   - hand over the media playlist URL (not a master), `didl_hls`, no local server
3. Otherwise -> **B** (proxied playlist, now with the cache).

- An override for testing: `SLC_DLNA_HLS_STRATEGY=direct|proxy|stitch` env var, or a `~/.streaming-lan-cast/dlna-hls-strategy`
  file like the earlier `yt-live-source` switch. Logged at cast start.
- Log the choice: `dlna: strategy stitch (fMP4 segments; renderer can't play fMP4 HLS)`.

### Step 5: the direct strategy's watch loop

With strategy A nothing runs on the Mac except the DLNA watch loop:

- keep `monitor()` (state transitions are logged now); no proxy, no caffeinate needed beyond it
- `/stop` sends DLNA `Stop` as today
- expiry: the CDN URL is signed (`expires=`); log its expiry time at cast start

## 5. Test plan (with you, on the headset)

Restart 4XVR between tests if it reports memory errors; rediscover its port (it changes on restart).

| Test | Source | Expect |
|---|---|---|
| T1 | H.264 TS urlset (`…,2160p,…`), default selection | strategy A; plays, seeks |
| T2 | same, forced `proxy` | strategy B; plays; compare lag with T1; log shows cache hits |
| T3 | AV1 urlset (`…,2160p-av1,…`), default selection | strategy C; plays, seeks to ~19:00 |
| T4 | AV1, seek far ahead then back | only the needed parts fetched; no full download |
| T5 | Mux TS sample (no headers needed) | strategy A |
| T6 | A Cast device (Pixel Fold) with any HLS | unchanged path (regression check) |

Offline checks before headset tests:

- unit tests for `StitchedMp4` (offsets, range-to-part mapping, 416 past the end, master variant pick,
  rejection of BYTERANGE/KEY/separate-audio playlists) with a fake fetcher
- unit tests for `SegmentCache` (single fetch under concurrency, LRU eviction, prefetch skip)
- local run of the stitch handler against the real eporner URL: bytes served for a range must equal the
  same range of the concatenated file from test 7

## 6. Open questions

- **4XVR memory error**: appeared once after a 2160p session; the 2+ minute direct H.264 retest showed none.
  Watch for it in T1-T4; if it recurs, note the strategy and the resolution.
- **Lag on direct (A)**: if T1 lags and T2 doesn't, make B the default for 2160p sources and keep A for
  lighter ones or as an opt-in.
- **Measuring cost for C**: if HEADs are slow or blocked on some CDN, fall back to measuring lazily (sizes
  of the first parts first) and starting playback before the total is known is not possible over DLNA
  (renderers need `Content-Length`), so the fallback is strategy B with a log line.
