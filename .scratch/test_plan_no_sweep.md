# Test plan: can the Quest play without the size sweep? (2026-11-15)

Goal: a cast that reads segments in order near the playhead (what a browser player does) instead of first
reading the head of every segment (`stitched-mp4`, `hls-file`). Owner present; `/status` checked first;
Quest = 4XVR 192.168.50.62 over DLNA; owner's go-ahead before each Quest cast.

## T1. Does eporner offer an H.264 (TS) version? Owner in the browser, no cast
1. Open an eporner VR video. In eporner's player settings, turn **AV1 off**, then play it for a few seconds.
2. Open the extension popup on that tab (the quality list loads; nothing is cast).
3. Claude reads `daemon.log`: the `master: ... -> N (...)` and `stream: ... vcodec=` lines.
   - **Pass:** the master name has no `-av1` and `vcodec=avc` (or hevc) with TS segments (no `fmp4`).
   - **Fail:** still `-av1`/`fmp4` → for eporner the only route to 4XVR stays `stitched-mp4` (one sweep
     per video, sizes saved 7 days).
Nothing is fetched from the page by the daemon: the popup probes only the playlists the page itself loaded.

## T2. Does 4XVR play and seek a TS playlist through the proxy (`proxied-hls`)?
Each run: popup → pick the Quest → Tune → strategy **proxied-hls** → Cast. Then from the 4XVR bar:
let it play 20 s, seek to ~50 %, seek back to ~10 %, pause/resume.
| Run | Source | Why |
|---|---|---|
| T2a | BBB test stream (plain TS HLS) | baseline: does 4XVR take an HLS playlist at all, and seek in it |
| T2b | hanime (AES-128, `.html` segments) | 4XVR must decrypt itself (the proxy passes the key on) |
| T2c | aniwatch (PNG-wrapped TS) | the proxy strips the wrapper (hls-file doesn't, yet) |
| T2d | eporner H.264, only if T1 passed | the target case |
Evidence: `cast.log` positions (advance ≥ 10 s after each seek), the proxy's request log (segments
asked in order, no burst), the start time, and what the owner saw (seek bar, duration shown,
picture after a seek). Logs → `.scratch/castlogs/ns_T2a_bbb_quest.log` etc.

## Decision
- T2a–c pass → make `proxied-hls` the Quest's first choice for TS sources (drops the `hls-file` sweep),
  keep `stitched-mp4` only for fMP4-only (AV1/HEVC) sources.
- T2 fails on seek only → offer it in Tune as "no pre-read (seek may be limited)"; keep the default.
- T2a fails → 4XVR needs the single-file routes; the sweep stays, with saved sizes and lower concurrency.
