# Handover 4: Device Profiles, Quirks Normalization, and Player Drivers

**Document Series:** Handover `1-**`  
**Status:** Placeholder  

---

## Overview
*This document will cover physical device intelligence, hardware/software quirks profiles, and the unified player driver layer.*

### Topics to be Covered:
1. **Device Profiles & Quirks Registry**:
   - `DeviceProfile` schema and properties.
   - Profile resolution via model patterns and user overrides.
   - Specific device profiles:
     - AirScreen (Android WebView MSE demuxer limitations).
     - Oculus Quest 4XVR (query-clean URLs, fMP4 rejection, range slices).
     - Chromecast Hardware (Cast V2, DASH, and fMP4 capabilities).
     - Samsung Tizen and LG webOS (buffer ceilings and MIME types).
2. **Unified Player Drivers (`drivers/player.py`)**:
   - `BaseRemotePlayer` abstraction contract.
   - `DlnaPlayer` (UPnP AVTransport SOAP calls, transport state mapping).
   - `CastPlayer` (`pychromecast` integration, media controller channels).
   - `NullPlayer` null object implementation.
3. **Codec Negotiation & Warning System**:
   - Source vs. device codec intersection (`vcodecs`, `acodecs`).
   - Early warning notices and transcoding fallbacks.
