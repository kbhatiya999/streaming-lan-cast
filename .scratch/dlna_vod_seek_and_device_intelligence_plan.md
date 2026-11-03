# Implementation Plan: DLNA VOD Seek & Device-Aware Codec Negotiation

This document details the architectural plan to incorporate on-demand HLS seeking over DLNA (`didl_hls`), AV1-to-H.264 rendition fallback (`_h264_sibling`), HTTP byte-range segment proxying, and device-driven `WatchPolicy` into `streaming-lan-cast`.

---

## 1. Problem & Context

* **The Breakthrough**: On modern DLNA renderers (e.g. Meta Quest 2 running 4XVR, Kodi), serving an authenticating `.m3u8` playlist with `didl_hls` metadata (`application/vnd.apple.mpegurl`) allows the device's native player to scrub and seek through VOD content instead of playing an unseekable MPEG-TS live pipe.
* **The Device Quirk Gap**:
  1. **Legacy DLNA TVs**: Older DLNA renderers (Samsung NetCast, basic UPnP sets) do not support `.m3u8` playlists; they choke unless served a continuous MPEG-TS pipe (`StreamlinkPipeAdapter`) or direct file proxy (`GenericFileAdapter`).
  2. **Hardware Codec Wall**: The Meta Quest 2 has no hardware AV1 decoder. When a source provides AV1 segments, 4XVR aborts playback unless swapped to an H.264 rendition.
  3. **Byte-Range Segment Reading**: 4XVR requests segments in 1 MiB slices (`Range: bytes=0-1048575`). Without HTTP 206/416 range handling, the proxy resends the first 3 seconds of the segment repeatedly.
  4. **Watchdog Loop Misclassification**: In an on-demand playlist, user pauses (`PAUSED_PLAYBACK`) and timeline seeks must not trigger false dropout re-pushes.

---

## 2. Architecture & Design

```mermaid
flowchart TD
    subgraph Profile["1. Device Intelligence (core/profile.py & session.py)"]
        DP["DeviceProfile: Oculus 4XVR"]
        DP --> Caps["DeviceCaps\n* can_dlna_hls_vod: True\n* supported_codecs: {'avc', 'h264', 'aac'}\n* watch_policy: RELAXED_SEEKABLE"]
    end

    subgraph Adapter["2. Adaptive Delivery (adapters/generic_hls.py)"]
        Caps --> Check{"Is DLNA & VOD?"}
        Check -->|can_dlna_hls_vod=True| HLSVod["Serve Proxied HLS Playlist\n* didl_hls(url, title)\n* Codec swap: AV1 -> H.264 sibling"]
        Check -->|can_dlna_hls_vod=False| LegacyPipe["Fallback to StreamlinkPipe\n(Continuous MPEG-TS)"]
    end

    subgraph Monitor["3. Watch Policy (drivers/dlna.py)"]
        HLSVod --> WP["WatchPolicy.RELAXED_SEEKABLE\n* Active: PLAYING, TRANSITIONING, PAUSED_PLAYBACK\n* Patience: 16s"]
        LegacyPipe --> WPLive["WatchPolicy.STRICT_LIVE\n* Active: PLAYING, TRANSITIONING\n* Patience: 6s"]
    end
```

---

## 3. Concrete Module Implementation Tasks

### 3.1 `core/profile.py` & `core/session.py` (Device Intelligence & WatchPolicy)
* Define `WatchPolicy` dataclass:
  ```python
  @dataclass(slots=True, frozen=True)
  class WatchPolicy:
      active_states: Tuple[str, ...]
      dropout_patience_seconds: float
      allow_external_pause: bool
  ```
* Provide predefined policies:
  * `WatchPolicy.STRICT_LIVE`: active on `("PLAYING", "TRANSITIONING")`, 6s timeout, no pause.
  * `WatchPolicy.RELAXED_SEEKABLE`: active on `("PLAYING", "TRANSITIONING", "PAUSED_PLAYBACK")`, 16s timeout, pause allowed.
* Update `DeviceProfile`:
  * `can_dlna_hls_vod: bool = False` (Conservative default for legacy TVs).
  * `requires_segment_ranges: bool = False`
  * `supported_codecs: frozenset[str] = frozenset({"avc", "h264", "aac"})`
  * `watch_policy: WatchPolicy = WatchPolicy.STRICT_LIVE`
* Register device profile for Oculus / 4XVR:
  * Name: `"Oculus 4XVR"`
  * Model patterns: `["4xvr", "oculus", "quest"]`
  * Flags: `can_dlna_hls_vod=True`, `requires_segment_ranges=True`, `supported_codecs=frozenset({"avc", "h264", "aac"})`, `watch_policy=WatchPolicy.RELAXED_SEEKABLE`.
* Update `DeviceCaps` and `MediaSession`:
  * Pass `watch_policy` from caps to `MediaSession`.

### 3.2 `drivers/dlna.py` (DIDL HLS Metadata & Policy-Driven Monitor)
* Implement `didl_hls(playlist_url: str, title: str) -> str`:
  * Upnp class: `"object.item.videoItem"`
  * Protocol info: `"http-get:*:application/vnd.apple.mpegurl:*"`
* Update `DlnaDriver.monitor()`:
  * Use `session.watch_policy.active_states` and `session.watch_policy.dropout_patience_seconds` instead of inline hardcoded conditions.

### 3.3 `adapters/generic_hls.py` (HLS VOD DLNA Delivery & Codec Swap)
* Implement `_h264_sibling(url: str, hdr_map: dict) -> str`:
  * Probes CDN siblings named without `.av1` (e.g. `1080.av1.mp4.m3u8` $\rightarrow$ `1080.mp4.m3u8`).
  * Verifies `#EXTINF` existence and confirms the sibling is not AV1 via `_hls_video_codec`.
* In `GenericHlsAdapter.can_handle()`:
  * If target is DLNA and `src_vod` is True:
    * Check `caps.can_dlna_hls_vod`. If device does not support DLNA HLS VOD, return `False` so it falls back cleanly to `StreamlinkPipeAdapter`.
* In `GenericHlsAdapter.prepare()`:
  * If `caps.can_dlna_hls_vod`:
    * If source codec is AV1 and device lacks AV1 support:
      * Swap to `_h264_sibling` if available.
    * Use `didl_hls(local_url, title)` for metadata.
    * Set `session.watch_policy = WatchPolicy.RELAXED_SEEKABLE`.

---

## 4. Verification & Testing Plan

1. **`tests/test_dlna_vod_seek.py`**:
   * Test `didl_hls` metadata string formation (`application/vnd.apple.mpegurl`).
   * Test `WatchPolicy` attributes and state transitions.
   * Test `DeviceProfileRegistry` resolves Oculus 4XVR and sets `can_dlna_hls_vod=True`.
   * Test `_h264_sibling` URL transformation and fallback behavior.
   * Test `GenericHlsAdapter.can_handle` returns `False` for legacy DLNA TVs on VOD HLS so fallback pipe handles it, and `True` for 4XVR.
2. **Regression Verification**:
   * Run entire test suite (`PYTHONPATH=. python3 -m unittest discover tests`).
3. **Runtime Deployment**:
   * Rsync to `~/.local/share/streaming-lan-cast/streaming_lan_cast/`.
   * Restart launchd daemon and verify status.
