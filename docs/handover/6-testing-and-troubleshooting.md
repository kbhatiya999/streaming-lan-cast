# Handover 6: Testing, Tooling, and Troubleshooting

**Document Series:** Handover `1-**`  
**Status:** Placeholder  

---

## Overview
*This document will cover testing strategies, developer management CLI scripts, and troubleshooting workflows.*

### Topics to be Covered:
1. **Automated Testing Suite (`tests/`)**:
   - Running hermetic unit tests via `python3 -m unittest`.
   - Test suites: foundations, remote player, pacer, orchestrator, strategies, and lifecycle.
   - Mocking device drivers and HTTP endpoints.
2. **Developer Skill CLI Tools**:
   - `daemon.py`: Health checks, auth token management, restart, and filtered logs.
   - `probe-stream.py`: Offline format probing and route resolution.
   - `test-cast.py`: Smoke testing and cast retry mechanics.
   - `dlna_cmd.py`: Direct UPnP SOAP inspection and playback control.
3. **Common Failure Modes & Debugging**:
   - Anti-bot 403 blocks and curl_cffi impersonation.
   - Demuxer and codec incompatibility errors.
   - Stalled playback and pacer window tuning.
   - VPN dropouts and killswitch behavior.
