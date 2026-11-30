# Flow-Preserving Architecture & Comprehensive File-Splitting Plan

This plan establishes the design principles, anti-pattern remediation strategies, and modular file-splitting blueprint for eliminating branching friction (`if/else`), primitive obsession (arbitrary values), and monoliths across `streaming-lan-cast`.

---

## 1. Architectural Principles: Zero-Branching & Linear Flow

```mermaid
flowchart TD
    subgraph Friction["Flow Friction (Current Anti-Patterns)"]
        F1["if kind == 'cast' / 'dlna' (Protocol Split)"]
        F2["if player is not None: (Defensive Null Checks)"]
        F3["arbitrary dicts & tuples (Primitive Obsession)"]
        F4["nested if-else pyramids (Cyclomatic Complexity)"]
        F5["1,894-line closure monolith (hls_proxy.py)"]
    end

    subgraph Solutions["Flow-Preserving Patterns"]
        S1["Polymorphism via BaseRemotePlayer & Drivers"]
        S2["Null Object Pattern (NullPlayer)"]
        S3["@dataclass(slots=True, frozen=True) & StrEnum"]
        S4["Guard Clauses (Early Bouncers) & Table Dispatch"]
        S5["Declarative AST Engine (servers/manifest/)"]
    end

    F1 -->|Eliminate via| S1
    F2 -->|Eliminate via| S2
    F3 -->|Eliminate via| S3
    F4 -->|Eliminate via| S4
    F5 -->|Decompose via| S5
```

### 1.1 Polymorphism over Protocol Conditionals
* **Problem**: Branching on `if kind == "cast": ... elif kind == "dlna": ...` in `control/launcher.py`, `cli.py`, and `control/server.py`.
* **Solution**: Callers only interact with `BaseRemotePlayer`. The concrete implementation (`CastPlayer` or `DlnaPlayer`) encapsulates protocol details. Adding future protocols (e.g. AirPlay) requires zero edits to calling code.

### 1.2 Null Object Pattern over Defensive `if x is not None:`
* **Problem**: Constant defensive checks before invoking playback operations.
* **Solution**: `NullPlayer` implements `BaseRemotePlayer` with safe no-op responses. The active player variable is never `None`, eliminating null checks entirely.

### 1.3 Dispatch Tables over `if/elif/elif` Ladders
* **Problem**: Control routing functions contain multi-branch `if/elif` ladders mapping HTTP actions to operations.
* **Solution**: Immutable dictionary dispatch tables provide $O(1)$ lookup with a default lambda fallback for unhandled commands.

### 1.4 Guard Clauses (Bouncer Pattern) over Nested Pyramids
* **Problem**: Functions nest conditionals 4–6 levels deep, pushing business logic to the far right.
* **Solution**: Invert conditions at the top of functions. Fail fast and return early, keeping the happy path flat and unindented.

### 1.5 Strongly Typed Models over Primitive Obsession
* **Problem**: Passing untyped dicts (e.g. `yt = {"kind": "vod", ...}`) and ambiguous tuples (e.g. `(True, "", "")`).
* **Solution**: Explicit `@dataclass(slots=True, frozen=True)` models and `StrEnum` instances ensure zero hidden keys, compile-time/IDE validation, and clear contracts.

### 1.6 Declarative AST over Monolithic Regex Filtering
* **Problem**: `servers/hls_proxy.py` (1,894 lines) processes M3U8 lines using mutable state and nested string regex replacements inside a giant closure.
* **Solution**: Object-oriented Abstract Syntax Tree (`ManifestAST`) where parsing, rewriting, and serialization are discrete, pure operations.

---

## 2. Anti-Pattern Inventory in the Codebase

| Anti-Pattern | File & Location | Current Implementation | Flow Impact | Target Solution |
| :--- | :--- | :--- | :--- | :--- |
| **Dual-Path Protocol Branching** | [`control/launcher.py:169`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/control/launcher.py#L169) | `if kind == "cast": cast_quit() elif kind == "dlna": soap()` | Breaks caller flow; caller must know device internals | `player.stop()` via `BaseRemotePlayer` |
| **Primitive Obsession (Dict)** | [`adapters/youtube.py:33`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/adapters/youtube.py#L33) | Returns freeform dict with 12 loose keys (`"v"`, `"a"`, `"ua"`, `"fmt"`, etc.) | Silent typos, no schema, callers guess keys | `YouTubeResolvedStream` dataclass |
| **Primitive Obsession (Tuples)** | [`core/engine.py:48`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/engine.py#L48), [`:253`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/core/engine.py#L253) | Returns `(bool, str, str)` and `(kind, is_vod, container, low_latency)` | Obscures return semantics; positional coupling | `ProbeResult` and `SourceClassification` models |
| **Closure Monolith (1,894 lines)** | [`servers/hls_proxy.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/servers/hls_proxy.py) | Defines classes (`_Resp`, `_UpstreamError`) and 40+ captured closure variables | Untestable in isolation, extreme cognitive load | Decompose into `servers/manifest/` package |
| **CLI Protocol Duplication** | [`cli.py:80-145`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/helper/streaming_lan_cast/cli.py#L80-L145) | Duplicate 60-line loops for `run_dlna` vs `run_cast` | Redundant error handling and session lifecycle | Unified `run_cast_session(args, player)` |
| **Mutable `args` Dumping Ground** | Across `adapters/` and `core/` | Injects arbitrary attributes: `args._header_cfg`, `args.port`, `getattr(args, "src_kind", "")` | Invisible state dependencies across call sites | Explicit parameter passing & session contexts |

---

## 3. Comprehensive File-Splitting Blueprint

```mermaid
graph TD
    subgraph HLS["servers/hls_proxy.py (1,894 lines)"]
        MAST["servers/manifest/ast.py\n(HlsTag, HlsSegment, ManifestAST)"]
        MREW["servers/manifest/rewriter.py\n(URL & Key rewriter rules)"]
        MVAR["servers/manifest/variants.py\n(Quality ladder & codec filters)"]
        MCRY["servers/manifest/crypto.py\n(AES-128 key caching & proxy)"]
        MPROX["servers/hls_proxy.py\n(Slim HTTP Proxy Handler ~200 lines)"]
    end

    subgraph DISC["control/discovery.py (353 lines)"]
        DMOD["control/discovery/models.py\n(DiscoveredDevice model)"]
        DCAST["control/discovery/cast.py\n(mDNS / Zeroconf worker)"]
        DDLNA["control/discovery/dlna.py\n(SSDP M-SEARCH UDP multicast)"]
        DREG["control/discovery/registry.py\n(Unified deduplicating cache)"]
    end

    subgraph DRIV["drivers/cast.py & dlna.py (686 lines)"]
        DPLAY["drivers/player.py\n(BaseRemotePlayer, ActionResponse, NullPlayer)"]
        DCPL["drivers/cast_player.py\n(CastPlayer implementation)"]
        DDPL["drivers/dlna_player.py\n(DlnaPlayer implementation)"]
        DCONN["drivers/cast_connection.py\n(Socket lifecycle & reconnect)"]
    end

    subgraph PIPE["servers/live_pipe.py (379 lines)"]
        PACE["servers/pipe/pacer.py\n(_TsPace clock synchronization)"]
        SPOOL["servers/pipe/spool.py\n(VodSpool circular disk buffer)"]
        LPIPE["servers/live_pipe.py\n(Slim HTTP chunked MPEG-TS handler)"]
    end

    subgraph TRANS["servers/transcode.py (450 lines)"]
        TPIPE["servers/transcode/pipeline.py\n(FFmpeg fMP4 segmenter execution)"]
        TFEED["servers/transcode/feeder.py\n(Source segment feeder thread)"]
        TSERV["servers/transcode/server.py\n(Slim local HLS server)"]
    end

    subgraph ENG["core/engine.py (339 lines)"]
        EPROB["core/probe.py\n(probe_stream, classify_source, models)"]
        EHDR["core/headers.py\n(parse_replay_headers, config file)"]
        EENG["core/engine.py\n(Adapter registry coordinator ~80 lines)"]
    end
```

---

## 4. Detailed Specification of Proposed Modules

### 4.1 Manifest Engine Split (`servers/hls_proxy.py` $\rightarrow$ `servers/manifest/`)
* **`servers/manifest/ast.py`**:
  * Classes: `HlsTag`, `HlsSegment`, `HlsVariant`, `ManifestAST`.
  * Pure AST parsing from text and deterministic serialization back to M3U8 string format.
* **`servers/manifest/rewriter.py`**:
  * Functional URL rewriter: transforms upstream segment and playlist URIs into local proxy paths with replay tokens.
* **`servers/manifest/variants.py`**:
  * Master playlist inspection: selects preferred quality variant, filters unsupported video codecs (preferring H.264), and formats variant metadata.
* **`servers/manifest/crypto.py`**:
  * Manages `#EXT-X-KEY` AES-128 URI rewriting, key download, in-memory caching, and proxy delivery.
* **`servers/hls_proxy.py` (Slimmed to ~200 lines)**:
  * Pure HTTP request handler dispatching `/live.m3u8`, `/master.m3u8`, `/key`, and `/seg` requests to the AST engine.

### 4.2 Discovery Split (`control/discovery.py`)
* **`control/discovery/models.py`**:
  * `@dataclass(slots=True, frozen=True) class DiscoveredDevice`: `id`, `name`, `host`, `port`, `kind`, `model`, `control_url`, `preferred`.
* **`control/discovery/cast.py`**:
  * Dedicated mDNS / Zeroconf listener discovering Chromecast and Google Cast devices.
* **`control/discovery/dlna.py`**:
  * Dedicated SSDP UDP multicast listener (`M-SEARCH urn:schemas-upnp-org:device:MediaRenderer:1`).
* **`control/discovery/registry.py`**:
  * Thread-safe cache merging and deduplicating devices by IP address, managing persistence in `cast-hosts.json`.

### 4.3 Drivers Split (`drivers/cast.py` & `drivers/dlna.py`)
* **`drivers/player.py`**:
  * `BaseRemotePlayer(ABC)`: Standard playback contract (`play`, `pause`, `stop`, `seek`, `set_volume`, `set_muted`, `get_status`).
  * `NullPlayer`: Safe fallback for idle/unassigned state.
* **`drivers/cast_player.py`**:
  * `CastPlayer(BaseRemotePlayer)`: Wraps `pychromecast` controller.
* **`drivers/dlna_player.py`**:
  * `DlnaPlayer(BaseRemotePlayer)`: Wraps UPnP SOAP AVTransport actions.
* **`drivers/cast_connection.py`**:
  * Low-level socket lifecycle, TLS negotiation, and background reconnect loop for Google Cast receivers.

### 4.4 Engine Modularization (`core/engine.py`)
* **`core/probe.py`**:
  * Probing logic (`probe_stream`, `classify_source`) returning typed `ProbeResult` and `SourceClassification`.
* **`core/headers.py`**:
  * Replay headers parser and secure owner-only (`0o600`) temporary config file generator.
* **`core/engine.py` (Slim coordinator)**:
  * Coordinates adapter resolution and launches the media server.

---

## 5. Phased Execution Roadmap

1. **Phase 4: RemotePlayer Driver Unification**:
   - Implement `drivers/player.py` (`BaseRemotePlayer`, `CastPlayer`, `DlnaPlayer`, `NullPlayer`).
   - Eliminate `if kind == "cast"` branches in `control/launcher.py`, `control/server.py`, and `cli.py`.
2. **Phase 5: Declarative Manifest AST Engine**:
   - Create `servers/manifest/` package (`ast.py`, `rewriter.py`, `variants.py`, `crypto.py`).
   - Slim down `servers/hls_proxy.py` from 1,894 lines to ~200 lines.
3. **Phase 6: Discovery & Engine Split**:
   - Split `control/discovery.py` into Cast/DLNA submodules.
   - Extract `core/probe.py` and `core/headers.py` from `core/engine.py`.
4. **Phase 7: Live Pipe & Transcode Modularization**:
   - Extract `servers/pipe/pacer.py` and `servers/pipe/spool.py`.
   - Extract `servers/transcode/feeder.py` and `servers/transcode/pipeline.py`.
