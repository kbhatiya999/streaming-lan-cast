# Handover: a unique local media URL per video

For: the implementer. Reviewer: Claude. Block only on correctness, safety and missing evidence; testing nits
go to `deferred_testing_issues.md`.

## Why
4XVR (Quest) remembers metadata **by URL**. Every VOD strategy serves at a fixed path
(`http://<ip>:8088/video.mp4`, `/video.ts`, `/live.ts`), so every later cast showed the title of the
**first** video played that session ("Monique Reed …") while playing the new one.
- Verified on 2026-11-08: the daemon held the right title (`/status` title = "Emejota - …"), and
  `file-proxy` sends it in `didl_vod(local_url, ctx.title, …)`. So the renderer is caching; this isn't
  our metadata.
- `set_and_play` now logs the URL and title at debug (`dlna: SetAVTransportURI <url> title=…`).

## Build
1. **One helper owns the path.** Add `media_path(page_url, title, ext)` (e.g. in `servers/__init__.py`):
   - returns `/<id>/<slug>.<ext>`;
   - `id` = the first 8 hex characters of sha1(the page URL, or the media URL when there's no page): the
     same video gives the same URL, so 4XVR's own resume still works, and a different video gives a
     different URL;
   - `slug` = the title, NFKD to ASCII, `[a-z0-9-]` only, runs of `-` collapsed, at most 60 characters,
     falling back to `video`;
   - `ext` is always the real one (`mp4`, `ts`, `m3u8`, `mpd`); renderers sniff it.
2. **Use it in every strategy** that builds `local_url`: file-proxy, file-remux, hls-file, hls-ts,
   live-pipe, spool, stitched-mp4, transcode, dash, proxied-hls/remux-hls (the playlist entry URL).
3. **Servers that route on the path** must accept the new one:
   - `hls_proxy.py:1160` (`/live.m3u8`, nested playlists, segments, key);
   - `hls_stitch.py:361/375`;
   - `transcode.py:376`;
   - `dash_server.py:149`.
   Match on the **last** path component's extension or role, or strip the `/<id>/` prefix once, at the
   top of the handler. Relative URLs inside rewritten playlists must still resolve. Servers that serve
   any path (file_vod, live_pipe, hls_file) need no change, but test them.
4. **Leave alone:** the `_foreign()` checks, the ports, and anything Cast-specific (Cast receivers don't
   cache by URL, but use the same helper anyway, for one code path).

## Prove
- Unit: `media_path` stability (same input gives the same output), uniqueness, the slug rules
  (unicode, quotes, emoji, an empty title, 200 characters), and that the extension is preserved.
- Per routing server: one test with the new path shape (a playlist plus a segment through the proxy).
- The full suite on 3.13 and 3.15; pyflakes clean.
- Live, on the Quest (ask the owner first, and check `/status` first): cast video A, then video B via
  the extension. The 4XVR screen shows B's title. Then recast A: it should offer A's resume position.
  Evidence: `cast.log` lines with the `SetAVTransportURI` URL, plus the owner's confirmation of what
  the headset showed.
- A Cast smoke run on TestDevice (192.168.50.52): one proxied-hls cast still plays.
