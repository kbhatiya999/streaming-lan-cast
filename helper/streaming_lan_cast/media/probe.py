"""Probe: sniffed URLs -> what the media is.

Every step that fetches a playlist, file head or init segment to learn what a stream is lives here:
master discovery (including guessed sibling/parent masters for a live stream that sniffed only
chunklists), the media playlist's container, liveness, low latency and encryption, codecs, image-wrapped
segments, and HLS/DASH/file detection. One fetcher (servers.fetch.FetchClient: retries, browser
fingerprint fallback) serves all of it, so the popup's quality list and the cast see the same host
behaviour. probe() returns a core.source.Source; classify_stream() still returns the older dict model
for the control layer until it reads Sources (plan Phase 2/3).
"""

import logging
from collections import OrderedDict
import re
import threading
import time
import urllib.parse

from ..core.codecs import audio_family, codec_family
from ..core.source import Auth, Rendition, Source, Timeline
from ..servers.manifest.variants import (
    _VCODEC_ORDER,
    master_url_candidates,
    parse_master_variants,
    prefer_h264_codec,
)
from ..utils import _redact_url, log


_playlist_client = None
_playlist_client_lock = threading.Lock()


def playlist_fetcher():
    """The shared FetchClient for playlist probes: the same retries and browser-fingerprint fallback the
    cast proxy uses, so a host that resets or fingerprints connections fails the probe no more often
    than it fails the cast."""
    global _playlist_client
    with _playlist_client_lock:
        if _playlist_client is None:
            from ..core.pacer import NullPacer
            from ..servers.fetch import FetchClient
            _playlist_client = FetchClient(NullPacer(max_bytes=5 * 1024 * 1024), max_retries=2)   # playlists can pass 1 MB (long VOD, DVR)
        return _playlist_client


# Playlists that can't change (a master, a VOD media playlist with #EXT-X-ENDLIST) and segment heads are
# kept briefly: the popup's quality list, Tune, the recording lookup and the cast each probe the same
# stream within a minute, and re-reading it 3-4 times is a pattern no browser player makes.
_REUSE_TTL = 120.0
_reuse_lock = threading.Lock()
_reuse = OrderedDict()                       # key -> (stored_at, value)


def _reuse_get(key):
    with _reuse_lock:
        hit = _reuse.get(key)
        if hit and time.monotonic() - hit[0] < _REUSE_TTL:
            _reuse.move_to_end(key)
            return hit[1]
        _reuse.pop(key, None)
    return None


def _reuse_put(key, value):
    with _reuse_lock:
        _reuse[key] = (time.monotonic(), value)
        _reuse.move_to_end(key)
        while len(_reuse) > 64:
            _reuse.popitem(last=False)


def _unchanging_playlist(text):
    return "#EXT-X-STREAM-INF" in text or "#EXT-X-ENDLIST" in text


def fetch_playlist(url, hdr_map, timeout=8):
    """GET an .m3u8 with the sniffed headers; return its body text, or None on any error (logging the
    HTTP status so a wrong guessed name (404) reads differently from a signature-locked one (403)).
    A master or finished VOD playlist read in the last 2 minutes is reused, not fetched again."""
    from ..servers.fetch import FetchError
    cached = _reuse_get(("pl", url))
    if cached is not None:
        log(f"variants: reusing {_redact_url(url)} (read {_REUSE_TTL:.0f}s ago or less)", logging.DEBUG)
        return cached
    h = dict(hdr_map or {}); h.setdefault("User-Agent", "Mozilla/5.0")
    try:
        resp = playlist_fetcher().fetch(url, headers=h, timeout=timeout)
        try:
            if resp.status_code >= 400:
                log(f"variants: fetch {_redact_url(url)} -> HTTP {resp.status_code}")
                return None
            text = resp.read()[:2_000_000].decode("utf-8", "replace")
            if _unchanging_playlist(text):
                _reuse_put(("pl", url), text)
            return text
        finally:
            resp.close()
    except FetchError as e:
        log(f"variants: fetch {_redact_url(url)} -> HTTP {e.code}: {str(e.reason)[:90]}")
    except Exception as e:
        log(f"variants: fetch {_redact_url(url)} -> {type(e).__name__}: {str(e)[:90]}")
    return None


_KNOWN_VIDEO = ("avc", "hevc", "av1", "vp9", "vp8")


def fetch_head(url, hdr_map, nbytes=8192, timeout=6):
    """First nbytes of url with the sniffed headers -> (content_type, bytes), through the shared fetcher.
    Raises on a connection failure or an HTTP error status."""
    from ..servers.fetch import FetchError
    cached = _reuse_get(("head", url, nbytes))
    if cached is not None:
        return cached
    h = dict(hdr_map or {}); h.setdefault("User-Agent", "Mozilla/5.0")
    resp = playlist_fetcher().fetch(url, headers=h, timeout=timeout, range_header=f"bytes=0-{nbytes - 1}")
    try:
        if resp.status_code >= 400:
            raise FetchError(resp.status_code, "head fetch")
        buf = b""
        while len(buf) < nbytes:
            chunk = resp.read(nbytes - len(buf))
            if not chunk:
                break
            buf += chunk
        out = ((resp.headers.get("Content-Type") or "").lower(), buf[:nbytes])
        _reuse_put(("head", url, nbytes), out)    # a segment's bytes don't change
        return out
    finally:
        resp.close()


def hls_video_codecs(url, hdr_map, text=None):
    """The video codec families an HLS URL offers: every variant's CODECS for a master, else the fMP4 init
    segment's codec box for a media playlist. Empty set when unknown (TS segments, a failed fetch): the
    caller must treat empty as "can't tell", never as "unsupported"."""
    txt = text if text is not None else fetch_playlist(url, hdr_map, timeout=6)
    if not txt:
        return set()
    if "#EXT-X-STREAM-INF" in txt:
        found = set()
        for m in re.finditer(r'CODECS="([^"]+)"', txt):
            found |= {f for f in (codec_family(c) for c in m.group(1).split(",")) if f in _KNOWN_VIDEO}
        return found
    m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', txt)
    if not m:
        return set()
    init = urllib.parse.urljoin(url, m.group(1))
    try:
        head = fetch_head(init, hdr_map, 8192)[1]
    except Exception as e:
        log(f"codecs: init probe {_redact_url(init)} failed: {type(e).__name__}", logging.DEBUG)
        return set()
    fam = codec_family(head[:8192].decode("latin1", "replace"))
    return {fam} if fam in _KNOWN_VIDEO else set()   # 'other' from raw bytes means "not recognised"


def playlist_shape(text):
    """A short, secret-free descriptor of a playlist that didn't parse as a master, for diagnosing a new
    host from the log. Only #EXT-X-STREAM-INF attribute lines are surfaced; segment/variant URI lines
    (which carry signed query strings) are never logged."""
    if not text:
        return ""
    if "#EXTM3U" not in text[:64]:
        return " [not m3u8]"
    infs = [ln.strip()[18:][:80] for ln in text.splitlines() if ln.startswith("#EXT-X-STREAM-INF")]
    if infs:
        return f" [STREAM-INF x{len(infs)}: {' | '.join(infs[:3])}]"
    if "#EXTINF" in text:
        return " [media playlist]"
    return " [no STREAM-INF]"


def media_signature(buf):
    """Locate a media container inside buf (which may carry a wrapper header). Returns (kind, offset):
    'ts'/'fmp4' and the byte offset where it begins (0 = plain media, >0 = wrapped), or ('', -1) if
    none is found (a genuine image)."""
    if not buf:
        return "", -1
    n = len(buf)

    def _kind_at(o):                                    # what media, if any, begins exactly at o
        if o + 8 <= n and buf[o + 4:o + 8] in (b"ftyp", b"styp", b"moof", b"sidx"):
            return "fmp4"
        if 0 <= o < n and buf[o] == 0x47 and o + 376 < n and buf[o + 188] == 0x47 and buf[o + 376] == 0x47:
            return "ts"
        return ""

    if buf[:8] == b"\x89PNG\r\n\x1a\n":
        # a leading PNG: walk its chunks to IEND for the exact end. A byte scan can match a false sync
        # inside a larger PNG's data and cut the media at the wrong offset; the media begins right after
        # the PNG, so take that offset when a container actually starts there.
        i = 8
        while i + 12 <= n:
            ln = int.from_bytes(buf[i:i + 4], "big")
            typ = buf[i + 4:i + 8]
            i += 12 + ln
            if typ == b"IEND":
                k = _kind_at(i)
                if k:
                    return k, i
                break
            if i > n:
                break
    for tag in (b"ftyp", b"styp", b"moof", b"sidx"):    # an ISO-BMFF box: 4-byte size then the type
        i = buf.find(tag, 4)
        while i >= 4:
            sz = int.from_bytes(buf[i - 4:i], "big")
            if 8 <= sz <= 50_000_000:
                return "fmp4", i - 4
            i = buf.find(tag, i + 1)
    for o in range(min(n, 4096)):                       # MPEG-TS: 0x47 at 3 consecutive 188B boundaries
        if buf[o] == 0x47 and o + 376 < n and buf[o + 188] == 0x47 and buf[o + 376] == 0x47:
            return "ts", o
    return "", -1


def strip_picture(data):
    """data without the real picture some hosts put in front of a media segment."""
    if data.startswith((b"\x89PNG", b"\xff\xd8\xff", b"GIF8")):
        at = media_signature(data[:65536])[1]
        if at > 0:
            return data[at:]
    return data


def infer_all_qualities_from_url(url: str) -> List[int]:
    """Extract all available quality heights from a multi-variant URL (e.g. /multi=426x240:240,1280x720:720,1400x1080:1080/)."""
    if not url:
        return []
    m_multi = re.search(r'/multi=([^/]+)/', url)
    if not m_multi:
        return []
    heights = set()
    for token in m_multi.group(1).split(","):
        # Matches ':1080', 'x1080', or '1080'
        mh = re.search(r':(\d{3,4})$', token) or re.search(r'x(\d{3,4})', token) or re.search(r'(\d{3,4})', token)
        if mh:
            h = int(mh.group(1))
            if 144 <= h <= 4320:
                heights.add(h)
    return sorted(heights, reverse=True)


def infer_quality_from_url(url: str) -> Optional[int]:
    """Extract height (e.g. 4320, 2160, 1440, 1080, 720) from URL filename or path tokens.
    Filename and explicit /format/ tokens take precedence over multi-variant tokens earlier in the path."""
    if not url:
        return None
    clean = url.split("?", 1)[0]
    filename = clean.rsplit("/", 1)[-1]

    # Explicit format path token e.g. /format/1080 or /quality/720
    m_fmt = re.search(r'/(?:format|quality|res)/(\d{3,4})(?:[^\d]|$)', clean, re.I)
    if m_fmt:
        h = int(m_fmt.group(1))
        if 144 <= h <= 4320:
            return h

    # Check filename first so target stream token (e.g. 1080.av1.mp4.m3u8) wins over path prefixes
    for target in (filename, clean):
        m = re.search(r'(?:[_\W]|^)(8k|6k|5k|4k|2k|uhd|fhd|hd|sd|4320p?|3160p?|2880p?|2160p?|2048p?|1440p?|1080p?|720p?|480p?|360p?|240p?)(?:[_\W]|$)', target, re.I)
        if m:
            token = m.group(1).lower()
            if token in ("8k",) or token.startswith("4320"):
                return 4320
            elif token in ("6k",) or token.startswith("3160"):
                return 3160
            elif token in ("5k",) or token.startswith("2880"):
                return 2880
            elif token in ("4k", "uhd") or token.startswith("2160") or token.startswith("2048"):
                return 2160
            elif token in ("2k", "qhd") or token.startswith("1440"):
                return 1440
            elif token in ("fhd",) or token.startswith("1080"):
                return 1080
            elif token in ("hd",) or token.startswith("720"):
                return 720
            elif token in ("sd",) or token.startswith("480"):
                return 480
            elif token.startswith("360"):
                return 360
            elif token.startswith("240"):
                return 240
        m_dim = re.search(r'(?:[^\d]|^)(\d{3,4})x(\d{3,4})(?:[^\d]|$)', target, re.I)
        if m_dim:
            w, h = int(m_dim.group(1)), int(m_dim.group(2))
            h_cand = min(w, h)
            if 144 <= h_cand <= 4320:
                return h_cand
    return None


def _guessing_allowed():
    """Guessing master names means requests for files the page never asked for (mostly 404s): a pattern
    a site can notice. Off unless [network] guess_master_urls = true."""
    try:
        from ..config.loader import get_settings
        return bool(getattr(get_settings().network, "guess_master_urls", False))
    except Exception:
        return False


def resolve_sniffed_master(urls, hdr_map, guess=True):
    """From the HLS URLs a tab sniffed (newest-first), return (master_url, variants): the URL that is (or
    leads to) the multi-quality master and its video variants, highest-first. A player fetches the master
    once then rides a variant, and separate audio/video tracks or low-latency live playback only work when
    the *master* is cast (so the receiver pairs the tracks and adapts) - yet the sniffer usually reports a
    variant. So this tries each sniffed URL as a master, then falls back to guessing sibling/parent master
    URLs from the newest one (see master_url_candidates), keeping the richest. Returns (newest_url, []) if
    nothing lists variants. Fetches are time-bounded so an unresponsive host can't stall the caller. Uses
    the sniffed Referer/Origin the host requires. Returns (master_url, variants, playlist_text): the body
    is the master's (or the newest sniffed body when no master was found) so a caller can classify it
    without re-fetching."""
    urls = [u for u in (urls or []) if u and u.startswith(("http://", "https://"))]
    if not urls:
        return "", [], None
    seen, best_url, best, best_text, first_text = set(), urls[0], [], None, None
    merged = {}                                          # quality -> variant, unioned across every master
    deadline = time.monotonic() + 7
    # A live stream sniffs a dozen media chunklists but usually no master. A chunklist/segment is very
    # unlikely to BE a master, so probing them first only burns the time budget before the derived
    # sibling/parent guesses (where a live master like llhls.m3u8 actually is) are reached. Probe the
    # plausible masters (non-chunklist sniffed URLs) and the derived guesses first, but DEFER the
    # chunklist-named URLs to the end rather than dropping them, so an unconventionally chunklist-named
    # master is still tried within the deadline when nothing better was found.
    def _worth_probing(u):
        f = u.split("?")[0].rsplit("/", 1)[-1].lower()
        return not (f.startswith("chunklist") or f.endswith((".ts", ".m4s", ".aac", ".mp4")))
    likely = [u for u in urls if _worth_probing(u)]
    deferred = [u for u in urls if not _worth_probing(u)]

    def _probe(seq):
        nonlocal best_url, best, best_text, first_text
        for u in seq:
            if time.monotonic() >= deadline:
                return True                              # out of the time budget -> stop
            if u in seen:
                continue
            seen.add(u)
            text = fetch_playlist(u, hdr_map, timeout=3)
            if u == urls[0]:
                first_text = text
            if text is None:
                continue
            vs = parse_master_variants(u, text)
            for v in vs:                                 # some hosts split qualities across per-quality masters
                cur = merged.get(v["quality"])
                if cur is None or (_VCODEC_ORDER.get(v["vcodec"], 0), v["bw"]) > (_VCODEC_ORDER.get(cur["vcodec"], 0), cur["bw"]):
                    merged[v["quality"]] = v
            if len(vs) > len(best):
                best_url, best, best_text = u, vs, text   # the single richest master = the adaptive cast source
            if len(best) >= 2:                            # one master already lists the full ladder; stop probing
                return True
        return False

    # Probe the sniffed URLs first. Only derive+probe sibling/parent master candidates when NONE of the
    # sniffed URLs is itself a master: guessing master URLs the host doesn't serve is a slow 404 walk that
    # burns the time budget (and delays the cast) once we already hold the master. A live stream that
    # sniffed only chunklists finds no master here, so it still falls through to the guesses + deferred.
    # guess=False: the caller holds the exact playlist it wants (a rendition already picked) and only
    # needs it read, not a master hunted for.
    done = _probe(likely)
    if not done and not best:
        guesses = master_url_candidates(urls[0]) if guess and _guessing_allowed() else []
        if guess and not guesses:
            log("master: none among the sniffed playlists; not guessing other playlist names "
                "([network] guess_master_urls = true turns that on)", logging.DEBUG)
        _probe(guesses + deferred)
    variants = sorted(merged.values(), key=lambda v: (v["height"], v["bw"]), reverse=True)
    if variants:
        log(f"master: {best_url.split('?')[0][-52:]} -> {len(variants)} ({', '.join(v['quality'] for v in variants)})")
    else:
        log(f"master: none for {urls[0].split('?')[0][-52:]}{playlist_shape(first_text)}")
    return best_url, variants, (best_text if best else first_text)


def hls_variants(url, hdr_map):
    """Video variants (highest-first, one per resolution) of the master behind one sniffed URL, or [].
    Convenience wrapper over resolve_sniffed_master for callers that hold a single URL."""
    return resolve_sniffed_master([url], hdr_map)[1]


def classify_stream(urls, hdr_map, probe_media=True):
    """The dict model of a sniffed HLS stream (see _hls_model), for callers not yet reading Sources."""
    return _hls_model(urls, hdr_map, probe_media)[0]


def _hls_model(urls, hdr_map, probe_media=True, guess=True):
    """Understand a sniffed HLS stream from its content, not its URL shape. Picks the media playlist to cast
    (resolving a master to its variants first) and describes the structure the cast path and the user need.
    Returns:
      {source, role: 'master'|'media', variants, video_codec, container: 'ts'|'fmp4'|'?',
       live: bool, low_latency: bool, separate_av: bool, encryption: ''|'aes-128'|'drm',
       castable: bool, reason: ''|'drm'}
    Reads at most one extra media playlist (for container/liveness/encryption). Header-authenticated,
    bounded. Returns (model, master_url, variants, master_text, media_text); media_text is None when the
    media playlist wasn't read (then liveness is a guess)."""
    urls = [prefer_h264_codec(u) for u in urls]   # cast the broadly-decodable H.264 rendition, not AV1
    master_url, variants, master_text = resolve_sniffed_master(urls, hdr_map, guess=guess)
    # With a real master use it; with no master cast a bare media playlist - but prefer a video/muxed one
    # over a separate audio-only rendition (a live stream splits video and audio into their own chunklists,
    # and the newest sniffed one is often the audio track, which alone plays as sound with no picture).
    # (resolve_sniffed_master returns urls[0] as master_url even when it found no master, so key on variants.)
    if variants:
        src = master_url
    elif urls:
        src = next((u for u in urls
                    if "audio" not in u.split("?")[0].rsplit("/", 1)[-1].lower()), urls[0])
    else:
        src = ""
    model = {"source": src, "role": "master" if variants else "media", "variants": variants,
             "video_codec": variants[0]["vcodec"] if variants else "", "container": "?",
             "live": True, "low_latency": False, "separate_av": False, "encryption": "",
             "castable": bool(src), "reason": "", "kind": "hls", "vod": False, "ll": False}
    # A resolved master tells us the delivery shape: whether audio is a separate rendition and whether it
    # is low-latency.
    if master_text and variants:
        model["separate_av"] = "#EXT-X-MEDIA:TYPE=AUDIO" in master_text
        if "#EXT-X-PART" in master_text or "PRELOAD-HINT" in master_text:
            model["low_latency"] = True
    # The player rides a specific media chunklist - the freshest sniffed non-audio one, distinct from the
    # master. Probe (and cast) that rather than a master variant: a variant URL parsed from the master can
    # lack params the host requires on the real chunklist, making it read as VOD/unavailable when it's live.
    fresh = ""
    if variants:
        fresh = next((u for u in urls
                      if u != master_url
                      and u.split("?")[0].endswith(".m3u8")
                      and "audio" not in u.split("?")[0].rsplit("/", 1)[-1].lower()), "")
    # read one media playlist: the sniffed chunklist the player rides (or the top master variant, or the
    # source itself when it's already media). Reuse a carried-over body only when it's the media we need;
    # otherwise fetch it (the sniffed-master resolver skips chunklists, so a bare-media source's body isn't
    # carried through - without this the container and low-latency flags stay unknown and a live LL stream
    # is cast without live-edge handling). Drop stale blocking-reload params so the probe fetch can't block.
    if probe_media:
        probe = fresh or (variants[0]["url"] if variants else src)
        probe = re.sub(r"&_HLS_[^&]*", "", probe) if probe else probe
        mt = master_text if (master_text and not variants) else (fetch_playlist(probe, hdr_map, timeout=3) if probe else None)
        if mt is None:
            # the probe couldn't read the media playlist (a signed chunklist can refuse a second fetch);
            # leave liveness False here and let probe_hls() keep timeline.kind == "unknown".
            model["live"] = False
    else:
        # Don't fetch the media just to classify it: its signed URL can be single-use (some hosts' per-quality
        # variant playlist 410s on the 2nd fetch), and the proxy fetches it exactly once when it serves - so a
        # classify probe here would burn the token and leave the proxy with a 410.
        mt = master_text if (master_text and not variants) else None
        model["live"] = False
    if mt:
        model["container"] = "fmp4" if ("#EXT-X-MAP" in mt or ".m4s" in mt) else ("ts" if ".ts" in mt else "?")
        model["live"] = not ("#EXT-X-ENDLIST" in mt or "PLAYLIST-TYPE:VOD" in mt)
        if "#EXT-X-PART" in mt or "PRELOAD-HINT" in mt or "CAN-BLOCK-RELOAD" in mt:
            model["low_latency"] = True
        km = re.search(r"#EXT-X-KEY:[^\n]*METHOD=([A-Z0-9-]+)", mt)
        if km:
            meth = km.group(1).upper()
            model["encryption"] = "drm" if meth.startswith("SAMPLE-AES") else meth.lower()
        # Image-named segments (.image/.png/.jpg...): most hosts still serve REAL media bytes under those
        # names (naming is free; the player never looks at it), while a few embed the video inside actual
        # pictures, which the receiver can't decode. Judge by the BYTES, not the name: fetch the head of
        # the first segment and locate a media container in it. media_at gives the byte offset (0 = plain
        # media; >0 = media wrapped behind a header the proxy strips); -1 = no media found = truly a
        # picture, reject.
        _segs = [ln.strip() for ln in mt.splitlines() if ln.strip() and not ln.startswith("#")]
        _names = [s.split("?")[0].lower() for s in _segs]
        if _names and sum(s.endswith((".image", ".png", ".jpg", ".jpeg", ".webp", ".gif")) for s in _names[:5]) >= min(2, len(_names)):
            _plu = probe if probe_media else src
            _su = urllib.parse.urljoin(_plu or src, _segs[0]) if _segs else ""
            _head = b""
            try:
                _head = fetch_head(_su, hdr_map, 65536)[1]
            except Exception as _e:
                log(f"stream: image-named segment fetch failed ({type(_e).__name__}); rejecting")
            _kind, _at = media_signature(_head)
            log(f"stream: image-named segment {_su.split('?')[0].rsplit('/', 1)[-1][:40]} "
                f"{len(_head)}B head={_head[:16].hex()} -> {_kind or 'no-media'}@{_at}")
            if _at >= 0:
                # real media under an image name (offset 0), or behind a small image header the proxy
                # strips before serving (offset >0, e.g. a 1x1 PNG prepended so an image CDN accepts it)
                model["container"] = _kind
            else:
                model["castable"], model["reason"] = False, "obfuscated"   # no media at all = a real picture
    # For a live master stream, cast the fresh sniffed chunklist probed above rather than a master variant,
    # which can resolve to a stale or wrong sub-stream (rolled off, or a codec the receiver can't play).
    # fresh is only set when a master resolved, so the override applies to master streams only.
    if model["live"] and fresh:
        model["source"] = fresh
    if model["encryption"] == "drm":
        model["castable"], model["reason"] = False, "drm"
    log(f"stream: {model['role']} {model['container']} {'live' if model['live'] else 'vod'}"
        f"{' LL' if model['low_latency'] else ''}{' split-av' if model['separate_av'] else ''}"
        f" vcodec={model['video_codec'] or '?'}{(' enc=' + model['encryption']) if model['encryption'] else ''}"
        f" src={model['source'].split('?')[0].rsplit('/', 1)[-1][:44]}"
        f" -> {'cast' if model['castable'] else 'reject:' + model['reason']}")
    model["vod"] = bool(mt and not model["live"])
    model["ll"] = bool(model["low_latency"])
    return model, master_url, variants, master_text, mt



def hls_is_vod(url, hdr_map):
    """True if the HLS at url is a finite VOD (#EXT-X-ENDLIST / #EXT-X-PLAYLIST-TYPE:VOD), False
    if a valid playlist was read without ENDLIST (live/event), or None when unreadable/unknown."""
    def _peek(u):
        text = fetch_playlist(u, hdr_map, timeout=6)   # keeps original case: signed URLs are case-sensitive
        if text is None:
            raise OSError("playlist fetch failed")
        return text

    def _has_endlist(text):
        t = text.lower()
        return "#ext-x-endlist" in t or "#ext-x-playlist-type:vod" in t

    try:
        text = _peek(url)
        if "#extm3u" not in text[:128].lower():
            return None
        if _has_endlist(text):
            return True
        if "#ext-x-stream-inf" in text.lower():        # master playlist: the ENDLIST is in the variant
            for ln in text.splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    vt = _peek(urllib.parse.urljoin(url, ln))   # ln keeps its original case
                    if "#extm3u" not in vt[:128].lower():
                        return None
                    return _has_endlist(vt)
            return None
        return False
    except Exception:
        return None


def parse_iso8601_duration(val: str) -> float:
    """Parse an ISO-8601 duration string like 'PT1H8M27.5S' into seconds, or 0.0."""
    if not val:
        return 0.0
    m = re.match(
        r"^P(?:(\d+(?:\.\d+)?)D)?T?(?:(\d+(?:\.\d+)?)H)?(?:(\d+(?:\.\d+)?)M)?(?:(\d+(?:\.\d+)?)S)?$",
        str(val).strip(),
        re.I,
    )
    if not m or not any(m.groups()):
        return 0.0
    days = float(m.group(1) or 0)
    hrs = float(m.group(2) or 0)
    mins = float(m.group(3) or 0)
    secs = float(m.group(4) or 0)
    return days * 86400.0 + hrs * 3600.0 + mins * 60.0 + secs


def classify_url(url, hdr_map):
    """Probe the cast source once. Returns (kind, is_vod, container, low_latency) where is_vod is
    True (bounded VOD), False (live), or None (unreadable/unknown)."""
    try:
        ct, head = fetch_head(url, hdr_map, 8192)
    except Exception:
        u = url.split("?")[0].lower()
        if u.endswith((".mp4", ".webm", ".m4v", ".mov", ".mkv")):
            return ("file", True, "webm" if u.endswith(".webm") else "mp4", False)
        if u.endswith(".mpd"):
            return ("dash", None, "mpd", False)
        if u.endswith(".m3u8"):
            return ("hls", None, "mp4", False)
        return ("page", None, "", False)
    u = url.split("?")[0].lower()
    if "mpegurl" in ct or u.endswith(".m3u8") or head[:7] == b"#EXTM3U":
        # a low-latency media playlist (blocking reload / partial segments) has a short live window, so
        # the cast must ride near the edge with a shallow buffer or Shaka can't find enough to start.
        ll = b"CAN-BLOCK-RELOAD" in head or b"#EXT-X-PART" in head or b"PRELOAD-HINT" in head
        return ("hls", hls_is_vod(url, hdr_map), "mp4", ll)
    # A DASH manifest travels under its own type, a bare .mpd path, or just as XML whose root is <MPD>
    # (hosts serve it as text/xml or octet-stream too). type="dynamic" marks a live presentation; a
    # static one (the default) is a seekable VOD.
    if "dash+xml" in ct or u.endswith(".mpd") or (head.lstrip()[:1] == b"<" and b"<MPD" in head):
        if b"<MPD" in head:
            return ("dash", b'type="dynamic"' not in head, "mpd", False)
        return ("dash", None, "mpd", False)
    head_low = head.lstrip()[:15].lower()
    if "text/html" in ct or head_low.startswith((b"<!doctype", b"<html")):
        return ("page", None, "", False)
    if ct.startswith(("video/", "audio/")) or u.endswith((".mp4", ".webm", ".m4v", ".mov", ".mkv")):
        return ("file", True, "webm" if ("webm" in ct or u.endswith(".webm")) else "mp4", False)
    return ("page", None, "", False)




# ---- Source builders ------------------------------------------------------------------------------

def _auth_for(url, headers, encryption=""):
    """What fetching url needs: the replayed headers, whether it's signed for this IP, when it expires."""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url or "").query)
    expires = None
    for k in ("expires", "expire", "exp"):
        v = (q.get(k) or [""])[0]
        if v.isdigit():
            expires = float(v)
            break
    return Auth(headers=dict(headers or {}), ip_bound="ip" in q, expires_at=expires, encryption=encryption)


def _audio_rendition_uri(master_url, master_text):
    """The default (or first) separate audio rendition a master lists, absolute; '' when audio is muxed."""
    first = ""
    for ln in (master_text or "").splitlines():
        if ln.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in ln:
            m = re.search(r'URI="([^"]+)"', ln)
            if not m:
                continue
            uri = urllib.parse.urljoin(master_url, m.group(1))
            if "DEFAULT=YES" in ln:
                return uri
            first = first or uri
    return first


def _master_renditions(master_url, master_text, merged):
    """Every video rendition a master lists (all codecs, not one per height), plus any found only in
    other per-quality masters (merged), highest first."""
    from ..servers.manifest import ManifestAST
    out, seen = [], set()
    audio_uri = _audio_rendition_uri(master_url, master_text)
    ast = ManifestAST.from_string(master_text or "")
    for v in (ast.variants if ast.is_valid else []):
        if not v.uri:
            continue
        url = urllib.parse.urljoin(master_url, v.uri)
        seen.add(url)
        out.append(Rendition(url=url, height=v.height, fps=float(v.fps or 0), bandwidth=v.bandwidth,
                             vcodec=codec_family(v.codecs), acodec=audio_family(v.codecs),
                             audio="separate" if audio_uri else "muxed", audio_url=audio_uri))
    for v in merged or []:
        if v.get("url") and v["url"] not in seen:
            out.append(Rendition(url=v["url"], height=int(v.get("height") or 0), bandwidth=int(v.get("bw") or 0),
                                 vcodec=v.get("vcodec") or "", acodec=audio_family(v.get("codecs", ""))))
    for r in out:
        r.id = r.quality
    out.sort(key=lambda r: (r.height, r.bandwidth), reverse=True)
    return out


def _check_declared_codecs(renditions, playing_url, media_text, headers):
    """A master's CODECS can lie: faphouse's flixcdn masters declare avc1 for renditions whose init
    segments are av01 (the URLs say "1080.av1.mp4.m3u8"). Copying AV1 into MPEG-TS then reaches a renderer
    that can't decode it, and it sits at 0:00. For an fMP4 master, read the init segment of the playlist
    the page was playing (one small read a player makes anyway); when it names another codec family
    than the master declared for that rendition, trust the init for every rendition the master
    declared the same way (one packager, one lie)."""
    actual = hls_video_codecs(playing_url, headers, text=media_text)
    if len(actual) != 1:
        return
    real = next(iter(actual))
    playing = next((r for r in renditions if r.url == playing_url), None)
    declared = playing.vcodec if playing is not None else ""
    if playing is None:
        # the page played a playlist the master doesn't list by this URL: only act on a clear majority
        fams = {r.vcodec for r in renditions}
        declared = next(iter(fams)) if len(fams) == 1 else ""
    if not declared or declared == real:
        return
    fixed = [r for r in renditions if r.vcodec == declared]
    for r in fixed:
        r.vcodec = real
    log(f"stream: the master declares {declared} but the init segment is {real}; "
        f"trusting the init for {len(fixed)} rendition(s)", logging.WARNING)


def probe_hls(urls, headers, probe_media=True, guess=True):
    """Sniffed HLS URLs (newest first) -> Source. guess=False skips hunting for a master the URLs don't
    include (for a playlist already picked). probe_media=False never fetches a media playlist (a
    single-use signed one would be burnt), so liveness is then unknown."""
    model, master_url, variants, master_text, media_text = _hls_model(urls, headers, probe_media, guess)
    container = model["container"] if model["container"] in ("ts", "fmp4") else ""
    if variants:
        renditions = _master_renditions(master_url, master_text, variants)
        url = master_url
        if container == "fmp4" and media_text and renditions:
            _check_declared_codecs(renditions, model["source"], media_text, headers)
    else:
        src = model["source"]
        vc = hls_video_codecs(src, headers, text=media_text) if (media_text and container == "fmp4") else set()
        renditions = [Rendition(url=src, vcodec=(sorted(vc)[0] if len(vc) == 1 else ""), id="source")] if src else []
        url = src
    for r in renditions:
        r.container = r.container or container
    if media_text is None:
        kind = "unknown"
    else:
        kind = "live" if model["live"] else "vod"
    duration = window = 0.0
    if media_text:
        from ..servers.manifest import ManifestAST
        total = ManifestAST.from_string(media_text).total_duration()
        if kind == "vod":
            duration = total
        else:
            window = total
    playing = model["source"] if (variants and model["source"] != master_url) else ""
    return Source(protocol="hls", url=url, renditions=renditions,
                  timeline=Timeline(kind=kind, duration=duration, window_s=window,
                                    low_latency=bool(model["low_latency"])),
                  auth=_auth_for(url, headers, model["encryption"]),
                  castable=bool(model["castable"]), reason=model["reason"], playing_url=playing)


def probe(urls, headers=None, probe_media=True, guess=True):
    """Sniffed URLs (newest first) -> Source: HLS (master/ladder, timeline, codecs), DASH (heights from
    the MPD) or a progressive file. Logs one line describing what was found."""
    urls = [u for u in (urls or []) if isinstance(u, str) and u.startswith(("http://", "https://"))]
    headers = dict(headers or {})
    if not urls:
        return Source(castable=False, reason="unplayable")
    first = urls[0]
    if any(".m3u8" in u.split("?")[0].lower() for u in urls):
        src = probe_hls(urls, headers, probe_media, guess)
    else:
        kind, is_vod, container, ll = classify_url(first, headers)
        if kind == "page":
            src = Source(protocol="page", url=first, castable=False, reason="not-media")
        elif kind == "hls":
            src = probe_hls(urls, headers, probe_media, guess)
        elif kind == "dash":
            from ..servers.manifest import mpd_video_heights
            text = fetch_playlist(first, headers, timeout=6) or ""
            heights = mpd_video_heights(text) if "<MPD" in text else []
            text_low = text.lower()
            has_drm = "<contentprotection" in text_low or "cenc:default_kid" in text_low
            dash_dur = 0.0
            if "<MPD" in text:
                dash_kind = "live" if 'type="dynamic"' in text else "vod"
                m_dur = re.search(r'mediaPresentationDuration="([^"]+)"', text)
                if m_dur and dash_kind == "vod":
                    dash_dur = parse_iso8601_duration(m_dur.group(1))
            elif is_vod is True:
                dash_kind = "vod"
            elif is_vod is False:
                dash_kind = "live"
            elif 'type="static"' in text_low or "mediapresentationduration=" in text_low:
                dash_kind = "vod"
                m_dur = re.search(r'mediaPresentationDuration="([^"]+)"', text)
                if m_dur:
                    dash_dur = parse_iso8601_duration(m_dur.group(1))
            else:
                dash_kind = "unknown"
            src = Source(
                protocol="dash",
                url=first,
                renditions=[Rendition(url=first, height=h, id=f"{h}p") for h in heights],
                timeline=Timeline(kind=dash_kind, duration=dash_dur),
                auth=_auth_for(first, headers, "drm" if has_drm else ""),
                castable=not has_drm,
                reason="drm" if has_drm else "",
            )
        else:
            file_renditions = []
            seen_heights = set()
            for u in urls:
                h = infer_quality_from_url(u)
                if h and h not in seen_heights:
                    seen_heights.add(h)
                    file_renditions.append(Rendition(url=u, height=h, container=container, id=f"{h}p"))
            if not file_renditions:
                h0 = infer_quality_from_url(first)
                file_renditions = [Rendition(url=first, height=h0 or 0, container=container, id=f"{h0}p" if h0 else "file")]
            else:
                file_renditions.sort(key=lambda r: r.height, reverse=True)
            src = Source(protocol="file", url=first,
                         renditions=file_renditions,
                         timeline=Timeline(kind="vod"), auth=_auth_for(first, headers))
    log(f"probe: {src.describe()}")
    return src
