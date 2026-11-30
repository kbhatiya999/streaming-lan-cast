# Handover Summary: Strategy Merge, Request Tags & Site-Allow Architecture

## 1. Scope & Execution Summary
Implemented the complete strategy merge and safe-by-default architecture specified in `.scratch/handover_strategy_merge.md`:
- **Pacing Engine (§1e)**: Enforced single egress via `FetchClient` with mandatory `pacer`. `PlaybackClock` tracks renderer position (extrapolating between ticks with wall-clock fallback). `NullPacer` caps non-cast responses at 1 MB. Anti-circumvention test guarantees no bare `urlopen` or `requests.get` outside `FetchClient`.
- **Request Tags (§1a)**: Added `requests: str` and `requests_for(src)` across all strategies in `REGISTRY`. Strategies that read through the paced proxy (`hls-ts`, `transcode-h264`) declare `"player"`. `file-remux` and `remux-hls` declare `"reads-ahead"`. `direct-url` declares `"outside-vpn"` (governed strictly by `vpn_only`). `seekable-file` declares `"measures"`, dynamically downgrading to `"player"` when fMP4 segment sizes are cached in index.
- **Per-Site Allow Configuration (§1b, §1c)**: Added `[site_allow]` section to `config.ini` and `AppSettings.site_allow`. Validates allowed tags (`reads-ahead`, `measures`, `downloads`), logs warnings for invalid tags, and strictly rejects `outside-vpn`. `strategies.select()` skips unallowed strategies and halts pinned unallowed strategies without silent fallback. `strategies.run()` produces informative popup notices when a strategy is blocked by site-allow.
- **Removals and Trims (§2)**: Deleted `spool` (`Spool`, `VodSpool`, `make_vod_handler`, `VOD_SPOOL_DIR`). Removed HLS branch from `LivePipe.accepts` (routing HLS to `hls-ts`). Removed parallel `yt-dlp` download from `remux-hls`.
- **Merged `seekable-file` (§3)**: Unified `hls-file` (TS) and `stitched-mp4` (fMP4/sidx) under `SeekableFile` (`strategies/seekable_file.py`).
- **Backward-Compatible Aliasing (§4)**: Mapped `hls-file` -> `seekable-file`, `stitched-mp4` -> `seekable-file`, and `spool` -> `auto` in `strategies.get()`. Configured lazy migration of stored tuning combos in `core/tuning.py:get_tuning_combo()`.
- **Control Endpoints (§1d)**: Added authenticated `POST /site_allow` and `DELETE /site_allow` endpoints performing atomic updates to `config.ini` while preserving formatting and comments byte-identically.

---

## 2. Test Verification (§5a)
- **`tests/test_site_allow.py` (10/10 tests passed)**:
  1. All strategies in `REGISTRY` declare valid `requests` tags.
  2. `[site_allow]` parsing handles empty, multi-site, multi-tag, `www.`/subdomain matching, warns on `outside-vpn`, and ignores unknown tags.
  3. Safe default selection blocks unallowed strategies and enables `seekable-file` when `measures` is allowed.
  4. Pinned `seekable-file` fails when unallowed without fallback.
  5. Saved index sizes downgrade `seekable-file` to `"player"`.
  6. `live-pipe` rejects HLS while `hls-ts` accepts it.
  7. `remux-hls` starts no `yt-dlp` process.
  8. Aliases resolve properly and saved tuning combos are lazily migrated.
  9. `update_site_allow_config` preserves `config.ini` comments byte-identically.
  10. `direct-url` is refused when `vpn_only` is active regardless of `[site_allow]`.
- **Full Discovery Suite**:
  - `python3 -m unittest discover tests` executed 354 tests: **354 passed, 0 failed, 2 skipped** (100% pass rate).
