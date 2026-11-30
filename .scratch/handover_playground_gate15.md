> **Update 2026-11-07:** the reviewer shipped this route into the helper as the strategy **`hls-ts`**
> (`strategies/hls_ts.py`, auto on the Quest via the new `hls_prefer_ts` profile flag; see thoughts §31).
> So **skip 1c** (no `x-hls-to-ts` experiment). R3 becomes "device Quest, strategy `hls-ts`" and H1 headless
> `hls-ts`. Treat `hls_ts.py` as code under review: report anything wrong with it as a finding.

# Handover: playground Gate 1.5: DLNA runs, a "Copy as cURL" import, and the `x-hls-to-ts` experiment

For: the implementer. Reviewer: Claude.

This runs **before Gate 2**. The owner moved it up on 2026-11-07, because a real site fails on the Quest
and the playground is meant to be where we fix it before porting.

Read first:
- `.scratch/playground_plan.md` §3.2 (DLNA and raw modes) and §3.5 (experiments);
- `.scratch/documenting-thoughts.md` §30 (the diagnosis).

The rules in `handover_playground.md` §0 still apply, with one change: reviews block only on
correctness, the safety of the owner's devices and state, and fake or missing evidence. Testing and
tooling nits go to `.scratch/deferred_testing_issues.md`.

## 0. The case this gate must make testable

**hanime.tv on the Quest (4XVR, DLNA, `192.168.50.62`) never plays.**
- **The source:** an HLS VOD media playlist, 129 segments of about 10–13 s, `#EXT-X-KEY:METHOD=AES-128`.
  - The segments are named `NNNN-….html` and come from several `*.htv-hydaelyn-0N.com` hosts.
  - It needs the `Cookie`, `Referer` and `User-Agent` headers.
- **What the daemon does:**
  - The only candidate is `proxied-hls`.
  - 4XVR fetches the playlist and exactly 3 segments (4,590,432 bytes every time), then reports PLAYING at
    `00:00:00 / 00:00:00` forever.
- **The reviewer has shown the proxy chain is correct.**
  - The key is 16 bytes.
  - Segment 1, decrypted with IV = sequence 0, is valid MPEG-TS: H.264 High 720p plus AAC LC.
  - So 4XVR's HLS player is what fails.
- **Also:** no HLS cast to the Quest has ever played in `attempts.json` (eporner and astalavr too).

**The hypothesis to test:** 4XVR plays the same content when it's sent as one continuous MPEG-TS stream.
- If so, Phase 7 gets a `repack-ts` route for HLS sources on DLNA devices whose HLS player is unreliable.
- If not, that's a finding too: then try `video/mp4` (fragmented) next.

## 1. Build

### 1a. DLNA device runs (plan §3.2)
- **What it does:** `spec.device` set to a DLNA renderer runs the real DLNA path: `cast_session`, then
  `DlnaDriver`, then `cli.run_player_session`, the same functions the daemon uses.
  - Find the AVTransport control URL the way the daemon does (`drivers/dlna._dlna_control_for` /
    discovery), not hardcoded.
  - Extend the drift guard so it also asserts that the DLNA path is called.
- **Telemetry:**
  - Poll `transport_state` and `position_info` every 2–5 s.
  - Write `telemetry` events `{state, t, dur}` with `t` in seconds, plus the proxy byte counters
    (`_PROXY_STATS`) as `bytes_served`.
- **What `wait()` decides:** for DLNA, `playing` means `t` advanced ≥10 s from its first non-zero value.
  - PLAYING with `t` stuck at 0 for 45 s means `stalled`, with evidence like
    `"renderer PLAYING, position 0:00 for 45s, N bytes served"`. That's exactly today's Quest symptom,
    and it must be classified that way, not as `playing`.
- **Stopping:** stop sends `Stop` to the renderer, and the `device_idle` event records the transport state
  afterwards. `STOPPED` or `NO_MEDIA_PRESENT` means idle. If the renderer can't be reached, record
  `idle: null` with the error.
- **Safety:**
  - Same as for Cast: check `/status` first. If the daemon is casting to that renderer, return 409
    unless `force`.
  - The Quest is the owner's own headset and is often in use, so never cast to it without the owner's
    go-ahead for that session. Ask the owner in chat, the way the reviewer does.
- **Telling the daemon apart from the playground:** the daemon's DLNA monitor may react when a playground
  run takes over the renderer.
  - Note in events whether the daemon was casting to it.
  - Never stop the daemon's session yourself.
- **Raw mode:** `spec.raw_dlna = {url, mime, didl?}` does SetAVTransportURI plus Play with hand-written
  metadata, with no strategy. It's useful for "does 4XVR accept protocolInfo X" checks.

### 1b. `POST /api/import/curl`: headers from the browser
- **Input:** `{"curl": "<text from DevTools ▸ Network ▸ right-click the .m3u8 ▸ Copy ▸ Copy as cURL>"}`.
- **Output:** `{url, headers}`, ready to go into a run spec.
- **Parsing:**
  - Use `shlex`.
  - Handle `-H/--header`, `-b/--cookie` (becomes a `Cookie` header), `-A/--user-agent`,
    `-e/--referer` and `--compressed` (ignored).
  - Handle both the bash and the cmd quoting that Chrome produces.
  - Drop the hop-by-hop and `sec-fetch-*`-free noise only if you know a reason. Otherwise keep all the
    headers: the proxy decides.
- **Secrets:**
  - The import response goes back to the caller and is never logged.
  - `spec.json` stays 0600.
  - `runs.jsonl` keeps only header **names**, as it does now.
- **Tests (hermetic):** Chrome bash cURL, Chrome cmd cURL, Firefox cURL, `-b` cookies, and a quoted
  header containing `;` and `=`.

### 1c. Experiment `x-hls-to-ts` (`playground/experiments/x_hls_to_ts.py`, plan §3.5)
A Strategy-shaped class plus `register(reg)`. The id is `x-hls-to-ts`; it's pin-only and never
auto-picked.
- **`accepts`:** `src.protocol == "hls"` (VOD or live), on a DLNA renderer.
- **`start`:**
  1. Start the helper's own HLS proxy with `servers/hls_proxy.make_hls_proxy(src.url, headers, …)`,
     **bound to 127.0.0.1**. Don't copy it.
     - It already handles the AES key, the `.html` segments, the browser-fingerprint retry on 403 and
       the multi-host segments.
     - Its `_foreign()` admits only `tv` or `127.0.0.1`, so a loopback bind is the clean way for ffmpeg
       to read it. Don't change the helper.
  2. Run ffmpeg:
     `ffmpeg -allowed_extensions ALL -allowed_segment_extensions ALL -extension_picky 0
     -i http://127.0.0.1:<p>/live.m3u8 -map 0:v:0 -map 0:a:0? -c copy -f mpegts pipe:1`
     - This decrypts and copies without re-encoding.
     - It already worked once against the daemon's proxy for this exact source: the reviewer spooled
       18 MB.
     - Use `_ffmpeg_bin()`.
  3. Serve the ffmpeg stdout as one continuous `video/mp2t` stream on the LAN IP, reusing
     `servers/live_pipe.make_handler`'s pattern or its DLNA headers (`transferMode.dlna.org: Streaming`,
     the `contentFeatures` with `DLNA_LIVE_CF`).
     - Start ffmpeg per GET, or tee to a small ring buffer so a renderer's HEAD/second GET works. Choose
       one, and say why.
  4. Return a `MediaSession` with `mime_type="video/mp2t"`, `is_vod=False` (no seek in this
     experiment), and `meta=didl(...)` from `drivers/dlna`.
- **Logging:** ffmpeg stderr goes to the run's `cast.log` (the first error lines at least), and segment
  and key fetches come through the proxy's own log lines.
- **Cleanup:** stopping the run kills ffmpeg and both servers. Put them in the process group, and use the
  session's `cleanups`.

## 2. Prove

### 2a. Hermetic tests
- The cURL parser (1b).
- `wait()` DLNA classification on synthetic events:
  - advance ≥10 s → `playing`;
  - PLAYING with t=0 for 45 s → `stalled`;
  - transport `STOPPED` before play → `failed`.
- The DLNA drift guard.
- `x-hls-to-ts.accepts`: hls on DLNA → yes; a progressive file → no; it's never in the auto plan.
- An ffmpeg command-builder test: the flags are present, and the headers never appear in argv (ffmpeg
  reads from the local proxy, so it needs none).

### 2b. The real case, with the owner present
The owner will give a fresh "Copy as cURL" of the hanime `.m3u8` request, because cookies expire.
Ask for it in chat when you're ready. Then, with the owner's go-ahead to use the Quest:

| Run | Spec | Expected | Evidence file |
|---|---|---|---|
| R1 baseline | device Quest, strategy `proxied-hls` | `stalled` (PLAYING, 0:00, about 4.6 MB) | `pg_g15_hanime_quest_proxied.log` |
| R2 existing pipe | device Quest, `caps_overrides: {"hls_vod": false}` (this makes the existing `live-pipe` accept HLS on DLNA: `strategies/live_pipe.py:46-49`) | either result; it's streamlink → TS with no new code | `pg_g15_hanime_quest_livepipe.log` |
| R3 experiment | device Quest, `experiment: "x-hls-to-ts"`, strategy `x-hls-to-ts` | **the question**: does `t` advance ≥10 s? | `pg_g15_hanime_quest_x_hls_to_ts.log` |
| H1 headless | no device, `x-hls-to-ts` | `local_url` serves TS; `ffprobe` shows h264 plus aac | `pg_g15_hanime_headless.log` |

For each run:
- the whole `cast.log`;
- the `events.jsonl` outcome line;
- the `device_idle` line after stop;
- the `curl`/Bruno command that produced it.

If R2 or R3 plays, say which one, and what the owner saw in the headset (owner confirmation counts as
evidence alongside `t`).

## 3. The write-up for Phase 7 (in the summary)
- **Which route worked:** R2 (streamlink pipe) or R3 (proxy → ffmpeg copy), or neither.
- **What it would take to port:**
  - a route `repack-ts`, input `fetch` (our proxy), transform `repackage`, output `ts`;
  - Traits: risk low; cost low (copy, no encode); startup and seek (none in this version).
- **The planner rule it implies:** a DLNA profile flag such as `hls_unreliable` or `prefer_ts_for_hls`
  for 4XVR, rather than lying with `hls_vod=False`.
- **Open questions:**
  - Seeking: a VOD could be seekable by restarting ffmpeg at `-ss`; that's Phase 8 territory.
  - Whether plain (unencrypted) HLS also fails on 4XVR: try BBB on the Quest with `proxied-hls` once.
    That decides whether the flag is about HLS in general or only AES.

## 4. Out of scope
- Any helper change. The 127.0.0.1 bind means you don't need one; if you find you do, propose it.
- The Gradio UI and the receiver harness (still Gate 2), and Bruno beyond one request per run above.

## 5. Acceptance
- 1a–1c built, with the 2a tests passing. Record the counts for both suites; pyflakes clean on the
  playground and tests.
- `git diff --cached` is unchanged.
- The R1–R3 and H1 evidence, with the Phase 7 write-up.
- The summary goes in `.scratch/handover_playground_summary.md` under "Gate 1.5", and the thoughts log
  continues from §31.
