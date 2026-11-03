# Option B Implementation Plan: Zero-Dependency Typed Settings Architecture

## 1. Executive Summary

This plan outlines the architecture and execution strategy for **Option B: Zero-Dependency Typed Settings**. 

Rather than introducing heavy third-party dependencies like `Dynaconf` or compiled Rust extensions like `pydantic-settings` (which add packaging fragility and bloat to the Windows PyInstaller distribution), we build a modern, strongly typed configuration model using Python 3.10+ standard library `@dataclass(slots=True, frozen=True)` and `configparser`.

This architecture delivers:
* **Strong typing & validation**: Domain-specific immutable settings classes with type coercion and bounds checking.
* **Layered precedence**: `CLI arguments > Environment variables (SLC_*) > ~/.streaming-lan-cast/config.ini > Built-in defaults`.
* **Zero extra dependencies**: 0 KB added to the PyInstaller standalone Windows bundle.
* **Sub-millisecond startup**: Zero import lag (< 1ms cold start).
* **100% backward compatibility**: Preserves all existing constants and imports in `helper/streaming_lan_cast/config/`.

---

## 2. Domain Decomposition

Configuration is decomposed into four cohesive domains rather than a single flat dictionary:

```mermaid
classDiagram
    class AppSettings {
        +LoggingSettings logging
        +NetworkSettings network
        +PlaybackSettings playback
        +DeviceSettings device
        +Path token_dir
        +Path config_file
        +Path token_file
        +Path pid_file
        +load(ini_path, env_overrides)$ AppSettings
    }

    class LoggingSettings {
        +str level
        +Dict~str, str~ subsystems
        +Path log_dir
        +int max_bytes
        +int backup_count
    }

    class NetworkSettings {
        +int control_port
        +int proxy_port
        +int dmr_port
        +str bind_host
    }

    class PlaybackSettings {
        +str default_quality
        +int live_edge
        +int threads
        +str ringbuffer
        +bool low_latency
    }

    class DeviceSettings {
        +str default_tv
        +str profile
        +bool force_hls
        +int h264_max_height
        +str cast_app_id
    }

    AppSettings *-- LoggingSettings
    AppSettings *-- NetworkSettings
    AppSettings *-- PlaybackSettings
    AppSettings *-- DeviceSettings
```

---

## 3. Layered Priority & Type Coercion

The loader resolves settings using a strict four-layer precedence cascade:

```mermaid
flowchart TD
    CLI["1. CLI Explicit Overrides (--control-port, --quality, etc.)"] --> Winner["Resolved AppSettings (Frozen)"]
    ENV["2. Environment Variables (SLC_LOG_LEVEL, SLC_CONTROL_PORT, etc.)"] --> Winner
    INI["3. Persistent Config (~/.streaming-lan-cast/config.ini)"] --> Winner
    DEF["4. Hardcoded Factory Defaults"] --> Winner
```

### Type Coercion Rules:
* **Booleans**: `"true"`, `"1"`, `"yes"`, `"on"` $\rightarrow$ `True`; `"false"`, `"0"`, `"no"`, `"off"` $\rightarrow$ `False`.
* **Integers**: Coerced safely with fallback to default if malformed.
* **Strings**: Trimmed of whitespace; case normalized where appropriate (e.g. log levels to uppercase).
* **Subsystem Maps**: Comma-delimited `cast:DEBUG,pipeline:INFO` or individual INI keys converted to `Dict[str, str]`.

---

## 4. File Structure & Changes

We replace the single 73-line monolith `helper/streaming_lan_cast/config.py` with a modular package `helper/streaming_lan_cast/config/`:

1. **`helper/streaming_lan_cast/config/models.py`**:
   * Data classes: `LoggingSettings`, `NetworkSettings`, `PlaybackSettings`, `DeviceSettings`, `AppSettings`.
   * Enforces immutability (`frozen=True`) and memory compactness (`slots=True`).
2. **`helper/streaming_lan_cast/config/loader.py`**:
   * Functions: `load_settings()`, `parse_ini()`, `parse_env()`, `coerce_bool()`, `coerce_int()`.
   * Thread-safe cached singleton with explicit `reload_settings()` hook.
3. **`helper/streaming_lan_cast/config/__init__.py`**:
   * Backward-compatibility facade: Re-exports all legacy constants (`TOKEN_DIR`, `PIDFILE`, `HELPER_VERSION`, `NO_WINDOW`, `_H264_MAXH`, `LOG_DIR`, `DAEMON_LOG`, `CAST_LOG`, etc.).
   * Exports `AppSettings`, `get_settings()`, `reload_settings()`.
4. **Integration Updates**:
   * `core/logging.py`: Update `LogManager.setup()` to accept `LoggingSettings` or read from `get_settings().logging`.
   * `control/server.py`: Use `get_settings().network.control_port` as default.
   * `cli.py`: Integrate `AppSettings` into argument defaults.
5. **New Test Suite**:
   * `tests/test_settings.py`: Verifies loading, coercion, environment layering, `config.ini` parsing, and immutability.

---

## 5. Execution Steps

1. **Step 1**: Create `helper/streaming_lan_cast/config/models.py`.
2. **Step 2**: Create `helper/streaming_lan_cast/config/loader.py`.
3. **Step 3**: Convert `config.py` to `config/__init__.py` preserving 100% of existing symbols.
4. **Step 4**: Integrate with `core/logging.py`, `control/server.py`, and `cli.py`.
5. **Step 5**: Write comprehensive unit tests in `tests/test_settings.py`.
6. **Step 6**: Verify entire test suite (58+ tests), sync to runtime daemon, restart, and curl-test live endpoints.
