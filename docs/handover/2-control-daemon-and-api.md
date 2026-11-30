# Handover 2: Control Daemon and REST API

**Document Series:** Handover `1-**`  
**Status:** Placeholder  

---

## Overview
*This document will cover the control server daemon running on `127.0.0.1:9988`.*

### Topics to be Covered:
1. **Daemon Architecture & Security**:
   - Loopback HTTP server (`ThreadingHTTPServer`).
   - Token authentication via `X-LanCast-Token` (`~/.streaming-lan-cast/token`).
   - VPN gate checks (`_vpn_gate`, `vpn_only`, `require_vpn`).
2. **REST Endpoints & Request Lifecycles**:
   - `/cast` and `/append` (casting initiation and queue management).
   - `/status` and `_CAST_SNAP_FIELDS` contract with the browser extension.
   - `/stop`, `/play`, `/pause`, `/seek`, `/rewind` (remote transport proxying).
   - `/devices` (SSDP and mDNS cache discovery).
   - `/options`, `/tune`, `/saved`, and `/attempts` (live strategy tuning).
   - `/logs/tail` and log streaming.
3. **Session Management & Process Supervision**:
   - `CastStateManager` lifecycle, state lock, and grace periods.
   - Worker subprocess spawning and detached process tree termination (`launcher.py`).
