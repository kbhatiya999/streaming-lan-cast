# Handover 5: Browser Extension, Sniffing Engine, and UI

**Document Series:** Handover `1-**`  
**Status:** Placeholder  

---

## Overview
*This document will cover the Manifest V3 Chrome Extension client.*

### Topics to be Covered:
1. **Extension Architecture & Manifest V3**:
   - `manifest.json` permissions and declarations.
   - Background service worker lifecycle (`background.js`).
2. **Media Sniffing & Header Capture**:
   - URL matching patterns (`.m3u8`, `.mpd`, direct video extensions).
   - Replay header extraction (`Referer`, `Origin`, `User-Agent`, `Cookie`).
   - Communication with the local daemon via `X-LanCast-Token`.
3. **Popup and Options UI**:
   - Device discovery and selection dropdown.
   - Quality selection ladder.
   - Live tuning and strategy parameter controls.
   - Log viewing and connection status polling.
