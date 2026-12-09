# Project Handover Documentation Series (1-**)

**Repository:** `streaming-lan-cast`  
**Location:** `docs/handover/`  

This directory contains the comprehensive technical handover documentation series for `streaming-lan-cast`. The documents are structured systematically to onboard engineers and maintainers into the system architecture, media pipelines, control daemons, receiver drivers, and testing methodologies.

---

## Handover Series Roadmap

| Index | Document | Status | Description |
|---|---|---|---|
| **1-01** | [`1-architecture-core-abstractions.md`](1-architecture-core-abstractions.md) | **Complete** | High-level 3-tier architecture, component roles, twelve core abstractions, pacing models, and lifecycle flows. |
| **1-02** | [`2-control-daemon-and-api.md`](2-control-daemon-and-api.md) | *Placeholder* | Control daemon REST API (`127.0.0.1:9988`), authentication, session state manager, queue handling, and process supervision. |
| **1-03** | [`3-stream-routing-and-strategies.md`](3-stream-routing-and-strategies.md) | *Placeholder* | Strategy registry, selection priority, request tags (`player`, `reads-ahead`, `measures`), site allowlist, and server implementations. |
| **1-04** | [`4-device-profiles-and-drivers.md`](4-device-profiles-and-drivers.md) | *Placeholder* | Receiver intelligence (`DeviceProfile`, `DeviceCaps`), hardware quirks normalization (AirScreen, Quest 4XVR, Tizen, Cast), and `RemotePlayer` driver implementation. |
| **1-05** | [`5-browser-extension-and-ui.md`](5-browser-extension-and-ui.md) | *Placeholder* | Manifest V3 extension, web request sniffer (`background.js`), interactive popup, options page, and live tuning schema. |
| **1-06** | [`6-testing-and-troubleshooting.md`](6-testing-and-troubleshooting.md) | *Placeholder* | Hermetic test suites, developer CLI tools (`daemon.py`, `probe-stream.py`, `dlna_cmd.py`), common failure modes, and debugging workflows. |
| **1-07** | [`7-refactoring-site-abstractions-and-pipeline.md`](7-refactoring-site-abstractions-and-pipeline.md) | **Handover Ready** | Refactoring specification for eliminating nested if-else ladders: `SitePlugin` architecture, `CastPipeline` stages, `CandidatePool`, strategy purification, and extension modularization. |

---

## Quick Reference to Core Architecture
For an immediate technical deep dive into the system architecture and all core abstractions, see **[`1-architecture-core-abstractions.md`](1-architecture-core-abstractions.md)**.
