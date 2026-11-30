# Handover 3: Stream Routing, Delivery Strategies, and Media Servers

**Document Series:** Handover `1-**`  
**Status:** Placeholder  

---

## Overview
*This document will cover the media stream negotiation engine, strategy priority registry, request tags, and local HTTP proxy servers.*

### Topics to be Covered:
1. **Strategy Registry & Selection Priority**:
   - `REGISTRY` walk and `accepts()` evaluation.
   - Pinned strategy behavior and forced overrides.
2. **Delivery Strategies**:
   - `TranscodeH264`: FFmpeg real-time transcoding for unsupported codecs.
   - `SeekableFile`: Unified seekable virtual file delivery for fMP4 and TS HLS.
   - `DashMpd`: Dynamic DASH MPD manifest proxying.
   - `RemuxHls`: Remuxing split YouTube streams into unified HLS.
   - `HlsTs`: Progressive single-stream MPEG-TS conversion.
   - `ProxiedHls`: Playlist segment proxying with header replay.
   - `FileRemux`: MP4 moov atom repositioning.
   - `FileProxy`: Paced byte-range proxy for direct files.
   - `DirectUrl`: Direct CDN handoff and VPN guard.
   - `LivePipe`: Streamlink stdout pipe remuxer.
3. **Pacing and Site Policies**:
   - Request tags (`player`, `reads-ahead`, `measures`, `downloads`).
   - Configuration via `[site_allow]`.
   - `PlaybackClock` and `Pacer` throttling implementation.
4. **Local Media Servers (`servers/`)**:
   - Port collision fallback (`bind_with_fallback`).
   - `FetchClient` upstream client and TLS impersonation fallback.
