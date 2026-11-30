# Deferred testing issues (parked so they don't block progress)

The owner's rule from 2026-11-07: reviews block only on correctness, safety (the owner's devices and
daemon state) and evidence that is fake or missing. Testing and tooling nits go here, and are picked up
when a phase touches that area or in a cleanup pass.

| # | Area | Issue | Why it's parked |
|---|------|-------|-----------------|
| T1 | receiver | `stats.lastError` isn't cleared on PLAYING (`docs/receiver/index.html:354`), so telemetry keeps showing the last `loading:` or error string for the whole session. | A receiver change needs an upstream deploy; harmless for outcomes. |
| T2 | receiver | `stats.stalls` only increments (`:353`) and never resets per LOAD, so it's cumulative per receiver page. Gate 1 runs show `stalls=2–4` at first play, which is startup BUFFERING events. | Same as T1. Reset per LOAD, or report a per-load delta, when the receiver is next touched. |
| T3 | playground | BBB on TestDevice takes ~23 s from LOAD to first play (20:56:26 → 20:56:49), with 2–4 buffering events. | Worth a look in the harness at Gate 2, not a blocker. |
| T4 | tests | `test_zz_isolation_check` skips its mtime diff while the real daemon is alive, so the leak proof is only strict when the daemon is idle. The path re-asserts always run. | Accepted trade-off. |
| T5 | playground | `_NEXT_WORKER_PORT` is in memory, so it restarts at 18100 after an app restart. | Safe now that stop quits the receiver. |
| T6 | playground | `check_device_idle` hardcodes the backdrop app ids (`CC1AD845`, `E8C28D3C`). | Fine for AirScreen/Chromecast; revisit for other receivers. |
| T7 | helper | `servers/manifest/crypto.py` `KeyCache`/`fetch_key` are dead code: keys go through `/p` like segments. | A cleanup pass. |
| T8 | helper | The proxy's content-type relabel keeps `application/octet-stream` for encrypted segments: the bytes can't be sniffed, and `ct or "video/mp2t"` keeps the non-empty octet-stream. | Check during the Quest AES-128 debugging (2026-11-07); may be relevant there. |
| T9 | tests | Running a single module (`python3 -m unittest tests.test_x`) isn't sandboxed: the bootstrap lives only in `test_00_isolation`, which discover imports first. Seen 2026-11-07: `tests.test_hls_ts` alone wrote `hls-ts: stream ended` into the real `daemon.log`. Full `discover -s tests` is isolated. | Restore a tiny `tests/__init__.py` that imports `test_00_isolation`'s bootstrap, or document "always use discover". |
- **T10** `playground/core.py wait()`: the outcome_result/evidence assignments are duplicated in the
  classifier fallback (harmless).
- **T11** the DLNA playing/stalled/failed rule lives in both `worker._dlna_telemetry_loop` (emits
  `outcome`) and `core.wait()` (derives it from telemetry). Pick one owner.
- **T12** `test_raw_dlna_session_creation` copies the MediaSession construction instead of driving the
  worker's `raw_dlna` branch, so it can't catch a regression there.
