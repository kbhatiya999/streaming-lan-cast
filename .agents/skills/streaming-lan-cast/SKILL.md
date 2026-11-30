---
name: streaming-lan-cast
description: Architecture, Unified Media Engine, delivery strategies, queue modes (Append vs Playlist), and DLNA UPnP MediaServer for streaming-lan-cast.
---

# streaming-lan-cast

Architecture and media pipeline reference for the `streaming-lan-cast` project.

## 1. System Overview

`streaming-lan-cast` enables browser tabs, live streams (Twitch, Kick, YouTube), and video files (Progressive MP4, HLS, DASH, VR videos) to be cast to local network devices (Chromecast / Google Cast and DLNA / UPnP renderers such as Smart TVs and Oculus Quest 2 / 4XVR).

### Core Components
1. **Chrome Extension (`extension/`)**:
   - Manifest V3 browser extension.
   - Detects and sniffs streaming media requests (`.m3u8`, `.mpd`, `.mp4`), extracts DOM `<video>` / `<source>` ladder resolutions, and tracks player playback position.
   - Communicates with the local helper daemon via HTTP REST at `http://127.0.0.1:9988` authenticated by the `X-LanCast-Token` header.
2. **Control Server (`helper/streaming_lan_cast/control/server.py`)**:
   - Background HTTP daemon running on loopback port `9988` (`python -m streaming_lan_cast.cli --serve`).
   - Manages SSDP & mDNS device discovery (`/devices`).
   - Spawns and supervises detached proxy worker subprocesses for casting sessions (`/cast`).
   - Handles transport controls (`/stop`, `/rewind`, `/qualities`, `/status`, `/queue`).
   - Serves DLNA UPnP MediaServer (`servers/media_server.py`) for in-headset Network Share browsing.
3. **Unified Media Engine (`helper/streaming_lan_cast/core/`)**:
   - Central orchestration engine (`orchestrator.py`) that matches input sources against renderer capabilities (`caps`) and selects the optimal delivery strategy.
   - Resolvers (`resolvers/`): Extracts streams via site resolvers (YouTube, Twitch, Kick) and yt-dlp fallback.

---

## 2. Unified Media Engine & Delivery Strategies

Delivery strategies negotiate how media is served from the local helper to the receiver over HTTP/LAN. Strategies are defined in `helper/streaming_lan_cast/strategies/` and evaluated in priority order (`REGISTRY`):

| Strategy ID | Class | Protocol / Container | When Used & Description |
| :--- | :--- | :--- | :--- |
| `transcode-h264` | `TranscodeH264` | Any -> MPEG-TS | Triggered only when the target renderer cannot decode the source codec (e.g. AV1 video on a renderer supporting only AVC/H.264). Uses FFmpeg to transcode video to H.264 in real-time. |
| `seekable-file` | `SeekableFile` | HLS -> Monolithic Virtual File | finished HLS (TS segments or fMP4 segments with `sidx`) served as one monolithic seekable virtual file (`servers/hls_file.py` or `servers/hls_stitch.py`). Ideal for DLNA renderers whose native HLS players fail (4XVR on Quest). Aliases: `stitched-mp4`, `hls-file`. |
| `dash-mpd` | `DashMpd` | DASH (`.mpd`) | Rewrites DASH MPD manifests with origin resolution for native DASH renderers. |
| `remux-hls` | `RemuxHls` | Live pipe -> HLS | Remuxes live streams into growing HLS manifests. |
| `hls-ts` | `HlsTs` | HLS -> MPEG-TS Stream | Decrypts AES-128 HLS and stream-copies into a continuous MPEG-TS stream for quirky DLNA renderers whose HLS players wedge at 0:00 (e.g. 4XVR). Seeking re-casts at the new offset (`start_at`). |
| `proxied-hls` | `ProxiedHls` | HLS -> Reverse Proxy | Reverse proxy replaying sniffed auth headers, injecting CORS, filtering master playlists to device limits, and caching segments (`servers/hls_proxy.py`). Also powers multi-video **Append Mode**. |
| `file-remux` | `FileRemux` | Progressive MP4 -> HLS | Remuxes progressive MP4 files whose `moov` atom is at the end (non-fast-start) into HLS on the fly so Chromecast/DLNA receivers don't hang in "loading". |
| `file-proxy` | `FileProxy` | Progressive MP4 / WebM | Byte-range proxy with pacing (`servers/file_vod.py`). Relays `206 Partial Content` requests so renderers can scrub and seek, while replaying upstream CDN headers. Powers **Playlist Mode**. |
| `direct-url` | `DirectUrl` | Direct CDN URL | Direct handoff of public, unauthenticated CDN URLs directly to the device without local proxying (pinned only). |
| `live-pipe` | `LivePipe` | Streamlink Pipe | Universal fallback pipe streaming live MPEG-TS chunks with PCR clock tables. |

---

## 3. Queue Architecture: Append Mode vs Playlist Mode

The helper manages queued casting through `core/playlist.py` and `control/state.py`. The two queue modes have distinct architectural designs:

### 🔗 Append Mode ("Combines queue into 1 video")
- **Concept**: Merges all $N$ videos into **one continuous virtual timeline** ($T_{\text{total}} = \sum_{i=1}^{N} T_i$).
- **Timeline & Seeking**: Player displays cumulative duration (e.g. 18:31 + 25:58 = 44:29). Global timeline seeking allows scrubbing past 18:31 to jump directly into Video 2 using $O(\log N)$ binary search lookup (`get_item_at`).
- **Boundary Transition**: Zero-gap transition. As Video 1 ends, Video 2 plays immediately without closing the player, without re-negotiating DLNA AVTransportURI, and without resetting the timeline to 0:00.
- **Mechanism**:
  - Requires HLS `#EXT-X-DISCONTINUITY` concatenation (`AppendedPlaylist.generate_hls_manifest`).
  - Served via `proxied-hls` (`/stream.m3u8` or `/queue/combined.m3u8`).
  - Direct MP4 items are automatically remuxed into fast TS segments on the fly via FFmpeg stream-copy (`-c:v copy`).
  - Track navigation buttons (`⏮`, `⏭`) are hidden in the UI because the player treats the queue as a single master video.

### 📑 Playlist Mode ("Next/Prev track buttons")
- **Concept**: Treats each queue item as a **discrete, independent track** (Track 1 of $N$, Track 2 of $N$).
- **Timeline & Seeking**: Player displays only the native duration of the current active track (Track 1 shows 18:31; Track 2 shows 25:58). Seeking is constrained to the active track.
- **Boundary Transition**: When Track 1 finishes (or the user clicks Next Track), the DLNA controller sends `SetAVTransportURI` / `SetNextAVTransportURI` to load Track 2 (`/track/1/stream.mp4`) and restarts playback from 0:00.
- **Mechanism**:
  - Served via `file-proxy` (`make_file_vod_handler`) using `/track/{idx}/stream.mp4` endpoints, or discrete track manifests (`generate_track_manifest`).
  - UI displays active `Track X of N` status with active **Next Track (`⏭`)** and **Previous Track (`⏮`)** buttons.

---

## 4. UPnP / DLNA MediaServer (Network Share)

For in-headset VR playback (e.g. 4XVR on Oculus Quest 2), `servers/media_server.py` runs a lightweight DLNA MediaServer accessible under the headset's **Network** tab:

- **SSDP Discovery**: Announces `urn:schemas-upnp-org:device:MediaServer:1` on multicast `239.255.255.250:1900`.
- **ContentDirectory**:
  - Individual tracks: `http://<ip>:<port>/media/{idx}/stream.mp4` (with HTTP 206 byte-range streaming).
  - Append Mode combined stream: `http://<ip>:<port>/queue/combined.m3u8` (exposing item `🔗 0. All Videos Combined (Append Mode)` with cumulative DIDL duration).
- **Anti-Scraping Deobfuscation**: Calls `media/deobfuscate.py` to ensure AstalaVR / VR CDN URLs with swapped token characters authenticate properly and avoid HTTP 403 Forbidden.

---

## 5. Device Profiles & Quirks Engine

Renderer profiles in `core/profile.py` define hardware capabilities and quirks:

- **Oculus Quest (4XVR / VR Player)**:
  - `needs_clean_url=True`: 4XVR rejects URL query parameters like `?vod=1`.
  - `hls_fmp4=False`: 4XVR parser chokes on fMP4 playlists (`#EXT-X-MAP`).
  - `hls_prefer_ts=True`: Raw HLS can wedge at 0:00 after 3 segments; prefers raw progressive MP4 files (`file_fmp4=True`), stitched MP4 (`seekable-file`), or `hls-ts`.
  - `range_slice_bytes=1048576`: Reads files in 1 MiB Range slices.
  - `vcodecs={"avc", "hevc", "av1"}`: Decodes 4K/8K AV1 and HEVC.
- **Sony Bravia / LG webOS**: Prefers clean URLs; supports native HLS over DLNA with standard MPEG-TS.
- **Chromecast / Google Cast**: Prefers HTTPS or loopback LAN HTTP; supports native HLS and DASH.

---

## 6. Anti-Scraping Token Deobfuscation

Some streaming sites (e.g. AstalaVR) intentionally scramble media URLs in server-rendered HTML by swapping characters in the `token=` parameter before browser execution:
- **Algorithm**: `acc = 0x5b; for c in digits: acc += c; acc **= 4; swap(token[acc % len], token[(acc+1) % len])`.
- **Implementation**: `helper/streaming_lan_cast/media/deobfuscate.py` (`deobfuscate_astala_url`).
- Integrated into `extension/popup.js` (DOM reader), `control/server.py` (probe fallback), `servers/file_vod.py`, and `servers/media_server.py`.

---

## 7. Developer Tooling & Debugging

For developer CLI tools, smoke testing, stream probing, and diagnostic playbooks, refer to the **`streaming-lan-cast-debug`** skill (`.agents/skills/streaming-lan-cast-debug/SKILL.md`).
