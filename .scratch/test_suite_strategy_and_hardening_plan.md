# Test Suite Strategy & Hardening Plan: Signal Over Noise

## 1. Executive Summary & Philosophy

A test suite that tests trivial Python language features (like enum values or dataclass field assignment) creates maintenance drag without catching production bugs. Conversely, missing real protocol edge cases (like HTTP byte-range slicing or CDN error responses) leads to real-world casting failures on devices like Oculus Quest (4XVR) or Samsung Tizen TVs.

This plan defines the strategy to transition our test suite into a **high-signal, low-maintenance regression shield** by:
1. **Pruning trivial "tests for the sake of tests"** (enum identity, trivial dataclass `.to_dict()` keys).
2. **Filling 4 critical production blind spots** (HTTP Range 206/416 slices, upstream CDN faults, hostile/malformed manifests, and concurrent control state transitions).
3. **Establishing a strict Performance & Maintenance Budget** ($< 2.5\text{s}$ total runtime, zero process leaks, zero flakiness).

---

## 2. Test Invariant Rule

Every test in `streaming-lan-cast` must satisfy the **Production Impact Invariant**:

$$\text{Test Value} = \frac{\text{Probability of Production Regression} \times \text{User Impact of Failure}}{\text{Maintenance Burden of Test}}$$

| Category | Example | Action |
| :--- | :--- | :--- |
| **High Signal** | 64 KB pipe buffer deadlock under FFmpeg stderr bursts | **Keep & Protect** |
| **High Signal** | Base64 `+` corruption in HMAC token rewriting | **Keep & Protect** |
| **High Signal** | 1 MiB byte-range slice reading (HTTP 206 / 416) | **Add (Critical Gap)** |
| **High Signal** | Upstream CDN 403/404 error handling | **Add (Critical Gap)** |
| **Low Signal / Noise** | `SourceKind.LIVE.value == "live"` | **Prune / Consolidate** |
| **Low Signal / Noise** | `ActionResponse.to_dict() has key 'ok'` | **Prune / Consolidate** |

---

## 3. Current Test Suite Audit (64 Tests)

```
Total: 64 tests across 10 files (Runtime: 1.63s)
├── [Core Pipeline]      tests/test_pipeline.py          (7 tests)  --> HIGH VALUE (Deadlock & process supervision)
├── [Network Ports]      tests/test_network_ports.py     (4 tests)  --> HIGH VALUE (TIME_WAIT socket recovery)
├── [Manifest AST]       tests/test_manifest_ast.py     (11 tests)  --> HIGH VALUE (URL encoding, H.264 preference)
├── [DLNA Seeking]       tests/test_dlna_vod_seek.py     (7 tests)  --> HIGH VALUE (WatchPolicy, dropout patience)
├── [Settings Loader]    tests/test_settings.py          (6 tests)  --> HIGH VALUE (Layered precedence & frozen safety)
├── [Remote Players]     tests/test_remote_player.py     (8 tests)  --> HIGH VALUE (Unified contract, SOAP actions)
├── [Smart Logging]      tests/test_smart_logging.py     (8 tests)  --> HIGH VALUE (Heartbeat filters, rate limits)
├── [Platform Layer]     tests/test_platform.py          (5 tests)  --> MEDIUM VALUE (OS branching)
├── [Control Daemon]     tests/test_control_modules.py   (3 tests)  --> MEDIUM VALUE (State manager & launcher)
└── [Foundations]        tests/test_foundations.py       (5 tests)  --> LOW VALUE / TRIVIAL (Enum and model syntax)
```

---

## 4. Proposed Changes

### Phase A: Prune Trivial Tests
* Consolidate or prune [`tests/test_foundations.py`](file:///Users/myuser/Documents/Apps/streaming-lan-cast/tests/test_foundations.py). Replace trivial value checks with tests that verify behavioral edge cases (e.g., enum fallback on unrecognized strings).

### Phase B: Fill Critical Production Blind Spots

#### 1. HTTP Range Requests (206 Partial Content & 416 Unsatisfiable)
* **File**: `tests/test_http_ranges.py`
* **Why**: 4XVR (Oculus Quest 2) reads HLS segments in 1 MiB slices via `Range: bytes=0-1048575`. A single header bug or off-by-one error causes playback freeze or infinite buffer wheels.
* **Test Cases**:
  * `test_range_slice_parsing`: Parses standard and suffix range headers (`bytes=0-1048575`, `bytes=1048576-`, `bytes=-524288`).
  * `test_range_206_response_headers`: Asserts `Content-Range: bytes 0-1048575/total`, `Accept-Ranges: bytes`, and correct `Content-Length`.
  * `test_range_416_out_of_bounds`: Asserts HTTP 416 with `Content-Range: bytes */total` when requested offset exceeds total segment length.
  * `test_unranged_full_segment`: Asserts standard HTTP 200 when no `Range` header is provided.

#### 2. Upstream Faults & CDN Error Handling
* **File**: `tests/test_upstream_resilience.py`
* **Why**: Live streams frequently return upstream 404 (stale chunklist), 403 (expired token), or 503 (server overloaded). The proxy must cleanly relay status codes without crashing or hanging client sockets.
* **Test Cases**:
  * `test_upstream_404_propagation`: Upstream 404 returns HTTP 404 to receiver, logs once, does not crash.
  * `test_upstream_403_signature_expiry`: Upstream 403 triggers error reporting and sets `PROXY_ERR_FILE` diagnostic.
  * `test_upstream_timeout`: Network socket timeout closes gracefully with HTTP 504 Gateway Timeout.

#### 3. Hostile & Malformed Manifest Resilience
* **File**: `tests/test_manifest_resilience.py`
* **Why**: Web servers sometimes return an HTML login page or Cloudflare CAPTCHA instead of an M3U8 playlist. The manifest parser must fail safely without regex catastrophic backtracking.
* **Test Cases**:
  * `test_html_captcha_rejection`: Non-M3U8 HTML input is immediately classified as invalid.
  * `test_missing_extinf_durations`: Segments missing durations default gracefully to target duration rather than raising exceptions.
  * `test_empty_playlist`: Empty file or zero-segment manifest reports zero duration without dividing by zero.

#### 4. Thread-Safe Session Concurrency
* **File**: `tests/test_concurrency.py`
* **Why**: The Chrome extension often hammers the daemon with rapid concurrent `/status`, `/play`, and `/stop` requests during connection setup.
* **Test Cases**:
  * `test_concurrent_state_read_write`: 10 background worker threads reading and writing session state simultaneously without lock contention or data race.
  * `test_rapid_stop_relaunch_race`: Calling `stop` and immediately initiating a new `cast` does not leave orphaned proxy processes.

---

## 5. Performance & Maintenance Budget

| Metric | Target | Current Status |
| :--- | :--- | :--- |
| **Total Test Suite Runtime** | $< 2.5\text{ seconds}$ | **1.63 seconds** (64 tests) |
| **External Network Calls** | **0 (Zero)** | **0** (All mocked or loopback) |
| **Process Leaks** | **0 (Zero)** | **0** (All processes reaped) |
| **Temporary File Leaks** | **0 (Zero)** | **0** (Cleaned up in teardowns) |
| **Flakiness** | **0%** | **0%** |

---

## 6. Execution Order

1. **Step 1**: Prune trivial checks from `tests/test_foundations.py`.
2. **Step 2**: Implement `tests/test_http_ranges.py` (206/416 range slicing).
3. **Step 3**: Implement `tests/test_manifest_resilience.py` (malformed input, HTML captcha detection).
4. **Step 4**: Implement `tests/test_upstream_resilience.py` (upstream 404/403/timeout propagation).
5. **Step 5**: Run full test suite, verify runtime stays under 2.5s, sync, and commit.
