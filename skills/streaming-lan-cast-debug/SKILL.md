---
name: streaming-lan-cast-debug
description: Developer CLI tools, smoke testing, stream probing, DLNA SOAP commands, and troubleshooting playbooks for streaming-lan-cast.
---

# streaming-lan-cast-debug

Developer CLI tools, diagnostics, and troubleshooting playbooks for the `streaming-lan-cast` project.

---

## 1. Developer CLI Scripts (`scripts/`)

This skill bundles executable developer tools in `scripts/`. Always invoke these scripts directly instead of generating ad-hoc Python snippets or raw curl requests:

```bash
# Executable paths via Antigravity installed skill:
.agents/skills/streaming-lan-cast-debug/scripts/<script>.py

# Or via source repository:
skills/streaming-lan-cast-debug/scripts/<script>.py
```

### 1. Daemon Management (`daemon.py`)
```bash
# Check daemon health, auth token, active cast, and discovered devices
.agents/skills/streaming-lan-cast-debug/scripts/daemon.py status

# Retry the last failed cast directly and monitor playback
.agents/skills/streaming-lan-cast-debug/scripts/daemon.py retry

# Deploy updated repo helper to ~/.local/share/ and restart the daemon
.agents/skills/streaming-lan-cast-debug/scripts/daemon.py restart

# View filtered logs (strips high-frequency polling spam to save tokens; use -c for cast.log)
.agents/skills/streaming-lan-cast-debug/scripts/daemon.py log -n 30
.agents/skills/streaming-lan-cast-debug/scripts/daemon.py log -c -n 30

# Stop any active cast session
.agents/skills/streaming-lan-cast-debug/scripts/daemon.py stop
```

### 2. End-to-End Cast Verification & Direct Retry (`test-cast.py`)
```bash
# Inspect parameters and error details of the last cast and last failed cast
.agents/skills/streaming-lan-cast-debug/scripts/test-cast.py --info

# Retry the last failed cast directly (re-casts with original headers/queue and monitors state)
.agents/skills/streaming-lan-cast-debug/scripts/test-cast.py --retry

# Start cast, wait for device PLAYING, and report startup latency
.agents/skills/streaming-lan-cast-debug/scripts/test-cast.py "https://www.youtube.com/watch?v=..."

# Run a quick 3-second smoke test and auto-stop
.agents/skills/streaming-lan-cast-debug/scripts/test-cast.py "https://www.youtube.com/watch?v=..." --stop-after 3
```

### 3. Stream Probing (`probe-stream.py`)
```bash
# Inspect format resolution, codecs, duration, and pipeline routing without casting
.agents/skills/streaming-lan-cast-debug/scripts/probe-stream.py "https://www.youtube.com/watch?v=..."
.agents/skills/streaming-lan-cast-debug/scripts/probe-stream.py "https://example.com/playlist.m3u8"
```

### 4. DLNA Renderer SOAP Control (`dlna_cmd.py`)
```bash
# Query playback state, TrackURI, and RelTime (auto-detects device)
.agents/skills/streaming-lan-cast-debug/scripts/dlna_cmd.py status

# Control playback directly via UPnP AVTransport
.agents/skills/streaming-lan-cast-debug/scripts/dlna_cmd.py play
.agents/skills/streaming-lan-cast-debug/scripts/dlna_cmd.py pause
.agents/skills/streaming-lan-cast-debug/scripts/dlna_cmd.py stop
.agents/skills/streaming-lan-cast-debug/scripts/dlna_cmd.py seek 00:05:00
```

---

## 2. Troubleshooting Playbooks & Diagnostic Matrix

### Playbook 1: HTTP 403 Forbidden / Anti-Scraping Token Errors
- **Symptom**: `fetch: HTTP 403 (text/html) from cdn...` or video refuses to play unless the user clicks play on the web page first.
- **Root Cause**:
  1. The CDN enforces hotlink protection requiring valid `Referer`, `Origin`, and `User-Agent` headers.
  2. The CDN enforces a byte-range request (rejects full GET without `Range: bytes=0-`).
  3. The website intentionally obfuscates media tokens in server-rendered HTML (e.g. AstalaVR character-swap).
- **Diagnostics**:
  1. Check token deobfuscation with `media/deobfuscate.py` (`deobfuscate_astala_url`).
  2. Verify headers passed to the proxy include `Referer` and `Origin`.
  3. Ensure `Range: bytes=0-` is supplied upstream even for initial HEAD/metadata probes.

### Playbook 2: Renderer Wedged at 0:00 (Oculus Quest / 4XVR)
- **Symptom**: Player reports `PLAYING` or `LOADING`, buffers 2-3 segments, but timeline stays frozen at `0:00`.
- **Root Cause**:
  1. 4XVR rejects fMP4 playlists (`#EXT-X-MAP`) over DLNA (`hls_fmp4=False`).
  2. 4XVR rejects URLs with query parameters like `?vod=1` (`needs_clean_url=True`).
  3. 4XVR's built-in HLS parser stalls on raw HLS (`hls_prefer_ts=True`).
- **Solution**:
  - Route through `seekable-file` (monolithic virtual MP4 with `sidx` box) or `file-proxy` (progressive MP4).
  - For live/growing streams, use `hls-ts` which repackages HLS into an unbroken MPEG-TS stream on the fly.

### Playbook 3: Append Mode Queue Not Combining
- **Symptom**: In Append Mode, only Video 1 plays, and playback halts after Video 1 finishes.
- **Root Cause**:
  1. The delivery strategy was set to `file-proxy` instead of `proxied-hls` because the profile rejected fMP4 HLS.
  2. `ProxiedHls.accepts()` rejected progressive MP4 items (`protocol == "file"`).
  3. `hls_proxy.py` attempted to read raw binary MP4 into a text string on playlist fetch.
- **Solution**:
  - Ensure `control/server.py` forces `proxied-hls` whenever `is_append_mode` is True and `len(queue_items) > 1`.
  - Verify `_serve_m3u8` delivers the multi-item `#EXT-X-DISCONTINUITY` manifest immediately.
  - Verify the FFmpeg remux watcher in `hls_proxy.py` continuously updates `item.segments` so all segments are available.

### Playbook 4: Network Share (MediaServer) Not Appearing in 4XVR
- **Symptom**: Headset cannot find "Streaming LAN Cast (Queue)" in the Network / UPnP tab.
- **Root Cause**:
  1. SSDP responder port conflict (multicast UDP `239.255.255.250:1900`).
  2. The server bound to loopback `127.0.0.1` instead of LAN IP (e.g. `192.168.1.15`).
- **Diagnostics**:
  - Run `curl -s http://127.0.0.1:9988/share` to inspect MediaServer status, host, and port.
  - Check device description: `curl -s http://<lan_ip>:<port>/desc.xml`.
  - Simulate UPnP browse:
    ```bash
    curl -s -X POST http://<lan_ip>:<port>/cds/action \
      -H 'Content-Type: text/xml; charset="utf-8"' \
      -H 'SOAPACTION: "urn:schemas-upnp-org:service:ContentDirectory:1#Browse"' \
      -d '<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body><u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1"><ObjectID>0</ObjectID><BrowseFlag>BrowseDirectChildren</BrowseFlag></u:Browse></s:Body></s:Envelope>'
    ```

### Playbook 5: Unsupported Codecs (AV1 / HEVC)
- **Symptom**: Black screen, audio only, or UPnP error `705 Cannot process the request`.
- **Diagnostics**:
  - Run `.agents/skills/streaming-lan-cast-debug/scripts/probe-stream.py <url>` to check video codecs.
  - Check device capabilities in `core/profile.py`. If the device cannot decode the stream codec, pin `strategy=transcode-h264`.
