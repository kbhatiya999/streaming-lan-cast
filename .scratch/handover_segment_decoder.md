# Handover: one segment decoder (SegmentFormat + media/segment.py)

For: the implementer. Reviewer: Claude.
Reviews block only on correctness, safety (the owner's devices and state) and fake or missing evidence.
Testing nits go to `.scratch/deferred_testing_issues.md`. The usual rules apply: work on the current branch,
never commit, leave `git diff --cached` untouched, check `/status` before restarting the daemon or casting,
and get the owner's go-ahead before any cast to the Quest. Thoughts log: continue in
`.scratch/documenting-thoughts.md`; summary at the end of this file's "Report" section, in a new
`.scratch/handover_segment_decoder_summary.md`.

## 0. Why

Sites disguise HLS segments, and each server that fetches segments knows a different subset of the
tricks. The latest failure: aniwatch on the Quest (2026-11-08 15:17, your own diagnosis).
- Its TS segments carry a 252-byte PNG in front (`image-named segment ... -> ts@252`).
- The daemon picked `hls-file`, which lays the stream out as one file but **doesn't strip the wrapper**.
  Every segment then puts 252 bytes of PNG into the TS, and 4XVR sat PLAYING at 0:00.
- `proxied-hls` would have stripped it, because the proxy does.

| Trick | Where now | Who has it |
|---|---|---|
| Detect a wrapper (find where media starts) | `media/probe.py:130` `media_signature()` | the probe, **only for image-like names** (`probe.py:333`) |
| Strip the wrapper | `servers/hls_proxy.py:1519-1529` (inline) | proxy (so `proxied-hls`, `hls-ts`, `transcode`) |
| Relabel the Content-Type | `hls_proxy.py:1530-1538` | proxy |
| AES-128 decrypt | `servers/hls_file.py:110` (+ `plain_size` :101) | `hls-file` only (the proxy passes the key on to the player) |
| Odd extensions (`.html`) | ffmpeg flags, `strategies/hls_ts.py:36` | `hls-ts` |
| Segment size | `hls_file.py:176` (`bytes=0-0`), `hls_stitch.py:~215-237` | each its own way |

Segment fetchers that bypass the proxy: `servers/hls_file.py` (`_fetch_segment` :212),
`servers/hls_stitch.py` (sizes ~:215-237, serving :447 `_fetch_seg`). Neither strips wrappers.

## 1. Build

### 1a. `SegmentFormat` on the Source (`core/source.py`)
A dataclass that serializes with `Source.to_dict/from_dict` (the worker gets it through `SOURCE_FILE`;
keep old files loading: a missing key means "unknown").
- `container`: `"ts" | "fmp4" | ""`.
- `wrapper`: `"none" | "png" | "fixed"` plus `wrapper_bytes` (for `fixed`).
  - **`png` means "walk the PNG chunks to IEND"** (what `media_signature` already does) and is evaluated
    per segment, because the PNG can vary in length. `fixed` only when probing proves a constant offset
    and no image signature.
- `encryption`: `"none" | "aes-128"`, `key_uri`, `iv` (explicit hex) or "the media sequence number".
  SAMPLE-AES stays "not castable" (DRM) as today.
- `mislabelled`: True when the extension or the Content-Type isn't a media type. This is informational
  (for logs and the relabelling).
- `evidence`: one short string for the log, e.g. `"first segment: PNG 252 B then TS"`.

### 1b. Detection in the probe (`media/probe.py`)
- **Always** read the head (64 KB) of the first media segment of the rendition that will be cast, and
  fill `SegmentFormat` from its bytes with `media_signature`. Not only for image-like names: names lie
  both ways (`.html` TS, `.ts` with a PNG front).
  - Today's image-name branch (:326-351) becomes a special case of this. Keep its outcome:
    no media found at all → `castable=False, reason="obfuscated"`.
- Encryption: read it from `#EXT-X-KEY` (already parsed at ~:320) into the SegmentFormat. **Order:**
  if the segment is encrypted, the head is ciphertext. Then detect the wrapper on the decrypted head
  (fetch the key once). If you can't decrypt during the probe, record `wrapper="unknown"` and let the
  decoder detect it per segment (1c handles `unknown` by calling `media_signature` per segment).
- Keep the probe cheap: one segment head (plus the key when encrypted). Log one line:
  `stream: segments ts, wrapper png(252), aes-128, mislabelled (.png)`.

### 1c. The decoder: new `media/segment.py`
```
decode(raw: bytes, fmt: SegmentFormat, seq: int, key: bytes|None) -> bytes   # decrypt, then unwrap
plain_size(remote_size: int, head: bytes, fmt, seq, key) -> int              # exact size after decode
content_type(fmt) -> str                                                     # "video/mp2t" / "video/mp4"
```
- Move `aes128_cbc_decrypt` (with its pycryptodome → cryptography → openssl fallbacks) and the
  AES-specific `plain_size` here from `servers/hls_file.py`; `hls_file` imports them. Move
  `media_signature` here too, and re-export it from `media/probe.py` so nothing else breaks.
- Unwrap = `media_signature(buf)` offset when `wrapper in ("png", "unknown")`; `wrapper_bytes` when
  `fixed`. If a segment's bytes don't match (offset -1 for a segment that should have media): log a
  WARNING once per stream with the segment index and return the raw bytes. Don't raise: one odd
  segment shouldn't kill the cast.
- `plain_size` for a wrapped segment: `remote - offset(head)`, then the AES rule when encrypted (decrypt
  only what's needed to find the offset: the head's first blocks, CBC can start at any block with the
  previous block as IV).
- Pure functions, no network. The callers do the fetching.

### 1d. Every segment fetcher uses it
- **`servers/hls_proxy.py`**: replace the inline strip and relabel (:1519-1538) with `decode()` /
  `content_type()`, driven by the Source's SegmentFormat (the proxy gets the Source; if it only has a
  URL, fall back to per-segment detection, which is what it does now). Keep the Range slicing below it
  working on the **decoded** bytes. The key handling stays as it is (the proxy still passes AES keys on
  to players that decrypt themselves); only unwrapping and relabelling move.
- **`servers/hls_file.py`**:
  - sizes: ask for `Range: bytes=0-4095` instead of `0-0`. The Content-Range total is still there, and
    the head gives `plain_size(...)`. Same request count.
  - `_fetch_segment`: `decode()` instead of its own decrypt.
  - Keep the "laid out" log line and add the wrapper: `hls-file: 320 segments, 1422s, 253.4 MB, wrapper
    png(252); laid out in 48.2s`.
- **`servers/hls_stitch.py`** (fMP4): sizes via the same head-read path, `_fetch_seg` through `decode()`.
- `hls-ts` and `transcode` read through the proxy: no change, but test them (2a).

### 1e. Small fix in the same pass: a DLNA cast stuck at 0:00 is "stalled"
`OutcomeClassifier.update` (`core/session_record.py`, ~:110) sets `frozen_t0` only after `was_playing`.
So PLAYING at 0:00 forever stays `starting`. Rule: renderer PLAYING, position 0, and no advance for
45 s → `stalled`, with evidence `"renderer PLAYING, position 0:00 for 45s, N bytes served"`. The
playground's `core.wait()` has the same rule. Don't change Cast-receiver behaviour (`loading:` errors,
the 15 s delta rule): add a test that a Cast receiver that is buffering for 20 s is still `starting`.

## 2. Prove

### 2a. Hermetic tests (`tests/test_segment_decoder.py`)
One fixture set, built with ffmpeg in a temp dir like `tests/test_hls_ts.py` does (6 s of testsrc
H.264+AAC, 2 s segments):
1. plain TS;
2. TS behind a real small PNG (generate one; the PNG must contain an IDAT whose data includes 0x47
   bytes at 188 spacing somewhere, to prove the IEND walk beats a byte scan);
3. AES-128 TS (IV = sequence and an explicit IV);
4. AES-128 + PNG wrapper, in the order a site does it: the wrapper outside the encryption. If you find
   a real site that wraps inside, add that case too;
5. fMP4 named `.html` with `Content-Type: text/html`.

For each: `SegmentFormat` from the probe-equivalent, `decode()` output starts with a valid container,
`plain_size()` == len(decode()), and an end-to-end run through **every fetcher**:
- proxied-hls (proxy): the output segments ffprobe clean;
- hls-file: HEAD length == sum of the plain sizes, and the whole file ffprobes as ~6 s;
- stitched-mp4 for the fMP4 case;
- hls-ts output ffprobes h264+aac.

Plus:
- `Source.to_dict/from_dict` round trip with and without `segment_format` (an old file loads);
- a mismatching segment logs one warning and passes the raw bytes through;
- the classifier rule from 1e (stalled at 0:00 after 45 s on DLNA; Cast buffering 20 s still `starting`).
- The full suite on 3.13 and 3.15; pyflakes clean on the changed files.

### 2b. Live, with the owner present
Ask the owner in chat first; check `/status` first. The Quest is 4XVR at 192.168.50.62; Cast runs use
TestDevice 192.168.50.52 (not the Pixel).
| Run | What | Expected | Evidence |
|---|---|---|---|
| L1 | aniwatch on the Quest (auto → hls-file) | plays; position advances ≥10 s; seek works from the 4XVR bar | `cast.log` laid-out line with `wrapper png(…)`, positions |
| L2 | hanime on the Quest (AES-128, `.html`) | still plays (regression) | `cast.log` |
| L3 | aniwatch on TestDevice (proxied-hls) | plays (the proxy path still strips) | `cast.log` + `/status` result |
| L4 | one plain HLS (BBB) on TestDevice | plays; the probe line says `wrapper none` | `cast.log` |

Save the logs under `.scratch/castlogs/sd_L1_aniwatch_quest.log` etc. Owner confirmation of what the
headset showed counts as evidence alongside the positions.

## 3. Out of scope
- New tricks we haven't seen: XOR or other byte scrambles, wrappers inside the encryption. Leave a
  hook in `SegmentFormat`, don't build them.
- DASH segments (`dash_server`), unless they turn out to pass through the same fetch: report it.
- The Tune UI and the unique-URL work (`media_path`) stay as they are.

## 4. Acceptance
- 1a–1e built; 2a passing with counts for both suites; pyflakes clean.
- `git diff --cached` unchanged.
- L1–L4 evidence, or a clear note of which runs the owner couldn't do and why.
- After this, `grep -rn "media_signature(" helper/` shows calls only in `media/segment.py` (and the
  re-export), and no segment fetcher decrypts or strips on its own.

## Addendum (2026-11-15, Claude)
- `servers/hls_file.py`: default `workers` is now 4 (was 8), to read fewer segments at once. Keep it
  when you change the sizing to `Range: bytes=0-4095`.
- `media/probe.py` `fetch_head()` results are now reused for 120 s (`_reuse`). A probe that reads the
  first segment's head twice gets the saved bytes. Fine for the decoder: segment bytes don't change.
