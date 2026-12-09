# Handover 7: Refactoring Site Abstractions and Pipeline (Eliminating If-Else Ladders)

**Project:** `streaming-lan-cast`  
**Document Series:** Handover `1-**` (Part 7)  
**For:** The Implementer  
**Status:** Implementation Specification & Phased Execution Plan  

---

## 1. Executive Summary & Problem Diagnosis

Rapid addition of site-specific features (YouTube, Kick, AstalaVR, FapHouse, Porntrex, Eporner) has introduced severe code smells and readability issues:
1. **The Seven-Layer Site Leak**: Site knowledge is scattered across `extension/background.js`, `extension/popup.js`, `control/server.py`, `control/qualities.py`, `drivers/cast.py`, `servers/hls_proxy.py`, `servers/dash_server.py`, `strategies/live_pipe.py`, `strategies/remux_hls.py`, and `media/probe.py`.
2. **Monolithic Control Flow in `control/server.py::_cast`**: A single **500-line method** with cascading `if/elif/else` ladders, mutable local variables, and mixed concerns (validation, locking, device peeking, ladder sorting, candidate probing, deobfuscation loops, and process launching).
3. **Extension-Backend Boundary Blur**: The extension currently attempts to make site-routing decisions (e.g. Kick live vs recording) rather than functioning as a pure authenticated observer.

---

## 2. Target Architectural Model

```mermaid
flowchart TD
    subgraph Extension ["Extension (Pure Observer)"]
        Sniff["HTTP Sniffer (webRequest)"]
        DOM["Declarative DOM Harvester"]
    end

    subgraph DaemonREST ["Control REST API (:9988)"]
        Describe["POST /describe"]
        CastEP["POST /cast"]
    end

    subgraph SitesLayer ["Site Intelligence Layer (sites/)"]
        SiteReg["SiteRegistry"]
        YT["YouTubePlugin"]
        Kick["KickPlugin"]
        Astala["AstalaPlugin"]
        Fap["FaphousePlugin"]
    end

    subgraph Pipeline ["Control Pipeline (control/pipeline.py)"]
        Pipe["CastPipeline"]
        S1["1. NormalizeRequestStage"]
        S2["2. DeviceResolutionStage"]
        S3["3. CandidateSelectionStage (CandidatePool)"]
        S4["4. SourceResolutionStage"]
        S5["5. TuningResolutionStage"]
        S6["6. WorkerSpawnStage"]
    end

    subgraph Strategies ["Transport Strategies (Pure Delivery)"]
        HLS["ProxiedHls"]
        File["SeekableFile / FileProxy"]
        TS["HlsTs"]
        DASH["DashMpd"]
    end

    Sniff & DOM --> CastEP
    CastEP --> Pipe
    Pipe --> S1 --> S2 --> S3 --> S4 --> S5 --> S6
    S3 -.-> SitesLayer
    S4 -.-> SitesLayer
    Describe -.-> SitesLayer
    S6 --> Strategies
```

---

## 3. Phased Implementation Plan

```mermaid
gantt
    title Refactoring Execution Timeline
    dateFormat  X
    axisFormat %d
    section Phase 1: Sites Layer
    SitePlugin Base & Registry           :p1_1, 0, 1
    Migrate Kick, YouTube, Astala, Fap  :p1_2, 1, 3
    Unit Tests (test_site_plugins.py)    :p1_3, 3, 4
    section Phase 2: CandidatePool
    Implement CandidatePool             :p2_1, 4, 5
    Extract ladder & deobfuscation logic:p2_2, 5, 6
    Unit Tests (test_candidate_pool.py) :p2_3, 6, 7
    section Phase 3: CastPipeline
    Pipeline Infrastructure & Stages    :p3_1, 7, 9
    Refactor _cast into 6 stages        :p3_2, 9, 11
    Unit Tests (test_cast_pipeline.py)  :p3_3, 11, 12
    section Phase 4: Strategy Purification
    Decouple strategies from sites      :p4_1, 12, 13
    Strategy verification suite         :p4_2, 13, 14
    section Phase 5: Extension Boundary
    Declarative DOM rules               :p5_1, 14, 15
    Refactor background.js & popup.js   :p5_2, 15, 17
```

---

### Phase 1: Unified Site Intelligence Layer (`sites/`)
**Goal:** Consolidate all site-specific code into modular `SitePlugin` classes. Zero modifications to strategy execution.

- **Task 1.1: Create base plugin contract**
  - File: `helper/streaming_lan_cast/sites/base.py`
  - Defines `SitePlugin` abstract base class:
    - `matches(url: str) -> bool`
    - `resolve_source(url, headers, caps, quality) -> Optional[Source]`
    - `deobfuscate_url(candidate_url: str) -> str`
    - `correct_probe_metadata(source: Source) -> None`
    - `resolve_live_or_recording(page_url: str, quality: str) -> Dict[str, Any]`
    - `refresh_stream_url(page_url: str, format_id: str) -> Optional[str]`
    - `default_site_allow -> List[str]`
- **Task 1.2: Implement `SiteRegistry`**
  - File: `helper/streaming_lan_cast/sites/registry.py`
  - Singleton registry that resolves plugins by URL or registrable domain.
- **Task 1.3: Implement concrete site plugins**
  - `helper/streaming_lan_cast/sites/kick.py`: Migrates `_kick_live` and `_kick_recording` from `servers/hls_proxy.py` and channel API logic from `drivers/cast.py`.
  - `helper/streaming_lan_cast/sites/youtube.py`: Migrates format refresh from `servers/dash_server.py` and rendition metadata from `control/qualities.py`.
  - `helper/streaming_lan_cast/sites/astala.py`: Migrates deobfuscation from `media/deobfuscate.py`.
  - `helper/streaming_lan_cast/sites/faphouse.py`: Migrates FlixCDN codec lie fix from `media/probe.py`.
  - `helper/streaming_lan_cast/sites/generic.py`: Fallback generic resolver.
- **Task 1.4: Refactor existing call sites to delegate to `SiteRegistry`**
  - `control/qualities.py`: Delegate `resolve_recording()` to `SiteRegistry.get(url).resolve_live_or_recording()`.
  - `servers/hls_proxy.py`: Remove inline `_kick_live` / `_kick_recording`; route to `KickPlugin`.
  - `drivers/cast.py`: Remove hardcoded Kick channel URL matches; route to `KickPlugin`.
- **Task 1.5: Verification & Tests**
  - Add `tests/test_site_plugins.py` testing each plugin in isolation.
  - Run existing test suite: `python3 -m unittest tests/test_resolvers.py tests/test_control_modules.py`.

---

### Phase 2: CandidatePool & Deobfuscator Extraction
**Goal:** Extract the 100-line candidate probing, ladder height ranking, AstalaVR deobfuscation, and verification loop out of `control/server.py`.

- **Task 2.1: Implement `CandidatePool`**
  - File: `helper/streaming_lan_cast/media/candidates.py`
  - Responsibilities:
    - Ingests page ladders (`{height: url}`), sniffed media URLs, and fallback URLs.
    - Orders rungs by device capabilities using `choose(page_src, dev_caps, quality)`.
    - Iterates candidates through `SitePlugin.deobfuscate_url()`.
    - Probes each candidate with `playlist_fetcher()` to eliminate 403 CDN URLs.
    - Returns `(chosen_url, source_obj)`.
- **Task 2.2: Verification & Tests**
  - Add `tests/test_candidate_pool.py`.
  - Verify that AstalaVR deobfuscation and ladder ranking work identically.

---

### Phase 3: `CastPipeline` in Control Server (Eliminate 500-line `_cast`)
**Goal:** Replace the monolithic procedural `_cast` method with a clean 6-stage pipeline.

- **Task 3.1: Pipeline Infrastructure**
  - File: `helper/streaming_lan_cast/control/pipeline.py`
  - Defines `CastContext`, `PipelineStage`, and `PipelineError`.
- **Task 3.2: Implement Stages in `helper/streaming_lan_cast/control/stages/`**
  - `normalize.py` (`NormalizeRequestStage`): Sanitizes URL, parses replay headers, verifies device lock.
  - `device.py` (`DeviceResolutionStage`): Peeks device from discovery cache, guards against unresponsive devices, resolves `DeviceProfile` & `DeviceCaps`.
  - `candidate.py` (`CandidateSelectionStage`): Uses `CandidatePool` to pick the best playable stream.
  - `source.py` (`SourceResolutionStage`): Resolves `Source`, checks DRM, translates error messages.
  - `tuning.py` (`TuningResolutionStage`): Validates strategy parameters, checks `[site_allow]`, loads saved presets.
  - `spawn.py` (`WorkerSpawnStage`): Serializes handoff file, spawns detached worker via `spawn_proxy()`, updates state manager.
- **Task 3.3: Refactor `control/server.py::_cast`**
  - Shrink `_cast` to:
    ```python
    def _cast(self, q):
        ctx = CastContext(request=q, http_handler=self)
        try:
            CastPipeline.default().execute(ctx)
            self._json({"ok": True, "state": ctx.session_snap})
        except PipelineError as e:
            save_failed_cast(ctx.cast_snap, reason=e.reason, error=e.message)
            self._json({"ok": False, "reason": e.reason, "error": e.message}, e.status_code)
    ```
- **Task 3.4: Verification & Tests**
  - Add `tests/test_cast_pipeline.py`.
  - Run full suite: `python3 -m unittest tests/test_control_modules.py tests/test_failed_cast_logging_and_retry.py`.

---

### Phase 4: Strategy Purification
**Goal:** Ensure delivery strategies are 100% agnostic to website origins.

- **Task 4.1: Clean `strategies/live_pipe.py`**
  - Remove `_is_youtube()` check and conditional `remux = _ffmpeg_bin()`.
  - Let `Source.needs_remux` or `Source.protocol == "pipe"` drive remuxing flags.
- **Task 4.2: Generalize `strategies/remux_hls.py`**
  - Generalize `_start_youtube_remux` into a multi-track multiplexer accepting generic video/audio streams.
- **Task 4.3: Decouple `servers/dash_server.py`**
  - Replace `_youtube_format_urls` with `plugin.refresh_stream_url()`.
- **Task 4.4: Verification & Tests**
  - Run `python3 -m unittest tests/test_strategies.py tests/test_hls_ts.py`.

---

### Phase 5: Extension Boundary Cleanup & Declarative Rules
**Goal:** Transform the Chrome extension into a site-agnostic observer.

- **Task 5.1: Declarative DOM Rules**
  - Expose `dom_rules` in `control/server.py` (`/settings` or `/ping` endpoint):
    - `download_selectors`: `["#dload a", "a[href*='/dload/']", "a[data-quality]"]`
    - `window_variables`: `["flashvars", "player_obj.flashvars"]`
    - `ignore_filename_patterns`: `["preview", "heatmap", "sprite", "thumb"]`
- **Task 5.2: Refactor `extension/background.js`**
  - Replace hardcoded DOM traversal with rule-driven querying.
- **Task 5.3: Refactor `extension/popup.js`**
  - Remove `SUPPORTED = ["kick.com", ...]`.
  - Replace custom Kick recording queries with generic `POST /describe` endpoint.
- **Task 5.4: Verification**
  - Manual verification on Kick, YouTube, and direct video sites.

---

## 4. Safety Constraints & Verification Gates

1. **Git Isolation**: Staged changes (`git diff --cached`) must remain untouched. All work is developed and verified in unstaged files.
2. **Wire Compatibility**: All REST API responses (`/status`, `/cast`, `/options`, `/devices`) must preserve exact key names and schemas for existing extension builds.
3. **Pacing & Privacy Safeguards**: Pacer windows (`max_ahead_s = 180`), bitrate drip, and VPN killswitches must not be modified or bypassed.
4. **Verification Gate**: Every phase must pass 100% of unit tests:
   ```bash
   python3 -m unittest discover tests/
   ```
