"""HLS reverse-proxy, DVR windowing, stream classification, and variant resolution."""

import atexit
import collections
from collections import OrderedDict
import datetime
import gzip
import http.server
import json
import math
import os
import re
import shutil
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape, unescape

from ..config import PROXY_ERR_FILE, _REPLAY, _SEG_SERVED
from ..utils import _pid_is_proxy, _redact_url, _safe_unlink, log

def _proxy_playlist_note(text):
    """Secret-free one-line description of a playlist the proxy served, to diagnose why a receiver
    rejects a load (media vs master, low-latency parts, fragmented-MP4, codecs, encryption). No URIs are
    included, so no signed query strings reach the log."""
    bits = ["master" if "#EXT-X-STREAM-INF" in text else "media"]
    if bits[0] == "master":
        codecs = re.findall(r'CODECS="([^"]+)"', text)
        if codecs:
            bits.append("codecs=" + ",".join(sorted({c.strip() for cs in codecs for c in cs.split(",")}))[:48])
    else:
        bits.append(f"segs={text.count('#EXTINF')}")
    if "#EXT-X-PART" in text or "#EXT-X-PRELOAD-HINT" in text:
        bits.append("LL")
    if "#EXT-X-MAP" in text:
        bits.append("fMP4")
    km = re.search(r"#EXT-X-KEY:[^\n]*METHOD=([A-Z0-9-]+)", text)
    if km:
        bits.append("enc=" + km.group(1))
    if "#EXT-X-ENDLIST" in text:
        bits.append("VOD")
    return " ".join(bits)


def _ll_fetch_url(source, req_path):
    """Build the origin URL for a low-latency playlist request: keep the source's own query (token) but
    drop any stale _HLS_msn/_HLS_part/_HLS_skip baked into it, and append only the receiver's current ones
    (from req_path). Duplicate _HLS_msn makes the origin replay the sniffed sequence and the stream stalls."""
    base, _, sq = source.partition("?")
    keep = "&".join(kv for kv in sq.split("&") if kv and not kv.split("=", 1)[0].startswith("_HLS_"))
    fwd = ""
    if "?" in req_path:
        fwd = "&".join(kv for kv in req_path.split("?", 1)[1].split("&") if kv.split("=", 1)[0].startswith("_HLS_"))
    q = "&".join(x for x in (keep, fwd) if x)
    return base + ("?" + q if q else "")


def _absolutize_mpd(text, manifest_url):
    """A DASH manifest served from the proxy must keep resolving its media against the source, not the
    proxy: a player resolves relative URLs from wherever it fetched the manifest. Top-level relative
    BaseURLs (direct under <MPD>, i.e. before the first Period) are joined onto the manifest URL; a
    manifest with no top-level base gets the manifest URL injected as one, which restores the original
    resolution root for everything deeper (a root-relative path keeps the source host, a
    directory-relative one the manifest's directory, and an absolute URL is never affected)."""
    from xml.sax.saxutils import escape, unescape
    m = re.search(r"<MPD\b[^>]*>", text)
    if not m:
        return text
    top_end = text.find("<Period")
    if top_end < 0:
        top_end = len(text)
    top = text[m.end():top_end]
    base_re = re.compile(r"(<BaseURL[^>]*>)([^<]*)(</BaseURL>)")
    tops = [t.strip() for _o, t, _c in base_re.findall(top)]
    if any(t and "://" not in unescape(t) for t in tops):
        def _fix(mo):
            t = unescape(mo.group(2).strip())
            if not t or "://" in t:
                return mo.group(0)
            return mo.group(1) + escape(urllib.parse.urljoin(manifest_url, t)) + mo.group(3)
        return text[:m.end()] + base_re.sub(_fix, top) + text[top_end:]
    if any(tops):
        return text                      # top-level bases are absolute; nothing resolves off the proxy
    return text[:m.end()] + "<BaseURL>" + escape(manifest_url) + "</BaseURL>" + text[m.end():]


def _mpd_video_heights(text):
    """Distinct video heights a DASH manifest offers, tallest first. Representations carry height=;
    audio ones carry none, and AdaptationSet-level maxHeight is a different (capitalised) attribute."""
    return sorted({int(h) for h in re.findall(r'\bheight="(\d+)"', text)}, reverse=True)


def _mpd_filter_height(text, height):
    """The manifest reduced to the video Representations at the chosen height (every codec at that
    height stays, so the player still picks one it can decode); audio is untouched. When no
    Representation matches, the full manifest comes back: a stale pick must not black out the cast."""
    blocks = re.compile(r"<Representation\b[^>]*?/>|<Representation\b.*?</Representation>", re.S)
    hexp = re.compile(r'\bheight="(\d+)"')
    if not any(m and int(m.group(1)) == height
               for m in (hexp.search(b) for b in blocks.findall(text))):
        return text
    def _keep(mo):
        m = hexp.search(mo.group(0))
        return mo.group(0) if (not m or int(m.group(1)) == height) else ""
    return blocks.sub(_keep, text)




def _seq_in(url):
    """The sequence number a segment url carries, or 0 when it is not numbered that way."""
    m = re.search(r"/sq/(\d+)", url)
    return int(m.group(1)) if m else 0


def _seq_url(tpl, n):
    """The same segment url with its sequence number replaced."""
    return re.sub(r"/sq/\d+", "/sq/%d" % n, tpl, count=1)


def _lmt_url(tpl, n):
    """The same segment url attributed to another of the source's media generations."""
    return re.sub(r"lmt%3D\d+", "lmt%%3D%d" % n, tpl)


def _reach(tpl, seq, answers, gens=6):
    """The url for this segment number, attributed to whichever generation actually holds it, or ''.
    A source's generations carry successive stretches of the numbering and do not overlap, so a
    number offered to the wrong one is refused rather than answered with another moment: what comes
    back for one that answers is the segment asked for."""
    base = _seq_url(tpl, seq)
    cur = _lmt_in(base)
    for n in ([cur - i for i in range(gens)] if cur else [0]):
        cand = _lmt_url(base, n) if cur else base
        if answers(cand):
            return cand
    return ""


def _lmt_in(url):
    m = re.search(r"lmt%3D(\d+)", url)
    return int(m.group(1)) if m else 0


def _dvr_anchor(text, base_url, back_s, answers, probes=9, keep=17280):
    """Where a replay of a live stream should start, this many seconds behind its edge, for a source
    that numbers its segments. Such a url can be asked for an earlier number, but the number only
    counts inside the media generation the url belongs to: read into another one it returns a
    different moment rather than an earlier one, which plays as content from the wrong time. So the
    deepest point that still answers is closed in on, and the replay starts there instead.

    text/base_url are the live playlist and where it came from; answers(url) reports whether a
    segment url returns media. Returns the anchor, or None when this source is not numbered that way,
    which is every source that is not a YouTube live stream.
    """
    segs = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    if not segs:
        return None
    tpl = urllib.parse.urljoin(base_url, segs[-1])
    m = re.search(r"/sq/(\d+)", tpl)
    if not m:
        return None
    live = int(m.group(1))
    durs = [float(x) for x in re.findall(r"#EXTINF:([\d.]+)", text)]
    dur = durs[-1] if durs else 0.0
    if dur <= 0:
        md = re.search(r"#EXT-X-TARGETDURATION:(\d+)", text)
        dur = float(md.group(1)) if md else 0.0
    if dur <= 0:
        return None
    want = max(1, live - int(round(max(0.0, back_s) / dur)))
    at = _reach(tpl, want, answers)
    seq = want
    if not at:
        # Further back than the source keeps. Close in on the oldest number it still answers for,
        # rather than refusing outright: the deepest it reaches is the most of the ask that exists.
        lo, hi = want, live          # lo is out of reach, hi is within it
        for _ in range(probes):
            if hi - lo <= 1:
                break
            mid = (lo + hi) // 2
            if _reach(tpl, mid, answers):
                hi = mid
            else:
                lo = mid
        seq = hi
        at = _reach(tpl, seq, answers)
    if not at or seq >= live:
        return None
    # Where the listing starts, which is not where playback does. A viewer who rewound an hour wants
    # to move around from there in both directions, so the replay carries everything the source still
    # holds and simply opens at the hour they asked for. The oldest kept is tried outright, since a
    # broadcast usually reaches past the span worth listing; closing in on it is for when it does not.
    floor = max(1, live - keep)
    if floor < seq:
        if not _reach(tpl, floor, answers):
            lo, hi = floor, seq      # lo is out of reach, hi is within it
            for _ in range(probes):
                if hi - lo <= 1:
                    break
                mid = (lo + hi) // 2
                if _reach(tpl, mid, answers):
                    hi = mid
                else:
                    lo = mid
            floor = hi
    else:
        floor = seq
    # The anchor carries the generation that holds it, so the playlist built from it asks the right
    # one for every segment it lists.
    return {"tpl": at, "seq": seq, "floor": floor, "dur": dur, "live": live, "want": want}


def _seg_answers(url, hdr_map):
    """Whether a segment url returns media, which is how a number is found to be within reach."""
    try:
        req = urllib.request.Request(url, headers=dict(hdr_map or {}))
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read(1)
        return True
    except Exception:
        return False


def _ver_at_least(ver, want):
    """True when a dotted version string such as '1.36' (a trailing letter allowed) is at least the
    tuple `want`."""
    return tuple(int(x) for x in re.findall(r"\d+", str(ver or ""))[:len(want)]) >= want


def _dvr_playlist(anchor, live, window_s):
    """The window of the broadcast on offer, ending at the edge it has reached now: a plain live
    playlist the player refetches, so the edge keeps growing and the oldest end moves forward with
    the broadcast, the same window the source publishes. It is cast as a live stream, which gets it
    the cast framework's own live bar over the whole window.

    Each entry names only its number. The url they are all built from is the proxy's, and writing it
    out in full on every line is what would make half a day weigh tens of megabytes."""
    dur = anchor["dur"]
    span = max(1, int(round(max(60.0, window_s) / dur)))
    first = max(1, live - span + 1)
    out = ["#EXTM3U", "#EXT-X-VERSION:3",
           f"#EXT-X-TARGETDURATION:{int(dur) + 1}", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
    for n in range(first, live + 1):
        out += [f"#EXTINF:{dur:.3f},", f"/s/{n}"]
    return "\n".join(out) + "\n"


def _cf_get(url, headers=None, timeout=12):
    """GET url and return (status, text). Uses curl_cffi with a browser TLS fingerprint when it is
    installed, since some hosts answer a plain client with a bot check; falls back to urllib."""
    h = {"User-Agent": "Mozilla/5.0", "Accept": "application/json, text/plain, */*"}
    h.update(headers or {})
    try:
        from curl_cffi import requests as _cr
        r = _cr.get(url, headers=h, timeout=timeout, impersonate="chrome")
        return r.status_code, r.text
    except ImportError:
        pass
    except Exception as e:
        log(f"recording: fetch {_redact_url(url)} -> {type(e).__name__}")
        return 0, ""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
            return r.getcode() or 200, r.read(2_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:
        log(f"recording: fetch {_redact_url(url)} -> {type(e).__name__}")
        return 0, ""


_KICK_REC = {}      # channel slug -> (media playlist url, resolved at)


# The #EXT-X-STREAM-INF attributes a recording's master gave its media playlist, by that playlist's
# url: a window is handed to the player behind a master built from them (see _window_master).
_REC_INF = {}
# Whether a Kick channel is live as of its last recording lookup, by channel slug.
_KICK_LIVE = {}


def _kick_live(page_url):
    """True when the Kick channel a page shows is live as of its last recording lookup."""
    m = re.match(r"https?://(?:www\.)?kick\.com/([A-Za-z0-9_.-]+)", page_url or "")
    return bool(m and _KICK_LIVE.get(m.group(1)))


def _window_master(rec):
    """A master playlist with one variant, the window's media playlist, carrying the codecs. Told the
    codecs up front, the player loads straight from the listing. Left to find them out, it reads a
    whole segment from the middle of the listing first, and on a window hours deep that is one of the
    recording's long segments: the read takes seconds, the player anchors its live edge to a listing
    that old, and a read that runs long has the load given up as unsupported."""
    inf = _REC_INF.get(rec, "")
    attrs = []
    for key in ("BANDWIDTH", "RESOLUTION", "FRAME-RATE"):
        m = re.search(key + r"=([^,\s]+)", inf)
        if m:
            attrs.append(f"{key}={m.group(1)}")
    m = re.search(r'CODECS="([^"]+)"', inf)
    attrs.append(f'CODECS="{m.group(1) if m else "avc1.4D402A,mp4a.40.2"}"')
    if not any(a.startswith("BANDWIDTH=") for a in attrs):
        attrs.insert(0, "BANDWIDTH=7000000")
    attrs.append("CLOSED-CAPTIONS=NONE")
    return "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-INDEPENDENT-SEGMENTS\n#EXT-X-STREAM-INF:" + ",".join(attrs) + "\n/win.m3u8\n"




def _kick_recording(page_url, quality=""):
    """The media playlist of the recording Kick keeps of a channel's running broadcast, or ''. The
    channel's current livestream names a video, and that video's source is the master playlist of
    a recording that grows for as long as the broadcast runs. The rendition is picked as the cast
    asked (a height, else the highest). Answers are kept for a minute per channel."""
    m = re.match(r"https?://(?:www\.)?kick\.com/([A-Za-z0-9_.-]+)", page_url or "")
    if not m:
        return ""
    slug = m.group(1)
    hit = _KICK_REC.get(slug)
    if hit and time.time() - hit[1] < 60:
        return hit[0]
    rec = ""
    try:
        st, body = _cf_get(f"https://kick.com/api/v2/channels/{slug}")
        live_id = (json.loads(body).get("livestream") or {}).get("id") if st == 200 else None
        if st == 200:
            _KICK_LIVE[slug] = bool(live_id)
        uuid = ""
        if live_id:
            st, body = _cf_get(f"https://kick.com/api/v1/channels/{slug}")
            for ls in (json.loads(body).get("previous_livestreams") or []) if st == 200 else []:
                if ls.get("id") == live_id:
                    uuid = (ls.get("video") or {}).get("uuid") or ""
                    break
        if uuid:
            st, body = _cf_get(f"https://kick.com/api/v1/video/{uuid}")
            master = json.loads(body).get("source") if st == 200 else ""
            if master:
                st, text = _cf_get(master)
                variants = _parse_master_variants(master, text) if st == 200 else []
                if variants:
                    want = re.match(r"(\d+)", quality or "")
                    pick = next((v for v in variants if want and int(v.get("height") or 0) == int(want.group(1))), None)
                    pick = pick or variants[0]
                    rec = pick["url"]
                    _REC_INF[rec] = pick.get("inf", "")
                    log(f"recording: kick keeps one of this broadcast ({pick['quality']} of {len(variants)} offered)")
        if not rec:
            log("recording: kick keeps none of this broadcast" + ("" if live_id else " (not live)"))
    except Exception as e:
        log(f"recording: kick lookup failed: {type(e).__name__}: {str(e)[:60]}")
    _KICK_REC[slug] = (rec, time.time())
    return rec


def _window_playlist(text, base):
    """A growing recording's media playlist as an open live listing: the end marker and the playlist
    type go, so the player keeps refetching it and the edge keeps moving, and each segment is named
    by its own file under /r/ so the listing stays small over hours. Returns (listing, span in s)."""
    out, dur = [], 0.0
    for ln in text.splitlines():
        t = ln.strip()
        if not t:
            continue
        if t.startswith("#"):
            if t.startswith(("#EXT-X-ENDLIST", "#EXT-X-PLAYLIST-TYPE")):
                continue
            m = re.match(r"#EXTINF:([\d.]+)", t)
            if m:
                dur += float(m.group(1))
            out.append(t)
            continue
        if re.match(r"https?://", t):
            out.append("/p?u=" + urllib.parse.quote(urllib.parse.urljoin(base, t), safe=""))
        else:
            out.append("/r/" + t)
    return "\n".join(out) + "\n", dur


def _hls_entries(text):
    """(start datetime or None, duration, uri, discontinuity) per segment of a media playlist, plus
    the media sequence of its first entry. Dates come from the PROGRAM-DATE-TIME tags, carried
    forward by the durations where a segment has none of its own; discontinuity is True for a
    segment a DISCONTINUITY tag precedes."""
    out, pdt, dur, seq, disc = [], None, None, 0, False
    for ln in text.splitlines():
        ln = ln.strip()
        if ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                seq = int(ln.split(":", 1)[1])
            except ValueError:
                pass
        elif ln == "#EXT-X-DISCONTINUITY":
            disc = True
        elif ln.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            try:
                pdt = datetime.datetime.fromisoformat(ln.split(":", 1)[1].strip().replace("Z", "+00:00"))
            except ValueError:
                pdt = None
        elif ln.startswith("#EXTINF:"):
            try:
                dur = float(ln[8:].split(",")[0])
            except ValueError:
                dur = None
        elif ln and not ln.startswith("#"):
            out.append((pdt, dur or 0.0, ln, disc))
            pdt = (pdt + datetime.timedelta(seconds=dur or 0.0)) if pdt else None
            disc = False
    return out, seq


def _stitch_base(rec_text, rec_base):
    """The recording as the opening stretch of a stitched window: its segments as /r/ names, the
    span they cover, and the instant the last of them ends, which is where the live tail begins."""
    entries, _ = _hls_entries(rec_text)
    lines, dur, end = [], 0.0, None
    for pdt, d, uri, disc in entries:
        if disc and lines:
            lines.append("#EXT-X-DISCONTINUITY")
        if pdt and (not lines or disc):
            lines.append("#EXT-X-PROGRAM-DATE-TIME:" + pdt.isoformat().replace("+00:00", "Z"))
        lines.append(f"#EXTINF:{d:.3f},")
        lines.append("/p?u=" + urllib.parse.quote(urllib.parse.urljoin(rec_base, uri), safe="")
                     if re.match(r"https?://", uri) else "/r/" + uri)
        dur += d
        if pdt:
            end = pdt + datetime.timedelta(seconds=d)
    return {"lines": lines, "dur": dur, "end": end, "n": len(entries)}


def _stitch_tail(live_text, live_base, base_end, tail, last_seq):
    """Append to the tail the live segments not listed before: those with a sequence past the last
    one listed, leaving out any that begins before the recording's edge, which the recording covers.
    A segment announced earlier (see _tail_announce) is replaced by its listed self. Returns the
    last sequence listed. tail maps sequence -> (url, duration, start datetime, discontinuity)."""
    entries, seq0 = _hls_entries(live_text)
    for i, (pdt, d, uri, disc) in enumerate(entries):
        seq = seq0 + i
        if seq <= last_seq:
            continue
        last_seq = seq
        if base_end and pdt and pdt < base_end - datetime.timedelta(seconds=0.5):
            continue                          # covered by the recording
        tail[seq] = (urllib.parse.urljoin(live_base, uri), d, pdt, disc)
    return last_seq


def _tail_announce(live_text, live_base, tail, last_seq):
    """Add to the tail the segment the source announces ahead of listing it: the first PREFETCH
    line names the one being produced, which goes under the sequence after the last listed, with
    that one's duration and the instant it ends at. Its listing then replaces both. Returns the
    sequence added, or -1 when nothing is announced or it is in already."""
    pf = re.findall(r"^#EXT-X-PREFETCH:(\S+)", live_text, re.M)
    if not pf or last_seq < 0 or last_seq not in tail or (last_seq + 1) in tail:
        return -1
    url, d, pdt, _ = tail[last_seq]
    tail[last_seq + 1] = (urllib.parse.urljoin(live_base, pf[0]), d,
                          (pdt + datetime.timedelta(seconds=d)) if pdt else None, False)
    return last_seq + 1


def _stitched_text(base, tail):
    """The whole window as one open live playlist: the recording's segments, a discontinuity,
    then the live tail by sequence number. Only ever grows at its end. The target duration is the
    tail's, since that is the cadence the player reads the listing at and the distance it keeps
    from the edge; the recording's longer segments sit behind the edge, where neither matters."""
    _td = max((e[1] for e in tail.values()), default=2.0)
    out = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{max(1, int(_td + 0.5))}",
           "#EXT-X-MEDIA-SEQUENCE:0"]
    out += base["lines"]
    first = True
    for seq, (url, d, pdt, disc) in tail.items():
        if first or disc:
            out.append("#EXT-X-DISCONTINUITY")
            if pdt:
                out.append("#EXT-X-PROGRAM-DATE-TIME:" + pdt.isoformat().replace("+00:00", "Z"))
            first = False
        out.append(f"#EXTINF:{d:.3f},")
        out.append(f"/t/{seq}")
    return "\n".join(out) + "\n"


# The window's live tail on disk, under the temp directory, for as long as the cast runs. state maps
# a sequence to "wait" (listed, nobody fetching it yet), "busy" (being fetched; size is how much of
# it is on disk so far), "done" or "fail"; tried is the url the last fetch of it used, tries how
# many fetches of it have failed. A fetch is given three attempts before the segment is let go.
_WIN = {"dir": "", "state": {}, "size": {}, "tried": {}, "tries": {}, "cv": threading.Condition(),
        "bytes": 0, "failed": 0, "stop": False, "ended_at": 0.0}


def _win_cache_dir():
    """This cast's tail cache, created on first use and dropped when the cast ends."""
    with _WIN["cv"]:
        if not _WIN["dir"]:
            d = os.path.join(tempfile.gettempdir(), f"streaming-lan-cast-win-{os.getpid()}")
            os.makedirs(d, exist_ok=True)
            atexit.register(_win_cache_clear)
            _WIN["dir"] = d
        return _WIN["dir"]


def _win_cache_clear():
    """Drop this cast's tail cache, and any left behind by a cast proxy that has exited."""
    _WIN["stop"] = True
    if _WIN["dir"]:
        shutil.rmtree(_WIN["dir"], ignore_errors=True)
        _WIN["dir"] = ""
    try:
        names = os.listdir(tempfile.gettempdir())
    except OSError:
        return
    for name in names:
        m = re.fullmatch(r"streaming-lan-cast-win-(\d+)", name)
        if m and int(m.group(1)) != os.getpid() and not _pid_is_proxy(int(m.group(1))):
            shutil.rmtree(os.path.join(tempfile.gettempdir(), name), ignore_errors=True)


def _recording_among(candidates, fetch_text, quality=""):
    """The recording of a broadcast among sniffed playlists, told apart by content: a media playlist
    that ends in #EXT-X-ENDLIST (the window of a live stream never carries one), or a master whose
    first variant does. What gets cast is a media playlist either way: it names its segments directly,
    while a master adds a level of indirection whose own url can be session-scoped and outlive its
    usefulness.

    Which media playlist, though, is a question the sniffed ones cannot answer. They are whichever
    renditions the page's own player reached for, and a player that adapts reaches for several, so
    taking the first that ends leaves the cast on whatever the page happened to be watching. A master
    names the ladder, so when one is among the candidates the rendition is picked from there: the
    requested height, or the highest offered. Only with no master to read does a sniffed media
    playlist stand on its own.

    fetch_text(url) returns the playlist text or None. Returns the chosen url, or ''."""
    media, master, master_text = "", "", ""
    for u in candidates:
        t = fetch_text(u)
        if not t or not t.lstrip().startswith("#EXTM3U"):
            continue
        if "#EXT-X-STREAM-INF" in t:
            if master:
                continue
            v = next((ln.strip() for ln in t.splitlines() if ln.strip() and not ln.startswith("#")), "")
            vt = fetch_text(urllib.parse.urljoin(u, v)) if v else None
            if vt and "#EXT-X-ENDLIST" in vt:
                master, master_text = u, t
        elif "#EXT-X-ENDLIST" in t and not media:
            media = u
    if master:
        variants = _parse_master_variants(master, master_text)
        if variants:
            want = re.match(r"(\d+)", quality or "")
            pick = None
            if want:
                pick = next((v for v in variants if int(v.get("height") or 0) == int(want.group(1))), None)
            pick = pick or variants[0]          # highest, which is what "best" and no pick both mean
            log(f"recording: {pick['quality']} of {len(variants)} offered"
                + (f" (asked for {quality})" if quality else ""))
            return pick["url"]
    return media or master


def _fetch_playlist(url, hdr_map, timeout=8):
    """GET an .m3u8 with the sniffed headers; return its body text, or None on any error (logging the
    HTTP status so a wrong guessed name (404) reads differently from a signature-locked one (403))."""
    try:
        h = dict(hdr_map or {}); h.setdefault("User-Agent", "Mozilla/5.0")
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
            return r.read(2_000_000).decode("utf-8", "replace")
    except Exception as e:
        code = getattr(e, "code", None)
        log(f"variants: fetch {_redact_url(url)} -> {('HTTP ' + str(code)) if code else type(e).__name__}")
        return None


def _page_hls_ladder(page_url, hdr_map):
    """Some players inline the whole quality ladder in the watch-page HTML - a JSON list of {quality, url}
    HLS renditions - before the player fetches any single one, so the sniffer only ever sees the playing
    quality's playlist and the menu looks empty/thin. Fetch the page with the page's own headers and read
    those already-signed per-quality master URLs so the menu is complete. Returns {height:int -> url},
    header-authenticated and bounded; empty on any failure (never raises)."""
    if not (page_url or "").startswith(("http://", "https://")):
        return {}
    try:
        h = dict(hdr_map or {}); h.setdefault("User-Agent", "Mozilla/5.0")
        with urllib.request.urlopen(urllib.request.Request(page_url, headers=h), timeout=6) as r:
            html = r.read(2_000_000).decode("utf-8", "replace")
    except Exception:
        return {}
    if ".m3u8" not in html:
        return {}
    ladder = {}
    for o in re.findall(r'\{(?:[^{}]|"[^"]*")*\}', html):        # each flat JSON object in the page
        if ".m3u8" not in o:
            continue
        qm = re.search(r'"(?:quality|label|res|height)"\s*:\s*"?(\d{3,4})p?"?', o)
        um = re.search(r'"(?:videoUrl|url|src|file|manifest)"\s*:\s*"([^"]*\.m3u8[^"]*)"', o)
        if not (qm and um):
            continue
        hgt = int(qm.group(1))
        if not (100 <= hgt <= 4320):
            continue
        try:
            u = json.loads('"' + um.group(1) + '"')             # unescape the JS string (\/ etc.) safely
        except Exception:
            u = um.group(1).replace("\\/", "/")
        ladder[hgt] = u
    return ladder


def _codec_family(codecs):
    """Coarse video-codec family from an HLS/DASH CODECS string, for compatibility decisions
    ('' if none/audio-only)."""
    c = (codecs or "").lower()
    if "avc1" in c or "avc3" in c or "h264" in c:
        return "h264"
    if "hvc1" in c or "hev1" in c or "hevc" in c or "h265" in c:
        return "hevc"
    if "vp09" in c or "vp9" in c:
        return "vp9"
    if "av01" in c:
        return "av1"
    if "vp08" in c or "vp8" in c:
        return "vp8"
    return "other" if any(t and not t.startswith("mp4a") and not t.startswith("ec-3") and not t.startswith("ac-3")
                          for t in c.split(",")) else ""


# H.264 first: the one video codec every Cast receiver decodes. When a master offers a resolution in
# several codecs, the most broadly castable is picked so the default plays anywhere; a receiver that
# reports wider support (see stream capabilities) can override this later.
_VCODEC_ORDER = {"h264": 4, "av1": 3, "hevc": 2, "vp9": 1, "vp8": 1}

# Max frame height a TV's H.264 decoder handles. ~1088 (1920x1088) is the near-universal cap regardless of
# panel size - 4K/8K TVs still decode H.264 only to ~1080p (they use HEVC/AV1 above that). A taller H.264
# rendition (a portrait / very-tall video) is auto-dropped to the tallest that fits. Overridable for the
# rare TV whose H.264 decoder genuinely does 4K (SLC_H264_MAXH=2160).
try:
    _H264_MAXH = int(os.environ.get("SLC_H264_MAXH", "1088") or 1088)
except ValueError:
    _H264_MAXH = 1088


def _parse_master_variants(url, text):
    """Video variants ([{quality, url, height, bw, codecs, vcodec}] highest-first, one per resolution) of
    an HLS master playlist body. [] if it carries no #EXT-X-STREAM-INF with a RESOLUTION (i.e. it is a
    media playlist, not a master). When a resolution is offered in several codecs the most broadly
    castable (H.264) is kept. Variant URIs are resolved against url."""
    lines = text.splitlines()
    out = []
    for i, ln in enumerate(lines):
        if not ln.startswith("#EXT-X-STREAM-INF"):
            continue
        mres = re.search(r"RESOLUTION=\d+x(\d+)", ln)
        if not mres:
            continue                                     # audio-only / no resolution -> not a pickable quality
        mfps = re.search(r"FRAME-RATE=([\d.]+)", ln)
        mbw = re.search(r"BANDWIDTH=(\d+)", ln)
        mcod = re.search(r'CODECS="([^"]+)"', ln)
        uri = next((s.strip() for s in lines[i + 1:] if s.strip() and not s.strip().startswith("#")), "")
        if not uri:
            continue
        height = int(mres.group(1)); fps = int(round(float(mfps.group(1)))) if mfps else 0
        codecs = mcod.group(1) if mcod else ""
        out.append({"quality": f"{height}p" + (str(fps) if fps > 30 else ""),
                    "url": urllib.parse.urljoin(url, uri), "height": height,
                    "bw": int(mbw.group(1)) if mbw else 0,
                    "codecs": codecs, "vcodec": _codec_family(codecs), "inf": ln.strip()})
    best = {}
    for v in out:
        cur = best.get(v["quality"])
        key = (_VCODEC_ORDER.get(v["vcodec"], 0), v["bw"])
        if cur is None or key > (_VCODEC_ORDER.get(cur["vcodec"], 0), cur["bw"]):
            best[v["quality"]] = v
    return sorted(best.values(), key=lambda v: (v["height"], v["bw"]), reverse=True)


_MASTER_NAMES = ("index.m3u8", "master.m3u8", "playlist.m3u8")


def _master_url_candidates(url):
    """Sibling- and parent-directory master-playlist URLs to try when a sniffed HLS URL is a media
    (variant) playlist. A player fetches the master once then rides a variant, so the sniffer usually
    captures the variant while the master sits beside it or one directory up (some hosts give each
    rendition its own subdirectory under a shared master). Renditions are commonly named by suffixing the
    master stem with '-'-joined tags (e.g. index-f3-v1-a1, hls-1080p-<hash>), so progressively dropping
    trailing '-' groups recovers stem candidates; the conventional index/master/playlist names are also
    tried, in the same directory first and then the parent. The query string is preserved (hosts sign the
    whole URL), the sniffed URL itself is excluded, and the list is bounded. Highest-priority first."""
    sp = urllib.parse.urlsplit(url)
    # Keep the auth token the host signs into the query, but drop the low-latency blocking-reload params
    # (_HLS_msn/_HLS_part/_HLS_skip): a master playlist has no parts, so a chunklist's _HLS_ query makes
    # the host reject the derived master URL.
    cq = "&".join(kv for kv in sp.query.split("&") if kv and not kv.split("=", 1)[0].lower().startswith("_hls_"))
    base, _, fname = sp.path.rpartition("/")
    stem = fname[:-5] if fname.endswith(".m3u8") else fname
    parts = stem.split("-")
    stems = [f"{'-'.join(parts[:i])}.m3u8" for i in range(1, len(parts))][:3]   # drop trailing '-' groups
    mc = re.match(r"chunklist_.*_([a-z]+)$", stem)   # chunklist_N_video_<n>_llhls -> llhls.m3u8 (LL master)
    if mc:
        stems.insert(0, mc.group(1) + ".m3u8")
    dirs = [(base, stems + list(_MASTER_NAMES))]
    parent = base.rpartition("/")[0]
    if parent and parent != base:
        # a rendition can live in its own subdirectory: try the shared master by the conventional names
        # and by the sniffed file's own name one level up (some packagers reuse the manifest filename).
        dirs.append((parent, [fname] + [n for n in _MASTER_NAMES if n != fname]))
    out, seen = [], set()
    for d, names in dirs:
        for nm in names:
            p = f"{d}/{nm}"
            if p == sp.path or p in seen:                # skip the sniffed URL itself / duplicates
                continue
            seen.add(p)
            out.append(urllib.parse.urlunsplit((sp.scheme, sp.netloc, p, cq, "")))
    return out[:8]


def _playlist_shape(text):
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


def _headers_list_to_map(headers):
    """['Referer=...', 'Cookie=...'] (the replay list) -> {'Referer': '...', ...} for a fetch. The first
    '=' splits, so a value that itself contains '=' (a signed URL) is preserved."""
    out = {}
    for h in (headers or []):
        name, sep, value = h.partition("=")
        if sep and name:
            out[name] = value
    return out


def _resolve_sniffed_master(urls, hdr_map):
    """From the HLS URLs a tab sniffed (newest-first), return (master_url, variants): the URL that is (or
    leads to) the multi-quality master and its video variants, highest-first. A player fetches the master
    once then rides a variant, and separate audio/video tracks or low-latency live playback only work when
    the *master* is cast (so the receiver pairs the tracks and adapts) - yet the sniffer usually reports a
    variant. So this tries each sniffed URL as a master, then falls back to guessing sibling/parent master
    URLs from the newest one (see _master_url_candidates), keeping the richest. Returns (newest_url, []) if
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
            text = _fetch_playlist(u, hdr_map, timeout=3)
            if u == urls[0]:
                first_text = text
            if text is None:
                continue
            vs = _parse_master_variants(u, text)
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
    done = _probe(likely)
    if not done and not best:
        _probe(_master_url_candidates(urls[0]) + deferred)
    variants = sorted(merged.values(), key=lambda v: (v["height"], v["bw"]), reverse=True)
    if variants:
        log(f"master: {best_url.split('?')[0][-52:]} -> {len(variants)} ({', '.join(v['quality'] for v in variants)})")
    else:
        log(f"master: none for {urls[0].split('?')[0][-52:]}{_playlist_shape(first_text)}")
    return best_url, variants, (best_text if best else first_text)


def _hls_variants(url, hdr_map):
    """Video variants (highest-first, one per resolution) of the master behind one sniffed URL, or [].
    Convenience wrapper over _resolve_sniffed_master for callers that hold a single URL."""
    return _resolve_sniffed_master([url], hdr_map)[1]


def _prefer_h264_codec(url):
    """Request H.264 in place of AV1 when a URL pins the video codec through a query param (e.g. a
    ...codec...=av1 selector). Cast targets decode H.264 universally but AV1 only spottily, so normalise
    to the broadly-decodable baseline rather than cast a codec the TV can't decode."""
    return re.sub(r'([?&][^=&]*codec[^=&]*=)av1(?=&|$)', r'\g<1>h264', url, flags=re.IGNORECASE)


def _media_signature(buf):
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


def _classify_stream(urls, hdr_map, probe_media=True):
    """Understand a sniffed HLS stream from its content, not its URL shape. Picks the media playlist to cast
    (resolving a master to its variants first) and describes the structure the cast path and the user need.
    Returns:
      {source, role: 'master'|'media', variants, video_codec, container: 'ts'|'fmp4'|'?',
       live: bool, low_latency: bool, separate_av: bool, encryption: ''|'aes-128'|'drm',
       castable: bool, reason: ''|'drm'}
    Reads at most one extra media playlist (for container/liveness/encryption). Header-authenticated,
    bounded. This is the general model every delivery type is reduced to."""
    urls = [_prefer_h264_codec(u) for u in urls]   # cast the broadly-decodable H.264 rendition, not AV1
    master_url, variants, master_text = _resolve_sniffed_master(urls, hdr_map)
    # With a real master use it; with no master cast a bare media playlist - but prefer a video/muxed one
    # over a separate audio-only rendition (a live stream splits video and audio into their own chunklists,
    # and the newest sniffed one is often the audio track, which alone plays as sound with no picture).
    # (_resolve_sniffed_master returns urls[0] as master_url even when it found no master, so key on variants.)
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
             "castable": bool(src), "reason": ""}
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
        mt = master_text if (master_text and not variants) else (_fetch_playlist(probe, hdr_map, timeout=3) if probe else None)
        if mt is None:
            # the probe couldn't read the media playlist (a signed chunklist can refuse a second fetch);
            # fall back to VOD rather than the initial live guess, since casting a VOD as live drops the
            # seek bar entirely, the worse outcome
            model["live"] = False
    else:
        # Don't fetch the media just to classify it: its signed URL can be single-use (some hosts' per-quality
        # variant playlist 410s on the 2nd fetch), and the proxy fetches it exactly once when it serves - so a
        # classify probe here would burn the token and leave the proxy with a 410. This path is only for a
        # quality picked from a video page's ladder, so it is VOD.
        mt = master_text if (master_text and not variants) else None
        model["live"] = False
    if mt:
        model["container"] = "fmp4" if ("#EXT-X-MAP" in mt or ".m4s" in mt) else ("ts" if ".ts" in mt else "?")
        model["live"] = not ("#EXT-X-ENDLIST" in mt or "PLAYLIST-TYPE:VOD" in mt)
        if "#EXT-X-PART" in mt or "PRELOAD-HINT" in mt:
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
                _h = dict(hdr_map or {})
                _h["Range"] = "bytes=0-65535"
                with urllib.request.urlopen(urllib.request.Request(_su, headers=_h), timeout=6) as _r:
                    _head = _r.read(65536)
            except Exception as _e:
                log(f"stream: image-named segment fetch failed ({type(_e).__name__}); rejecting")
            _kind, _at = _media_signature(_head)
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
    return model



def make_hls_proxy(source_url, hdr_map, tv="", media_kind="hls", quality="", fallbacks=None,
                   dvr_urls=None, dvr_anchor=None, relink=None):
    """Authenticating reverse-proxy for the receiver. Injects the sniffed headers/token the CDN
    requires and adds Access-Control-Allow-Origin so the https receiver can fetch this http LAN
    endpoint. media_kind 'hls' rewrites every playlist URL to route back through here (so segments and
    nested playlists inherit those headers + CORS); 'file' streams a direct media file at /live.<ext>
    and forwards byte-range requests so the receiver can seek; 'dash' serves the manifest at /live.mpd
    with its URLs resolved against the source, and the receiver fetches the media from the origin.
    relink() resolves the page again and returns the new source URL. The proxy calls it when the
    source refuses the URL being served, since a signed URL can stop being accepted mid-cast."""
    HDRS = dict(hdr_map or {})
    HDRS.setdefault("User-Agent", "Mozilla/5.0")
    # Mimic a browser's in-player fetch. Some CDNs hotlink-protect their segments by requiring the
    # Sec-Fetch-* headers a real player request carries (they 403/decoy anything that looks like a
    # non-browser fetch), even with no token or cookie. Sec-Fetch-Site must MATCH what a browser sends:
    # same-origin when the player and the media share a host, else cross-site (a mismatched value can trip
    # the check). Derive it from the sniffed Referer vs the media host; default same-origin when there's no
    # Referer (an in-player same-origin fetch, e.g. the player embedded on its own CDN). setdefault -> a
    # sniffed value still wins.
    HDRS.setdefault("Accept", "*/*")
    _ref = next((v for k, v in HDRS.items() if k.lower() == "referer"), "")
    _mh = urllib.parse.urlsplit(source_url).netloc
    HDRS.setdefault("Sec-Fetch-Site",
                    "cross-site" if (_ref and urllib.parse.urlsplit(_ref).netloc != _mh) else "same-origin")
    HDRS.setdefault("Sec-Fetch-Mode", "cors")
    HDRS.setdefault("Sec-Fetch-Dest", "empty")

    # Keep-alive session: reuse CDN connections so each segment doesn't pay a fresh TLS handshake
    # (per-segment handshakes add latency that can stall playback). Falls back to urllib if the
    # requests library is unavailable.
    class _UpstreamError(Exception):
        def __init__(self, code): self.code = code
    try:
        import requests
        _sess = requests.Session()
        # curl_cffi fetches with a real browser's TLS/HTTP2 fingerprint, which a CDN bot-check that
        # refuses a plain HTTP client accepts. Hosts signal that refusal as 403 or 410. Optional
        # dependency: when it's absent the refusal stands (no retry).
        try:
            from curl_cffi import requests as _cffi_requests
            _cffi_sess = _cffi_requests.Session()
        except Exception:
            _cffi_sess = None

        class _Resp:
            # .read() over iter_content (curl_cffi exposes the streamed body only there, not via .content):
            # read(-1) drains the whole body, read(n>=0) yields the next chunk.
            def __init__(self, r): self.headers = r.headers; self._it = r.iter_content(chunk_size=65536)
            def read(self, n=-1):
                if n is None or n < 0:
                    return b"".join(self._it)
                try:
                    return next(self._it)
                except StopIteration:
                    return b""

        # Headers the browser impersonation sets itself to match its fingerprint - our sniffed values would
        # desync it, so on the retry keep only the request-specific ones (Referer/Origin/Cookie/...).
        _IMPERSONATE_OWNS = ("user-agent", "accept", "accept-encoding", "accept-language",
                             "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest")

        def _fetch(url, timeout=10):
            r = _sess.get(url, headers=HDRS, stream=True, timeout=timeout)
            if r.status_code in (403, 410) and _cffi_sess is not None:
                r.close()
                hdrs = {k: v for k, v in HDRS.items() if k.lower() not in _IMPERSONATE_OWNS}
                r = _cffi_sess.get(url, headers=hdrs, stream=True, timeout=timeout, impersonate="chrome")
            if r.status_code >= 400:
                code = r.status_code; r.close(); raise _UpstreamError(code)
            return _Resp(r)

        def _fetch_ranged(url, range_hdr, timeout=15):
            h = dict(HDRS)
            if range_hdr:
                h["Range"] = range_hdr
            r = _sess.get(url, headers=h, stream=True, timeout=timeout)
            if r.status_code in (403, 410) and _cffi_sess is not None:
                r.close()
                ch = {k: v for k, v in h.items() if k.lower() not in _IMPERSONATE_OWNS}
                r = _cffi_sess.get(url, headers=ch, stream=True, timeout=timeout, impersonate="chrome")
            return r.status_code, r.headers, r.iter_content(65536), r
    except ImportError:
        def _fetch(url, timeout=10):
            try:
                return urllib.request.urlopen(urllib.request.Request(url, headers=HDRS), timeout=timeout)
            except urllib.error.HTTPError as e:
                raise _UpstreamError(e.code)

        def _fetch_ranged(url, range_hdr, timeout=15):
            h = dict(HDRS)
            if range_hdr:
                h["Range"] = range_hdr
            try:
                r = urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout)
                status = r.getcode() or 200
            except urllib.error.HTTPError as e:
                status, r = e.code, e
            def _it():
                while True:
                    c = r.read(65536)
                    if not c:
                        break
                    yield c
            return status, r.headers, _it(), r

    def _rewrite(text, base):
        # point every URL (segment, variant, key, map) at /p?u=<absolute> so it stays proxied
        out = []
        for ln in text.splitlines():
            s = ln.rstrip("\r")
            if not s.strip():
                out.append(s); continue
            if s.startswith("#"):
                m = re.search(r'URI="([^"]+)"', s)
                if m:
                    au = urllib.parse.urljoin(base, m.group(1))
                    s = s[:m.start(1)] + "/p?u=" + urllib.parse.quote(au, safe="") + s[m.end(1):]
                out.append(s); continue
            au = urllib.parse.urljoin(base, s.strip())
            out.append("/p?u=" + urllib.parse.quote(au, safe=""))
        return "\n".join(out) + "\n"

    def _qparam(path, key):
        """Every value for a query key, unquoted without parse_qs's +->space rule - a proxied segment url
        can carry a literal '+' in a base64 signature that '+'->space would corrupt into a 404."""
        qs = path.split("?", 1)[1] if "?" in path else ""
        return [urllib.parse.unquote(kv[len(key) + 1:]) for kv in qs.split("&") if kv.startswith(key + "=")]

    dbg = {"m3u8": False, "seg": False, "segn": 0, "refused": False, "err": 0, "dewrap": False, "frange": 0, "paths": set()}   # log the first of each event only once
    cur = {"src": source_url}      # the playlist being served; recovery below may move it to a fallback
    _spawned = time.monotonic()
    _fallbacks = [f for f in (fallbacks or []) if isinstance(f, str) and f.startswith(("http://", "https://"))]
    _relink_lock = threading.Lock()
    _relink_at = [0.0]

    def _relink_src(stale):
        """The source url to serve once `stale` is refused: newly resolved from the page, or '' when
        there is none. Requests refused together share one resolve, and a new one runs at most
        every 20s."""
        with _relink_lock:
            if cur["src"] != stale:
                return cur["src"]          # a request refused at the same time already resolved it
            if not relink or time.monotonic() - _relink_at[0] < 20:
                return ""
            _relink_at[0] = time.monotonic()
            src = relink() or ""
            if src and src != stale:
                cur["src"] = src
                log(f"proxy: source url refused; resolved the page again -> "
                    f"{_redact_url(src).rsplit('/', 1)[-1][:40]}")
                return src
            log("proxy: source url refused; resolving the page again gave no new url")
            return ""

    # --- The live tail of a window stitched to the live edge -------------------------------------
    # The source serves a live segment for only a few minutes after it leaves its listing, while
    # the window has to offer every one of them until the cast ends. So the listing is read here
    # every second, each new segment is fetched the moment it is known and written under the tail
    # cache, and /t/<seq> serves it from there. The segment the source announces ahead of listing
    # it is fetched as well: it arrives as it is produced, which puts its last byte in the cache
    # the moment the segment ends.
    def _tail_source_text():
        """The live listing, from a url re-resolved from the page once this one is refused."""
        try:
            return _fetch(cur["src"], timeout=6).read().decode("utf-8", "replace")
        except _UpstreamError:
            _fresh = _relink_src(cur["src"])
            if not _fresh:
                raise
            return _fetch(_fresh, timeout=6).read().decode("utf-8", "replace")

    def _tail_fetch(seq, out=None, begin=None):
        """Fetch tail segment `seq` into the cache, handing each piece to `out` as it arrives when a
        receiver is waiting on it; begin() is called ahead of the first piece, so the response's
        status can wait for the fetch to produce something. The entry is already marked busy by
        the caller. True once the file is complete."""
        _ent = (_REPLAY["tail"] or {}).get(seq)
        _path = os.path.join(_win_cache_dir(), f"{seq}.ts")
        _n = 0
        try:
            if not _ent:
                raise _UpstreamError(404)
            with _WIN["cv"]:
                _WIN["tried"][seq] = _ent[0]
            os.makedirs(os.path.dirname(_path), exist_ok=True)
            with open(_path, "wb") as f:
                r = _fetch(_ent[0], timeout=12)
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    f.flush()
                    _n += len(chunk)
                    if out is not None:
                        # A receiver that stops reading (it moved elsewhere) does not stop the
                        # fetch: the segment is kept for whenever it is asked for again.
                        try:
                            if begin is not None:
                                begin()
                                begin = None
                            out.write(chunk)
                            if time.monotonic() - _SEG_SERVED["at"] > 0.5:
                                _SEG_SERVED["at"] = time.monotonic()
                        except OSError:
                            out = None
                    with _WIN["cv"]:
                        _WIN["size"][seq] = _n
                        _WIN["cv"].notify_all()
            if _n == 0:
                raise _UpstreamError(204)
            with _WIN["cv"]:
                _WIN["state"][seq] = "done"
                _WIN["bytes"] += _n
                _WIN["cv"].notify_all()
            return True
        except Exception as e:
            with _WIN["cv"]:
                _WIN["tries"][seq] = _WIN["tries"].get(seq, 0) + 1
                _WIN["state"][seq] = "wait" if _WIN["tries"][seq] < 3 else "fail"
                _WIN["size"].pop(seq, None)
                _WIN["failed"] += 1
                _nf = _WIN["failed"]
                _WIN["cv"].notify_all()
            try:
                os.remove(_path)
            except OSError:
                pass
            if _nf <= 5 or _nf % 50 == 0:
                _why = e.code if isinstance(e, _UpstreamError) else type(e).__name__
                log(f"proxy: tail segment {seq} could not be fetched ({_why}); {_nf} so far")
            return False

    def _tail_worker():
        """Fetches the tail segments nothing has reached for yet, newest first: the edge is what is
        being played, and the rest has minutes before the source stops serving it."""
        while True:
            with _WIN["cv"]:
                while True:
                    _pend = [k for k, v in _WIN["state"].items() if v == "wait"]
                    if _pend or _WIN["stop"]:
                        break
                    _WIN["cv"].wait(1.0)
                if _WIN["stop"]:
                    return
                _seq = max(_pend)
                _WIN["state"][_seq] = "busy"
                _WIN["size"][_seq] = 0
            _tail_fetch(_seq)

    def _tail_serve(seq, h):
        """Answer a receiver's request for tail segment `seq` from the cache, following the file as
        a worker fills it, or fetching the segment here when nobody has yet. An error status goes
        out while nothing has been sent; once the body has begun, a failure ends the connection
        and the receiver's retry gets it again."""
        _path = os.path.join(_win_cache_dir(), f"{seq}.ts")
        with _WIN["cv"]:
            _st = _WIN["state"].get(seq)
            if _st in (None, "wait", "fail"):
                _WIN["state"][seq] = "busy"
                _WIN["size"][seq] = 0
                _st = "mine"

        def _head(length=None):
            h.send_response(200)
            h.send_header("Content-Type", "video/mp2t")
            h._cors(([("Content-Length", str(length))] if length is not None else []) + [("Connection", "close")])
            h.end_headers()

        if _st == "done":
            _n = os.path.getsize(_path)
            _head(_n)
            with open(_path, "rb") as f:
                shutil.copyfileobj(f, h.wfile, 262144)
            _SEG_SERVED["at"] = time.monotonic()
            return
        if _st == "mine":
            _begun = []
            if not _tail_fetch(seq, h.wfile, lambda: (_head(), _begun.append(1))) and not _begun:
                h.send_error(502)
            _SEG_SERVED["at"] = time.monotonic()
            return
        # Being fetched by a worker: hand over what has landed, then each piece as it does. The
        # worker creates the file right after marking the entry busy; wait for that.
        _until = time.monotonic() + 15.0
        while not os.path.exists(_path) and time.monotonic() < _until:
            with _WIN["cv"]:
                if _WIN["state"].get(seq) != "busy":
                    break
                _WIN["cv"].wait(0.1)
        with _WIN["cv"]:
            _st = _WIN["state"].get(seq)
        if _st == "done" and os.path.exists(_path):
            _tail_serve(seq, h)             # it completed while this waited
            return
        if _st != "busy" or not os.path.exists(_path):
            h.send_error(502)              # the fetch failed; the receiver's retry fetches it here
            return
        _head()
        _sent = 0
        with open(_path, "rb") as f:
            while True:
                with _WIN["cv"]:
                    while _WIN["state"].get(seq) == "busy" and _WIN["size"].get(seq, 0) <= _sent:
                        _WIN["cv"].wait(0.2)
                    _st, _have = _WIN["state"].get(seq), _WIN["size"].get(seq, 0)
                if _st not in ("busy", "done"):
                    return
                chunk = f.read(262144)
                if chunk:
                    h.wfile.write(chunk)
                    _sent += len(chunk)
                    _SEG_SERVED["at"] = time.monotonic()
                elif _st == "done" and _sent >= _have:
                    return

    def _tail_keeper():
        """Builds the window and keeps it growing: the recording as it stands when the cast starts,
        read once, as the base; then the live listing read every second, each segment it adds
        fetched as it appears."""
        _rt = ""
        for _ in range(3):
            try:
                _rt = _fetch(_REPLAY["rec"], timeout=8).read().decode("utf-8", "replace")
            except Exception:
                _rt = ""
            if _rt.lstrip().startswith("#EXTM3U"):
                break
            time.sleep(1.0)
        _b = (_stitch_base(_rt, _REPLAY["rec"]) if _rt.lstrip().startswith("#EXTM3U")
              else {"lines": [], "dur": 0.0, "end": None, "n": 0})
        with _WIN["cv"]:
            _REPLAY["base"] = _b
            _REPLAY["tail"] = OrderedDict()
        if _b["n"]:
            log(f"proxy: window base is {_b['n']} recording segments, {_b['dur'] / 3600:.2f}h, "
                f"ending {_b['end'].strftime('%H:%M:%S') if _b['end'] else '?'} UTC")
        else:
            log("proxy: the recording could not be read; the window starts at the live edge")
        for _ in range(2):
            threading.Thread(target=_tail_worker, daemon=True).start()
        _err_at, _rep_at, _ended = 0.0, time.monotonic(), False
        while not _WIN["stop"]:
            _t0 = time.monotonic()
            try:
                _text = _tail_source_text()
            except Exception as e:
                _text = ""
                if time.monotonic() - _err_at > 60:
                    _err_at = time.monotonic()
                    _why = e.code if isinstance(e, _UpstreamError) else type(e).__name__
                    log(f"proxy: the live listing could not be read ({_why}); the tail waits")
            if _text.lstrip().startswith("#EXTM3U"):
                with _WIN["cv"]:
                    _tail = _REPLAY["tail"]
                    _was, _n0 = _REPLAY["tail_seq"], len(_tail)
                    _REPLAY["tail_seq"] = _stitch_tail(_text, cur["src"], _b["end"], _tail, _was)
                    _tail_announce(_text, cur["src"], _tail, _REPLAY["tail_seq"])
                    for _sq, _e in _tail.items():
                        _st = _WIN["state"].get(_sq)
                        if _st is None or (_st == "fail" and _WIN["tried"].get(_sq) != _e[0]):
                            _WIN["state"][_sq] = "wait"
                    if _was < 0 and _REPLAY["tail_seq"] >= 0:
                        _t0s = next(iter(_tail.values()))[2]
                        log(f"proxy: live tail starts at sequence {next(iter(_tail))}"
                            + (f", {_t0s.strftime('%H:%M:%S')} UTC" if _t0s else ""))
                    if len(_tail) != _n0 or _REPLAY["tail_seq"] != _was or not _REPLAY["rec_text"]:
                        _REPLAY["rec_text"] = _stitched_text(_b, _tail)
                        _REPLAY["rec_dur"] = _b["dur"] + sum(e[1] for e in _tail.values())
                    _WIN["cv"].notify_all()
                if "#EXT-X-ENDLIST" in _text and not _ended:
                    _ended = True
                    log("proxy: the broadcast ended; the window stays as it is")
                    _WIN["ended_at"] = time.monotonic()
            if time.monotonic() - _rep_at > 600:
                _rep_at = time.monotonic()
                with _WIN["cv"]:
                    _kept = sum(1 for v in _WIN["state"].values() if v == "done")
                    _gb, _nf = _WIN["bytes"] / 1e9, _WIN["failed"]
                log(f"proxy: the tail holds {_kept} live segments, {_gb:.2f} GB on disk"
                    + (f"; {_nf} could not be fetched" if _nf else ""))
            time.sleep(max(0.2, (5.0 if _ended else 1.0) - (time.monotonic() - _t0)))

    if _REPLAY["rec"] and _REPLAY["stitch"]:
        threading.Thread(target=_tail_keeper, daemon=True).start()
    _dvrs = [f for f in (dvr_urls or []) if isinstance(f, str) and f.startswith(("http://", "https://"))]
    _dvr = {"src": None, "text": None, "at": 0.0}   # resolved recording playlist, briefly cached
    if dvr_anchor:
        _REPLAY.update(anchor=dvr_anchor, t0=time.monotonic())

    # In-flight direct-file responses. Seeking makes the receiver stop reading the response it has and
    # open a new range request, so the old one is left blocked writing to a socket nobody drains while
    # still holding its upstream connection. Hosts that serve a limited number of connections at a time
    # then keep the new request waiting, which shows up as a seek that hangs. Each new file request
    # therefore supersedes the ones the receiver left behind.
    _files, _files_lock, _files_seq = {}, threading.Lock(), [0]

    def _claim_file_stream(sock):
        """Register this response and drop the ones the receiver stopped reading. A stream still
        delivering bytes is left alone, so a player that fetches over several connections keeps them."""
        now = time.monotonic()
        with _files_lock:
            _files_seq[0] += 1
            for st in _files.values():
                if st["sock"] is sock or now - st["wrote"] < 1:
                    continue
                st["live"] = False
                if st["up"] is not None:
                    try:
                        st["up"].close()           # hand the upstream connection back
                    except Exception:
                        pass
                try:
                    st["sock"].shutdown(socket.SHUT_RDWR)   # release a write that nobody is reading
                except OSError:
                    pass
            _files[_files_seq[0]] = {"sock": sock, "up": None, "live": True, "wrote": now}
            return _files_seq[0]

    def _track_file_stream(fid, up):
        """Attach the upstream response to a claimed stream; False once it has been superseded."""
        with _files_lock:
            st = _files.get(fid)
            if st is None:
                return False
            st["up"] = up
            return st["live"]

    def _file_stream_tick(fid):
        """Mark progress on a stream and report whether it is still wanted."""
        with _files_lock:
            st = _files.get(fid)
            if st is None:
                return False
            st["wrote"] = time.monotonic()
            return st["live"]

    def _drop_file_stream(fid, up):
        with _files_lock:
            _files.pop(fid, None)
        if up is not None:
            try:
                up.close()
            except Exception:
                pass

    def _align_to_request(req_range, status, uh):
        """Ranging headers to answer with, plus how many leading bytes to drop, when the host starts a
        range response earlier than asked (some ignore Range and send the file from the top). Keeping
        the receiver's own offsets is what lets it seek: bytes delivered under the wrong offset decode
        at the wrong timestamp, leaving the playhead in a hole. Returns (status, range, length, skip)."""
        crange, clen = uh.get("Content-Range"), uh.get("Content-Length")
        m = re.match(r"bytes=(\d+)-", req_range or "")
        if not m:
            return status, crange, clen, 0
        want = int(m.group(1))
        got = re.match(r"bytes\s+(\d+)-\d*/(\d+|\*)", crange or "")
        if got:
            start, total = int(got.group(1)), (None if got.group(2) == "*" else int(got.group(2)))
        elif status == 200:
            start = 0
            total = int(clen) if (clen or "").isdigit() else None
        else:
            return status, crange, clen, 0
        if start >= want:
            return status, crange, clen, 0
        skip = want - start
        if total is None:
            return status, crange, clen, skip
        return 206, f"bytes {want}-{total - 1}/{total}", str(total - want), skip

    class HlsProxy(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def _foreign(self):
            return self.client_address[0] not in (tv, "127.0.0.1")
        def _cors(self, extra=()):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Cache-Control", "no-store")
            for k, v in extra:
                self.send_header(k, v)
        def do_OPTIONS(self):
            self.send_response(204); self._cors(); self.send_header("Content-Length", "0"); self.end_headers()
        def _serve_m3u8(self, text, base):
            body = _rewrite(text, base).encode()
            self.send_response(200); self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self._cors([("Content-Length", str(len(body))), ("Connection", "close")]); self.end_headers()
            self.wfile.write(body)
        def do_GET(self):
            if self._foreign():
                if not dbg["refused"]:
                    dbg["refused"] = True
                    log(f"proxy: REFUSED {self.client_address[0]} (cast target is {tv}): client can't reach the stream")
                self.send_error(403); return
            p = self.path.split("?", 1)[0]
            res_tail = p                      # what we're serving, for an upstream-error log
            if _dvrs and len(dbg["paths"]) < 6 and p not in dbg["paths"]:
                dbg["paths"].add(p)
                log(f"proxy: target requested {p}")
            try:
                if media_kind == "file":
                    # Direct media file: forward the receiver's Range so it can seek; relay the ranging
                    # headers (status 206 + Content-Range) the player needs.
                    req_range = self.headers.get("Range")
                    fid, up = _claim_file_stream(self.connection), None
                    try:
                        status, uh, body_it, up = _fetch_ranged(source_url, req_range)
                        if not _track_file_stream(fid, up):
                            return
                        ct = uh.get("Content-Type") or ""
                        if not ct.startswith("video/"):   # many direct-download hosts serve the file as
                            ct = "video/webm" if p.endswith(".webm") else "video/mp4"   # octet-stream; the receiver needs a video type
                        status, crange, clen, skip = _align_to_request(req_range, status, uh)
                        extra = [("Accept-Ranges", "bytes")]
                        if crange:
                            extra.append(("Content-Range", crange))
                        if clen is not None:
                            extra.append(("Content-Length", clen))
                        else:
                            extra.append(("Connection", "close"))
                        if dbg["frange"] < 60:
                            dbg["frange"] += 1
                            log(f"proxy: file {req_range or 'from the top'} -> upstream {status} "
                                f"{uh.get('Content-Range') or 'unranged'}"
                                + (f", trimming {skip}B to line up" if skip else ""))
                        self.send_response(status)
                        self.send_header("Content-Type", ct)
                        self._cors(extra); self.end_headers()
                        for chunk in body_it:
                            if not _file_stream_tick(fid):
                                self.close_connection = True
                                break
                            if not chunk:
                                continue
                            if skip:
                                if len(chunk) <= skip:
                                    skip -= len(chunk); continue
                                chunk, skip = chunk[skip:], 0
                            self.wfile.write(chunk)
                    finally:
                        _drop_file_stream(fid, up)
                    return
                if p == "/dvr.m3u8" and _dvrs:
                    # The recording of the broadcast being cast live. Resolved lazily (first candidate
                    # whose fetch is an HLS playlist) and cached briefly: a rewound player refetches
                    # nothing, and a growing snapshot stays reasonably fresh across seeks.
                    now = time.time()
                    if _dvr["text"] is None or now - _dvr["at"] > 8:
                        def _txt(u):
                            try:
                                return _fetch(u).read().decode("utf-8", "replace")
                            except Exception:
                                return None
                        if _dvr["src"] is None:
                            _dvr["src"] = _recording_among(_dvrs, _txt, quality) or None
                        if _dvr["src"]:
                            t = _txt(_dvr["src"])
                            if t:
                                _dvr.update(text=t, at=now)
                    if _dvr["text"] is None:
                        self.send_error(404)
                        return
                    if not dbg.get("dvr"):
                        dbg["dvr"] = True
                        log(f"proxy: receiver fetched /dvr.m3u8 [{_proxy_playlist_note(_dvr['text'])}]")
                    self._serve_m3u8(_dvr["text"], _dvr["src"])
                    return
                if media_kind == "dash" and p == "/live.mpd":
                    # Fetched from the source per request, so a dynamic manifest refreshes through the
                    # proxy; the media itself is fetched by the receiver straight from the origin, which
                    # the absolutized URLs point at.
                    r = _fetch(source_url)
                    text = r.read().decode("utf-8", "replace")
                    if not dbg["m3u8"]:
                        dbg["m3u8"] = True
                        log(f"proxy: receiver fetched /live.mpd [{len(text)}B manifest] (client {self.client_address[0]})")
                    text = _absolutize_mpd(text, source_url)
                    _qm = re.match(r"(\d+)", quality or "")
                    if _qm:
                        text = _mpd_filter_height(text, int(_qm.group(1)))
                    body = text.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/dash+xml")
                    self._cors([("Content-Length", str(len(body))), ("Connection", "close")])
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if p == "/window.m3u8" and _REPLAY["rec"]:
                    # The window's master: one variant, the listing below, with its codecs named.
                    _body = _window_master(_REPLAY["rec"]).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self._cors([("Content-Length", str(len(_body))), ("Connection", "close")])
                    self.end_headers()
                    self.wfile.write(_body)
                    return
                if p == "/win.m3u8" and _REPLAY["rec"] and _REPLAY["stitch"]:
                    # The window stitched to the live edge: the recording as it stood when the cast
                    # started, then every live segment since, kept up by _tail_keeper. The listing
                    # only ever grows at its end: a segment once listed keeps its place, its duration
                    # and its content, which is what lets the player carry on across each refresh.
                    if not dbg.get("win"):
                        dbg["win"] = True
                        log(f"proxy: receiver fetched /win.m3u8 (client {self.client_address[0]})")
                    with _WIN["cv"]:
                        _until = time.monotonic() + 4.0
                        while not _REPLAY["rec_text"] and time.monotonic() < _until:
                            _WIN["cv"].wait(0.25)
                        _body = (_REPLAY["rec_text"] or "").encode("utf-8")
                    if not _body:
                        self.send_error(503); return
                    _hd = [("Connection", "close")]
                    if "gzip" in (self.headers.get("Accept-Encoding") or ""):
                        # Hours of two-second segments make a long listing, read every couple of
                        # seconds; compressed it is a few percent of that.
                        _body = gzip.compress(_body, 6)
                        _hd.append(("Content-Encoding", "gzip"))
                    _hd.append(("Content-Length", str(len(_body))))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self._cors(_hd)
                    self.end_headers()
                    self.wfile.write(_body)
                    return
                if p == "/win.m3u8" and _REPLAY["rec"]:
                    # A growing recording served as one open window. The source regenerates it
                    # every half minute or so; it is read again at most every 5s and served open.
                    if not dbg.get("win"):
                        dbg["win"] = True
                        log(f"proxy: receiver fetched /win.m3u8 (client {self.client_address[0]})")
                    if time.monotonic() - _REPLAY["rec_at"] > 5.0 or not _REPLAY["rec_text"]:
                        try:
                            _rt = _fetch(_REPLAY["rec"]).read().decode("utf-8", "replace")
                        except Exception:
                            _rt = ""
                        if _rt.lstrip().startswith("#EXTM3U"):
                            _REPLAY["rec_text"], _REPLAY["rec_dur"] = _window_playlist(_rt, _REPLAY["rec"])
                            _REPLAY["rec_at"] = time.monotonic()
                            if not dbg.get("winspan") or time.monotonic() - dbg["winspan"] > 600:
                                dbg["winspan"] = time.monotonic()
                                log(f"proxy: window spans {_REPLAY['rec_dur'] / 3600:.2f}h of the recording")
                    if not _REPLAY["rec_text"]:
                        self.send_error(503); return
                    _body = _REPLAY["rec_text"].encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self._cors([("Content-Length", str(len(_body))), ("Connection", "close")])
                    self.end_headers()
                    self.wfile.write(_body)
                    return
                if p == "/live.m3u8" and _REPLAY["anchor"]:
                    if not dbg["m3u8"]:
                        dbg["m3u8"] = True
                        log(f"proxy: receiver fetched /live.m3u8 [replay from {_REPLAY['anchor']['seq']}] "
                            f"(client {self.client_address[0]})")
                    # The edge moves while the cast runs, so it is read again, briefly cached: the
                    # player refetches this every few seconds and the source's own window is 30s.
                    if time.monotonic() - _REPLAY["at"] > 2.0 or not _REPLAY["text"]:
                        _up = None
                        try:
                            _up = _fetch(cur["src"]).read().decode("utf-8", "replace")
                        except Exception:
                            _up = None
                        if _up:
                            _tail = [l.strip() for l in _up.splitlines()
                                     if l.strip() and not l.startswith("#")]
                            _n = _seq_in(_tail[-1]) if _tail else 0
                            if _n:
                                _REPLAY["live"] = _n
                        if _REPLAY["live"]:
                            _REPLAY["text"] = _dvr_playlist(_REPLAY["anchor"], _REPLAY["live"],
                                                            _REPLAY["window"])
                            _REPLAY["at"] = time.monotonic()
                    _body = (_REPLAY["text"] or "").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self._cors([("Content-Length", str(len(_body))), ("Connection", "close")])
                    self.end_headers()
                    self.wfile.write(_body)
                    return
                if p == "/live.m3u8":
                    # Forward only the receiver's blocking-reload params, dropping the source's stale ones
                    # (see _ll_fetch_url). The rewrite base stays the playlist being served.
                    _src = cur["src"]
                    try:
                        r = _fetch(_ll_fetch_url(_src, self.path))
                    except _UpstreamError as e:
                        # A host that mints per-request signatures can kill the chosen url between the
                        # classify fetch and this one. Name the timing (it separates a spent/expired
                        # signature from a dead source). A source resolved from its page gets a newly
                        # signed url from the page right away. Otherwise, or when that yields none, give
                        # the same url one more chance for a flaky edge, then move to a sniffed sibling:
                        # the stream the page itself is playing provably serves.
                        log(f"proxy: source playlist {e.code} {time.monotonic() - _spawned:.0f}s after "
                            f"spawn; " + ("resolving the page again" if relink else "retrying once"))
                        r = None
                        _fresh = _relink_src(_src) if relink else ""
                        if _fresh:
                            try:
                                r = _fetch(_ll_fetch_url(_fresh, self.path))
                            except _UpstreamError as e4:
                                log(f"proxy: re-resolved url -> {e4.code}")
                        if r is None:
                            time.sleep(1.0)
                            try:
                                r = _fetch(_ll_fetch_url(cur["src"], self.path))
                            except _UpstreamError as e2:
                                log(f"proxy: retry -> {e2.code}")
                                for fb in _fallbacks:
                                    if fb == cur["src"]:
                                        continue
                                    try:
                                        r = _fetch(fb)
                                    except _UpstreamError as e3:
                                        log(f"proxy: fallback {_redact_url(fb).rsplit('/', 1)[-1][:40]} -> {e3.code}")
                                        continue
                                    cur["src"] = fb
                                    log("proxy: source url stayed dead; casting the stream the page is playing instead")
                                    break
                        if r is None:
                            raise e
                    text = r.read().decode("utf-8", "replace")
                    if not dbg["m3u8"]:
                        dbg["m3u8"] = True
                        log(f"proxy: receiver fetched /live.m3u8 [{_proxy_playlist_note(text)}] (client {self.client_address[0]})")
                    self._serve_m3u8(text, cur["src"])
                    return
                if p.startswith("/t/"):
                    # A segment of the window's live tail, by its sequence in the listing. Served
                    # from the cache once fetched; followed as it lands while the keeper is fetching
                    # it; fetched here, and kept, when nothing has reached for it yet.
                    try:
                        _seq = int(p[3:])
                    except ValueError:
                        self.send_error(400); return
                    if not (_REPLAY["tail"] or {}).get(_seq):
                        self.send_error(404); return
                    _SEG_SERVED["at"] = time.monotonic()
                    if not dbg["seg"]:
                        dbg["seg"] = True
                        log("proxy: receiver fetched first segment/sub-playlist")
                    _tail_serve(_seq, self)
                    return
                if p == "/p" or p.startswith("/s/") or p.startswith("/r/"):
                    _seg_t0 = time.monotonic()
                    _SEG_SERVED["at"] = _seg_t0    # a segment in flight is progress too, not only a finished one
                    if not dbg["seg"]:
                        dbg["seg"] = True
                        log("proxy: receiver fetched first segment/sub-playlist")
                    if p.startswith("/s/"):
                        # A replay's playlist names its segments by number alone, so the url is built
                        # back here from the one the anchor was taken from, under whichever of the
                        # source's generations last answered: a listing spanning a day crosses several,
                        # in both directions from where it was anchored.
                        if not _REPLAY["anchor"]:
                            self.send_error(404); return
                        try:
                            u = _seq_url(_REPLAY["anchor"]["tpl"], int(p[3:]))
                        except ValueError:
                            self.send_error(400); return
                        if _REPLAY["gd"]:
                            u = _lmt_url(u, _lmt_in(u) + _REPLAY["gd"])
                    elif p.startswith("/r/"):
                        # A segment of the window, named by its file under the recording's playlist.
                        if not _REPLAY["rec"] or "/" in p[3:] or ".." in p:
                            self.send_error(404); return
                        u = urllib.parse.urljoin(_REPLAY["rec"], p[3:])
                    else:
                        u = (_qparam(self.path, "u") or [""])[0]
                    if not u:
                        self.send_error(400); return
                    res_tail = _redact_url(u).rsplit("/", 1)[-1] or p
                    is_pl = u.split("?")[0].endswith(".m3u8")
                    try:
                        r = _fetch(_ll_fetch_url(u, self.path) if is_pl else u)   # forward blocking-reload for a nested LL chunklist
                    except _UpstreamError as e:
                        # A replay playing forward crosses out of the generation it was anchored in,
                        # and the next one refuses the numbers that are not its own. Refusal is the
                        # only thing a wrong generation returns, so the next one up is safe to ask.
                        r = None
                        if e.code == 404 and _REPLAY["anchor"] and _lmt_in(u):
                            # A day of broadcast spans several of the source's generations, and each
                            # refuses the numbers that are not its own. Refusal is all a wrong one
                            # returns, so its neighbours can be asked in turn: earlier for the stretch
                            # before the anchor, later for the stretch after it. The one that answers
                            # is remembered, since the next segment asked for is usually beside it.
                            _base = _lmt_in(u) - _REPLAY["gd"]
                            for _d in (d for i in range(1, 7) for d in (-i, i)):
                                _try = _REPLAY["gd"] + _d
                                try:
                                    r = _fetch(_lmt_url(u, _base + _try))
                                    _REPLAY["gd"] = _try
                                    break
                                except _UpstreamError:
                                    continue
                        if r is None:
                            raise
                        if not dbg.get("gen"):
                            dbg["gen"] = True
                            log("proxy: the replay crossed into a later media generation")
                    ctype = r.headers.get("Content-Type", "")
                    if is_pl or "mpegurl" in ctype:
                        self._serve_m3u8(r.read().decode("utf-8", "replace"), u)
                        return
                    first = r.read(65536)
                    ct = ctype
                    # A segment can carry a header ahead of the real media: some hosts prepend a tiny
                    # valid image (e.g. a 1x1 PNG, then MPEG-TS) so an image-only CDN accepts the upload.
                    # Strip to where the media starts so the decoder gets a clean stream.
                    if first[:1] == b"\x89" or first[:3] == b"\xff\xd8\xff" or first[:3] == b"GIF" or ct.startswith("image/"):
                        _k, _at = _media_signature(first)
                        if _at > 0:
                            first = first[_at:]
                            ct = "video/mp2t" if _k == "ts" else "video/mp4"
                            if not dbg["dewrap"]:
                                dbg["dewrap"] = True
                                log(f"proxy: stripped a {_at}-byte image header off segments ({_k})")
                    # A segment served under a non-media Content-Type (some sites label fMP4/TS as
                    # text/html or an image type): label it from its own bytes so the receiver's player
                    # accepts it (fMP4 starts with an MP4 box; TS with a 0x47 sync byte).
                    if (not ct) or "text/html" in ct or "octet-stream" in ct or ct.startswith("image/"):
                        if first[4:8] in (b"ftyp", b"styp", b"moof", b"moov", b"sidx", b"mdat"):
                            ct = "video/mp4"
                        elif first[:1] == b"\x47":
                            ct = "video/mp2t"
                        else:
                            ct = ct or "video/mp2t"
                    _rng = re.match(r"bytes=(\d*)-(\d*)$", (self.headers.get("Range") or "").strip())
                    if _rng and (_rng.group(1) or _rng.group(2)):
                        # A renderer's player that reads a segment in byte ranges (4XVR on the Quest asks
                        # for it 1 MiB at a time) must get just that slice, or it plays the segment's
                        # start over and over. A segment is small, so it is read whole and sliced here.
                        body = first + r.read()
                        n = len(body)
                        a, b = _rng.group(1), _rng.group(2)
                        start, end = (int(a), min(int(b) if b else n - 1, n - 1)) if a else (max(0, n - int(b)), n - 1)
                        if start >= n or start > end:
                            self.send_response(416)
                            self._cors([("Content-Range", f"bytes */{n}"), ("Content-Length", "0"),
                                        ("Connection", "close")]); self.end_headers()
                            return
                        self.send_response(206)
                        self.send_header("Content-Type", ct)
                        self._cors([("Content-Range", f"bytes {start}-{end}/{n}"),
                                    ("Content-Length", str(end - start + 1)), ("Accept-Ranges", "bytes"),
                                    ("Connection", "close")]); self.end_headers()
                        self.wfile.write(body[start:end + 1])
                        _SEG_SERVED["at"] = time.monotonic()
                        return
                    _clen = r.headers.get("Content-Length")
                    # Not when a header was stripped, nor over a compressed body (the length is the wire's).
                    _whole = [("Content-Length", _clen)] if (_clen and ct == ctype
                                                             and not r.headers.get("Content-Encoding")) else []
                    self.send_response(200)
                    self.send_header("Content-Type", ct)
                    self._cors(_whole + [("Accept-Ranges", "bytes"), ("Connection", "close")]); self.end_headers()
                    _sent = 0
                    if first:
                        self.wfile.write(first)
                        _sent = len(first)
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        _sent += len(chunk)
                        if time.monotonic() - _SEG_SERVED["at"] > 0.5:
                            _SEG_SERVED["at"] = time.monotonic()   # bytes still moving = still progressing
                    # What one segment costs, for the first few of a cast. Playback cannot begin until
                    # the receiver has identified the media, and it identifies it by reading a whole
                    # segment, so this is the size and the wait the first frame is behind.
                    _SEG_SERVED["at"] = time.monotonic()
                    if dbg["segn"] < 3:
                        dbg["segn"] += 1
                        log(f"proxy: segment {dbg['segn']} served {_sent / 1048576:.1f}MB in "
                            f"{time.monotonic() - _seg_t0:.1f}s")
                    return
                self.send_error(404)
            except _UpstreamError as e:
                if dbg["err"] < 4:               # the CDN rejected a segment/playlist -> the receiver can't play it
                    dbg["err"] += 1
                    log(f"proxy: upstream {e.code} for {res_tail}")
                if p in ("/live.m3u8", "/live.mpd") and e.code in (403, 404, 410):
                    # the MAIN source is gone (a signed url that expired) - flag it so the control server's
                    # /status can tell the popup the stream expired and to reload the page. A per-segment
                    # error (the /p path) isn't fatal, so only flag the manifest paths.
                    try:
                        with open(PROXY_ERR_FILE, "w", encoding="utf-8") as _ef:
                            json.dump({"code": e.code, "ts": time.time()}, _ef)
                    except Exception:
                        pass
                try: self.send_error(e.code)     # propagate the CDN's 404/etc so the player retries correctly
                except Exception: pass
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            except Exception as e:
                try:
                    log(f"proxy: HLS fetch failed ({p}): {type(e).__name__}: {str(e)[:80]}")
                    self.send_error(502)
                except Exception:
                    pass
    return HlsProxy



