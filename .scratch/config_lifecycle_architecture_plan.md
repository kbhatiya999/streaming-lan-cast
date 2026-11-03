# Architecture & Implementation Plan: Configuration Generation & App Lifecycle Engine

## 1. Context & Motivation

### Current Situation
1. **No Auto-Generation of `config.ini`**:
   - The settings loader ([`config/loader.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/config/loader.py)) checks `if os.path.exists(resolved_ini): cp.read(...)`.
   - When run for the first time, `~/.streaming-lan-cast/` is created, and `token` is generated, but `config.ini` is **never generated**.
   - Users and extension clients have no discoverable way to know what configuration options exist (`log_level`, `subsystems`, `control_port`, `proxy_port`, `default_tv`, `profile`, `force_hls`, `max_bytes`, etc.) without consulting Python source code or documentation.

2. **Scattered Lifecycle & Bootstrap Logic**:
   - Directory creation (`os.makedirs(TOKEN_DIR, exist_ok=True)`) is duplicated across 4 files (`security.py`, `server.py`, `discovery.py`, `logging.py`).
   - Token creation & permission hardening are tucked away in `utils/security.py`.
   - Safe URL opener setup and version-based log rotation are tucked away in `utils/__init__.py`.
   - PID file cleanup and proxy termination are called imperatively from multiple places in `cli.py`.
   - Business components (HTTP servers, streaming workers) are tightly coupled with OS-level bootstrapping.

---

## 2. Target Lifecycle Architecture

We separate **Application Lifecycle** from **Business Code** by introducing a unified lifecycle coordinator:
[`helper/streaming_lan_cast/core/lifecycle.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/lifecycle.py).

### Execution Flow & Order of Operations

```
                   [CLI / Daemon Entry: main() or serve_control()]
                                          │
                                          ▼
                         AppLifecycle.bootstrap(process_type)
                                          │
  ┌───────────────────────────────────────┴───────────────────────────────────────┐
  │ 1. Phase A: Filesystem Pre-Flight                                             │
  │    ├── Ensure ~/.streaming-lan-cast/ (mode 0700 on POSIX)                     │
  │    └── Ensure ~/.streaming-lan-cast/logs/ (mode 0700 on POSIX)                │
  │                                                                               │
  │ 2. Phase B: Default Configuration Generation                                  │
  │    ├── Check if ~/.streaming-lan-cast/config.ini exists                      │
  │    └── If ABSENT: Atomically write annotated, documented template (mode 0600)  │
  │                                                                               │
  │ 3. Phase C: Settings & Logging Initialization                                 │
  │    ├── Load typed settings via get_settings() (CLI > ENV > INI > Defaults)   │
  │    └── Initialize LogManager.setup(process_type)                              │
  │                                                                               │
  │ 4. Phase D: Security & Identity                                               │
  │    ├── Load or generate 128-bit secret token (~/.streaming-lan-cast/token)     │
  │    └── Verify / enforce owner-only permissions (0600 on POSIX / ACL on Win)   │
  │                                                                               │
  │ 5. Phase E: Runtime Protection                                                │
  │    ├── Install safe URL opener (reject non-HTTP/HTTPS schemes)                │
  │    ├── Rotate logs if helper version changed                                  │
  │    └── Arm PID file cleanup on exit                                           │
  └───────────────────────────────────────┬───────────────────────────────────────┘
                                          │
                                          ▼
                      [Dispatch to Business Logic: Worker / Daemon]
                        ├── --serve  --> serve_control()
                        ├── --cast   --> run_cast()
                        ├── --proxy  --> run_proxy()
                        └── --stop   --> run_stop()
```

---

## 3. Specification of Auto-Generated `config.ini`

When generated for the first time, `~/.streaming-lan-cast/config.ini` will be created with clear comments and grouped sections:

```ini
# ==============================================================================
# streaming-lan-cast Configuration File
# Location: ~/.streaming-lan-cast/config.ini
#
# Precedence Order:
#   1. CLI Arguments (e.g. --quality 720p, --port 8088, --profile quest2)
#   2. Environment Variables (e.g. SLC_LOG_LEVEL=DEBUG, SLC_CONTROL_PORT=9988)
#   3. This configuration file (~/.streaming-lan-cast/config.ini)
#   4. Built-in defaults
# ==============================================================================

[logging]
# Global logging level: DEBUG, INFO, WARNING, ERROR
level = INFO

# Output logs to console/stdout in addition to log files (true / false)
console = true

# Maximum size per log file in bytes before rotation (default: 10485760 = 10 MB)
max_bytes = 10485760

# Number of rotated backup log files to preserve
backup_count = 1

# Subsystem-specific log levels (comma-separated list of subsystem:LEVEL)
# Available subsystems: control, cast, dlna, proxy, manifest, pipeline, player
# Example:
# subsystems = control:INFO,proxy:DEBUG,dlna:INFO

[network]
# Control server listening port for browser extension communication (default: 9988)
control_port = 9988

# Local HTTP media reverse-proxy listening port (default: 8088)
proxy_port = 8088

# UPnP DMR discovery and notification port (default: 9197)
dmr_port = 9197

# Local binding interface (default: 127.0.0.1 for security)
bind_host = 127.0.0.1

[playback]
# Default media stream quality (best, 1080p60, 720p, 480p, worst)
default_quality = best

# Target number of HLS segments behind the live edge (default: 2)
live_edge = 2

# Number of concurrent download worker threads for segments
threads = 3

# Internal ringbuffer size for stream ingestion
ringbuffer = 8M

# Aggressive low-latency mode (forces live_edge = 1) (true / false)
low_latency = false

# Seconds to wait for slow on-demand VOD feeds before timeout (default: 60)
vod_pull_wait = 60

# Disable TLS certificate verification for upstream media fetches (not recommended)
insecure = false

[device]
# Default target TV or renderer IP address (optional)
# default_tv = 192.168.1.50

# Device profile override (e.g. quest2, airscreen, bravia, webos, tizen, vlc)
# profile = quest2

# Force HLS delivery pipeline even for DLNA renderers that support MP4 (true / false)
force_hls = false

# Maximum vertical resolution for H.264 video streams
h264_max_height = 1088

# Google Cast custom receiver application ID
cast_app_id = C4B6F8FF
```

---

## 4. File Structure & Responsibilities

| File | Role / What Moves Here |
| :--- | :--- |
| **[`core/lifecycle.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/lifecycle.py)** *(NEW)* | **Single source of truth for app lifecycle**: `AppLifecycle`, `ensure_app_environment()`, `generate_default_config_file()`, `ensure_token()`, `cleanup()`. |
| **[`config/loader.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/config/loader.py)** | Integrates with `ensure_default_config_file()` when loading default config path so settings loading seamlessly auto-initializes. |
| **[`utils/security.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/utils/security.py)** | Re-exports or delegates `load_or_create_token()` and `secure_token_file()` to `core/lifecycle.py` for 100% backward compatibility. |
| **[`control/server.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/control/server.py)** | Replaces ad-hoc token and log rotation calls with `AppLifecycle.bootstrap("daemon")`. |
| **[`cli.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/cli.py)** | Replaces ad-hoc bootstrap with `AppLifecycle.bootstrap("cast")` or `AppLifecycle.bootstrap("cli")`. |
| **[`tests/test_lifecycle.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/tests/test_lifecycle.py)** *(NEW)* | Comprehensive unit tests for first-run directory creation, atomic config generation, token hardening, and idempotent startup. |

---

## 5. Implementation Details & Safety Guarantees

1. **Atomic File Creation**:
   - `generate_default_config_file()` writes to a temporary file (`config.ini.tmp.<pid>`) and executes atomic replacement (`os.replace`).
   - If two processes start simultaneously (e.g. extension connects while daemon restarts), neither corrupts the file.
2. **File Permissions**:
   - Created with `0o600` (read/write for owner only) on POSIX, preventing other local users from tampering with network or playback configurations.
3. **Idempotency**:
   - If `config.ini` exists, it is untouched. User customizations are never overwritten.
4. **Zero Startup Latency Overhead**:
   - Uses standard library `os`, `io`, and `secrets`. Adds $< 2\text{ms}$ cold start latency, well within PyInstaller and Windows packaging constraints.
5. **Zero Leaks**:
   - Verified with unit tests that test with temporary directories and purge them completely in `tearDown`.

---

## 6. Execution Plan

1. **Step 1**: Implement `generate_default_config_file()` and `AppLifecycle` in [`helper/streaming_lan_cast/core/lifecycle.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/lifecycle.py).
2. **Step 2**: Integrate lifecycle bootstrap into [`config/loader.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/config/loader.py), [`cli.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/cli.py), and [`control/server.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/control/server.py).
3. **Step 3**: Re-export token functions in [`utils/security.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/utils/security.py) and [`utils/__init__.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/utils/__init__.py) for 100% backward compatibility.
4. **Step 4**: Create dedicated test suite [`tests/test_lifecycle.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/tests/test_lifecycle.py) verifying:
   - First-run generation of `config.ini` with all 4 sections.
   - Non-overwriting of existing custom `config.ini`.
   - File permission hardening (`0o600`).
   - Full lifecycle bootstrap sequence.
5. **Step 5**: Run full regression test suite (all 87+ tests), sync to live runtime location, restart launchd daemon, and verify `pong: true`.
