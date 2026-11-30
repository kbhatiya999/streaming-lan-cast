"""HLS reverse-proxy, DVR windowing, stream classification, and variant resolution."""

import atexit
import collections
from collections import OrderedDict
import datetime
import gzip
import http.server
import json
import logging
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

from ..config import PLAYLIST_FILE, PROXY_ERR_FILE, _PROXY_STATS, _REPLAY, _SEG_SERVED
from ..utils import _pid_is_proxy, _redact_url, _safe_unlink, log
from ..utils.network import _await_drain, _link_sample
from .segment_cache import SegmentCache
from .manifest import (
    ManifestAST,
    HlsTag,
    HlsSegment,
    HlsVariant,
    rewrite_manifest,
    extract_query_param,
    absolutize_mpd as _absolutize_mpd,
    mpd_video_heights as _mpd_video_heights,
    mpd_filter_height as _mpd_filter_height,
    parse_master_variants as _parse_master_variants,
    master_url_candidates as _master_url_candidates,
    prefer_h264_codec as _prefer_h264_codec,
)

def _proxy_playlist_note(text):
    """Secret-free one-line description of a playlist the proxy served, to diagnose why a receiver
    rejects a load (media vs master, low-latency parts, fragmented-MP4, codecs, encryption). No URIs are
    included, so no signed query strings reach the log."""
    bits = ["master" if "#EXT-X-STREAM-INF" in text else "media"]
    if bits[0] == "master":
        heights = sorted({int(h) for h in re.findall(r"RESOLUTION=\d+x(\d+)", text)}, reverse=True)
        bits.append(f"variants={text.count('#EXT-X-STREAM-INF')}")
        if heights:
            bits.append("heights=" + "/".join(map(str, heights)))
        audio = sum(1 for ln in text.splitlines()
                    if ln.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in ln and "URI=" in ln)
        if audio:
            bits.append(f"separate-audio={audio}")   # demuxed: video and audio are separate playlists
        codecs = re.findall(r'CODECS="([^"]+)"', text)
        if codecs:
            bits.append("codecs=" + ",".join(sorted({c.strip() for cs in codecs for c in cs.split(",")}))[:200])
    else:
        bits.append(f"segs={text.count('#EXTINF')}")
        td = re.search(r"#EXT-X-TARGETDURATION:(\d+)", text)
        if td:
            bits.append(f"target={td.group(1)}s")
        pt = re.search(r"#EXT-X-PLAYLIST-TYPE:(\w+)", text)
        if pt:
            bits.append(f"type={pt.group(1)}")
        seg = next((ln for ln in text.splitlines() if ln and not ln.startswith("#")), "")
        ext = re.search(r"\.(ts|m4s|mp4|aac|m4a|vtt|webm)(?:[?/]|$)", seg)
        if ext:
            bits.append(f"seg=.{ext.group(1)}")
        elif "googlevideo.com" in seg:
            bits.append("seg=googlevideo")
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


def _res_label(u):
    """Short secret-free name for an upstream resource: YouTube itag, else the file name."""
    m = re.search(r"[/&?]itag[/=](\d+)", u or "")
    if m:
        return f"itag {m.group(1)}"
    name = (u or "").split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    return name[:40] or "?"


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
    from ..core.pacer import NullPacer
    from .fetch import FetchClient, FetchError
    client = FetchClient(pacer=NullPacer(), default_headers=dict(hdr_map or {}))
    try:
        # the first bytes are enough to know it answers; a whole segment would pass the null pacer's cap
        resp = client.fetch(url, timeout=10, range_header="bytes=0-1023")
        try:
            resp.read(1)
            return resp.status_code < 400
        finally:
            resp.close()
    except FetchError as e:
        if e.code == 413:             # the host ignored the Range and sent the whole segment: it answers
            return True
        return False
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
    """GET url and return (status, text). Uses FetchClient with NullPacer and browser headers."""
    from ..core.pacer import NullPacer
    from .fetch import FetchClient
    h = {"User-Agent": "Mozilla/5.0", "Accept": "application/json, text/plain, */*"}
    h.update(headers or {})
    client = FetchClient(pacer=NullPacer(), default_headers=h)
    try:
        resp = client.fetch(url, timeout=timeout)
        try:
            return resp.status_code, resp.read().decode("utf-8", "replace")
        finally:
            resp.close()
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


def align_to_request(req_range, status, uh):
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


# Second-level labels under which a country code registers names (example.co.uk), so the registrable
# domain takes three labels there. A heuristic in place of the public suffix list, which the helper
# doesn't ship; a miss only makes two such sites read as one.
_CC_SLDS = {"ac", "co", "com", "edu", "gov", "ltd", "me", "net", "or", "org", "ne", "gob"}


def _site_of(host):
    """The registrable domain of a host ('cdn.example.co.uk' -> 'example.co.uk'); an IP stays whole."""
    host = (host or "").lower().rstrip(".")
    labels = host.split(".")
    if len(labels) <= 2 or host.replace(".", "").isdigit() or ":" in host:
        return host
    n = 3 if len(labels[-1]) == 2 and labels[-2] in _CC_SLDS else 2
    return ".".join(labels[-n:])


def _fetch_site(referer, url):
    """The Sec-Fetch-Site a browser sends for a fetch of `url` by a page at `referer`."""
    if not referer:
        return "same-origin"
    r, u = urllib.parse.urlsplit(referer), urllib.parse.urlsplit(url)
    if (r.scheme, r.netloc) == (u.scheme, u.netloc):
        return "same-origin"
    return "same-site" if _site_of(r.hostname) == _site_of(u.hostname) else "cross-site"


def make_hls_proxy(source_url, hdr_map, tv="", media_kind="hls", quality="", fallbacks=None,
                   dvr_urls=None, dvr_anchor=None, relink=None, caps=None, pacer=None):
    """Authenticating reverse-proxy for the receiver. Injects the sniffed headers/token the CDN
    requires and adds Access-Control-Allow-Origin so the https receiver can fetch this http LAN
    endpoint. media_kind 'hls' rewrites every playlist URL to route back through here (so segments and
    nested playlists inherit those headers + CORS); 'file' streams a direct media file at /live.<ext>
    and forwards byte-range requests so the receiver can seek; 'dash' serves the manifest at /live.mpd
    with its URLs resolved against the source, and the receiver fetches the media from the origin.
    relink() resolves the page again and returns the new source URL. The proxy calls it when the
    source refuses the URL being served, since a signed URL can stop being accepted mid-cast.
    caps (DeviceCaps): a master is served without the variants the device can't play, so the
    receiver's adaptive player can't switch up into them (media/renditions.filter_master)."""
    HDRS = dict(hdr_map or {})
    HDRS.setdefault("User-Agent", "Mozilla/5.0")
    # Mimic a browser's in-player fetch. Some CDNs hotlink-protect their segments by requiring the
    # Sec-Fetch-* headers a real player request carries (they 403/decoy anything that looks like a
    # non-browser fetch), even with no token or cookie. Sec-Fetch-Site must MATCH what a browser sends:
    # same-origin when the player and the media share a host, same-site when they share a registrable
    # domain (www.example.com playing from cdn.example.com), else cross-site - a mismatched value can trip
    # the check (eporner answers cross-site with a 302 to a decoy). Derive it from the sniffed Referer vs
    # the media host; default same-origin when there's no Referer (an in-player same-origin fetch, e.g.
    # the player embedded on its own CDN). setdefault -> a sniffed value still wins.
    HDRS.setdefault("Accept", "*/*")
    _ref = next((v for k, v in HDRS.items() if k.lower() == "referer"), "")
    HDRS.setdefault("Sec-Fetch-Site", _fetch_site(_ref, source_url))
    HDRS.setdefault("Sec-Fetch-Mode", "cors")
    HDRS.setdefault("Sec-Fetch-Dest", "empty")

    # Keep-alive session: reuse CDN connections so each segment doesn't pay a fresh TLS handshake
    # (per-segment handshakes add latency that can stall playback). Falls back to urllib if the
    # requests library is unavailable.
    class _UpstreamError(Exception):
        def __init__(self, code, why=""): self.code, self.why = code, why

    _upfail = {"n": 0}

    def _why(e):
        """The innermost cause of a failed fetch ('ConnectionResetError: [Errno 54] ...'), since
        requests wraps a TLS reset three exceptions deep and its outer message names only the pool."""
        seen = e
        while (getattr(seen, "__context__", None) is not None and seen.__context__ is not seen
               and not isinstance(seen.__context__, _UpstreamError)):   # an earlier, handled failure
            seen = seen.__context__
        inner = f"{type(seen).__name__}: {str(seen)[:90]}" if seen is not e else ""
        return f"{type(e).__name__}" + (f" <- {inner}" if inner else f": {str(e)[:120]}")

    def _upstream_failed(url, t0, why):
        """Name every failed CDN fetch (host, file, time to fail, cause) - a reset during the TLS
        handshake fails in ~0.3s, a timeout at the limit, a refusal with an HTTP status. Throttled
        after the first 30 so a source failing every segment doesn't drown the log."""
        _upfail["n"] += 1
        n = _upfail["n"]
        if n <= 30 or n % 25 == 0:
            sp = urllib.parse.urlsplit(url)
            log(f"proxy: upstream fetch failed #{n} {sp.netloc} .../{sp.path.rsplit('/', 1)[-1][:40]} "
                f"after {time.monotonic() - t0:.2f}s: {why}", logging.WARNING)

    def _http_why(r):
        """Who refused, for an HTTP error: the CDN's own server header and the start of its body."""
        try:
            body = r.raw.read(160, decode_content=True) if hasattr(r, "raw") else r.read(160)
        except Exception:
            body = b""
        hdrs = getattr(r, "headers", {}) or {}
        m = re.search(rb"<title>([^<]{0,80})", body, re.I)    # an HTML page instead of media: name it
        what = f"html page {m.group(1).decode('utf-8', 'replace').strip()!r}" if m else repr(body[:60])
        return (f"HTTP {getattr(r, 'status_code', None) or getattr(r, 'code', '?')} "
                f"server={hdrs.get('Server', '?')} type={hdrs.get('Content-Type', '?')} body={what}")
    from ..core.pacer import NullPacer
    from ..core.playlist import AppendedPlaylist, PlaylistItem, PlaylistSegment, parse_hls_manifest_segments
    from .fetch import FetchClient, FetchError

    _pacer = pacer or NullPacer()
    client = FetchClient(pacer=_pacer, default_headers=HDRS)

    _playlist = AppendedPlaylist()
    _loaded_from_queue = False
    _playlist_mode = "playlist"
    _preload_status = {"finished": True}

    def _process_queue_item(idx, it, client_obj):
        it_url = it.get("media") or it.get("url") or ""
        it_hdrs = dict(it.get("headers") or {})
        it_dur = float(it.get("duration", 0.0) or 0.0)
        it_title = it.get("title", f"Video {idx+1}")
        it_init, it_segs = "", []
        remux_proc, remux_tmpdir, remux_m3u8 = None, None, None

        if it.get("segments"):
            for s in it["segments"]:
                it_segs.append(PlaylistSegment(
                    url=s["url"],
                    duration=float(s.get("duration", 0.0) or 0.0),
                    method=s.get("method", "NONE"),
                    key_url=s.get("key_url", ""),
                ))
            it_init = it.get("init_url", "")
        elif it_url:
            if "astalavr" in it_url:
                try:
                    from ..media.deobfuscate import deobfuscate_astala_url
                    it_url = deobfuscate_astala_url(it_url)
                except Exception:
                    pass
                if not any(k.lower() == "referer" for k in it_hdrs):
                    it_hdrs["Referer"] = "https://astalavr.com/"
                if not any(k.lower() == "origin" for k in it_hdrs):
                    it_hdrs["Origin"] = "https://astalavr.com"

            # If it_url is a page URL (e.g. YouTube, Twitch, etc.), resolve it via site resolvers or yt-dlp
            is_direct = any(ext in it_url.split("?")[0].lower() for ext in (".m3u8", ".mpd", ".mp4", ".webm", ".ts", ".m4s"))
            if not is_direct:
                try:
                    from ..resolvers import ResolverRegistry
                    resolved_srcs = ResolverRegistry.resolve(it_url, hmap=it_hdrs)
                    if resolved_srcs and resolved_srcs[0].castable:
                        src0 = resolved_srcs[0]
                        if src0.renditions:
                            it_url = src0.renditions[0].url or src0.url
                        else:
                            it_url = src0.url
                        if src0.auth and src0.auth.headers:
                            it_hdrs.update(src0.auth.headers)
                except Exception as e:
                    log(f"proxy: queue resolve failed for {it_url[:60]}: {e}", logging.DEBUG)

            if ".m3u8" in it_url or "playlist" in it_url or "manifest" in it_url:
                try:
                    m_resp = client_obj.fetch(it_url, headers=it_hdrs, timeout=12)
                    m_text = m_resp.read().decode("utf-8", "replace")
                    m_resp.close()
                    if "#EXT-X-STREAM-INF" in m_text and "#EXTINF" not in m_text:
                        from .hls_file import pick_variant
                        var_url = pick_variant(m_text, it_url)
                        if var_url:
                            m_resp = client_obj.fetch(var_url, headers=it_hdrs, timeout=12)
                            m_text = m_resp.read().decode("utf-8", "replace")
                            m_resp.close()
                            it_url = var_url
                    it_init, it_segs = parse_hls_manifest_segments(m_text, it_url)
                except Exception as e:
                    log(f"proxy: queue manifest parse failed: {e}", logging.DEBUG)
            else:
                # Direct media file (e.g. mp4): remux into fast TS HLS segments via ffmpeg
                try:
                    from ..strategies.file_remux import _start_file_remux
                    tmp_dir = tempfile.mkdtemp(prefix="slc-item-remux-")
                    proc = _start_file_remux(it_url, it_hdrs, tmp_dir)
                    if proc:
                        remux_proc = proc
                        remux_tmpdir = tmp_dir
                        m3u8_path = os.path.join(tmp_dir, "index.m3u8")
                        remux_m3u8 = m3u8_path
                        for _ in range(50):
                            if os.path.exists(m3u8_path) and os.path.getsize(m3u8_path) > 0:
                                break
                            time.sleep(0.1)
                        if os.path.exists(m3u8_path):
                            m_text = open(m3u8_path, "r", encoding="utf-8", errors="replace").read()
                            it_init, it_segs = parse_hls_manifest_segments(m_text, f"file://{tmp_dir}/")
                except Exception as e:
                    log(f"proxy: queue file remux failed: {e}", logging.DEBUG)
        if it_segs and it_dur <= 0:
            calc_dur = sum(s.duration for s in it_segs)
            if calc_dur > 0:
                it_dur = calc_dur
        pl_item = PlaylistItem(
            index=idx,
            url=it.get("url") or it_url,
            media_url=it_url,
            title=it_title,
            duration=it_dur,
            headers=it_hdrs,
            init_url=it_init,
            segments=it_segs,
        )
        if remux_proc and remux_m3u8 and remux_tmpdir:
            def _poll_remux(item_ref, p_obj, m_path, t_dir):
                last_cnt = len(item_ref.segments)
                for _ in range(600):
                    if os.path.exists(m_path):
                        try:
                            with open(m_path, "r", encoding="utf-8", errors="replace") as mf:
                                mt = mf.read()
                            _, cur_segs = parse_hls_manifest_segments(mt, f"file://{t_dir}/")
                            if len(cur_segs) > last_cnt:
                                item_ref.segments = cur_segs
                                last_cnt = len(cur_segs)
                            if "#EXT-X-ENDLIST" in mt:
                                break
                        except Exception:
                            pass
                    if p_obj.poll() is not None:
                        break
                    time.sleep(0.5)
            threading.Thread(target=_poll_remux, args=(pl_item, remux_proc, remux_m3u8, remux_tmpdir), daemon=True).start()
        return pl_item

    if os.path.exists(PLAYLIST_FILE):
        try:
            with open(PLAYLIST_FILE, "r", encoding="utf-8") as f:
                pl_data = json.load(f)
            # Retain PLAYLIST_FILE so DLNA driver and control state can also read it
            q_items = pl_data.get("items", [])
            _playlist_mode = pl_data.get("mode", "playlist")
            if isinstance(q_items, list) and len(q_items) > 1:
                # Prepare item 0 synchronously so playback starts immediately (<1s)
                it0 = dict(q_items[0])
                if not it0.get("media") and source_url:
                    it0["media"] = source_url
                item0 = _process_queue_item(0, it0, client)
                _playlist.append(item0)
                _loaded_from_queue = True
                log(f"proxy: item 0 ready immediately ({len(item0.segments)} segs, {item0.duration:.1f}s); queue has {len(q_items)} total videos")

                # Asynchronously resolve, remux, and append remaining items in background thread
                remaining_items = list(q_items[1:])
                _preload_status["finished"] = False

                def _bg_queue_loader():
                    from ..core.session_record import write_session
                    for r_idx, it in enumerate(remaining_items, start=1):
                        try:
                            bg_item = _process_queue_item(r_idx, it, client)
                            _playlist.append(bg_item)
                            write_session(playlist_count=_playlist.count)
                            log(f"proxy: [queue bg] loaded #{r_idx} '{bg_item.title}' ({bg_item.duration:.1f}s) -> total {_playlist.total_duration:.1f}s ({_playlist.count} videos)")
                        except Exception as e:
                            log(f"proxy: [queue bg] error loading item #{r_idx}: {e}", logging.WARNING)
                    _preload_status["finished"] = True
                    write_session(playlist_count=_playlist.count)
                    log(f"proxy: [queue bg] completed preloading all {_playlist.count} queue items")

                threading.Thread(target=_bg_queue_loader, name="QueuePreloader", daemon=True).start()
        except Exception as e:
            log(f"proxy: failed loading PLAYLIST_FILE: {e}", logging.WARNING)

    if not _loaded_from_queue:
        _playlist.append(PlaylistItem(
            index=0,
            url=source_url,
            media_url=source_url,
            title="",
            duration=0.0,
            headers=dict(HDRS),
        ))

    def _fetch(url, timeout=10, media_t=None):
        t0 = time.monotonic()
        try:
            resp = client.fetch(url, timeout=timeout, media_t=media_t)
            if resp.status_code >= 400:
                code = resp.status_code
                why = f"HTTP {code}"
                resp.close()
                _upstream_failed(url, t0, why)
                raise _UpstreamError(code, why)
            return resp
        except _UpstreamError:
            raise
        except FetchError as e:
            _upstream_failed(url, t0, str(e))
            raise _UpstreamError(e.code, e.reason)
        except Exception as e:
            why = _why(e)
            _upstream_failed(url, t0, why)
            raise _UpstreamError(502, why)

    def _fetch_ranged(url, range_hdr, timeout=15, media_t=None):
        resp = client.fetch(url, range_header=range_hdr, timeout=timeout, media_t=media_t)
        return resp.status_code, resp.headers, resp.iter_content(65536), resp

    def _rewrite(text, base):
        return rewrite_manifest(text, base, proxy_prefix="/p?u=")

    def _qparam(path, key):
        return extract_query_param(path, key)

    dbg = {"subpl": set(), "seglbl": set(), "m3u8": False, "seg": False, "segn": 0, "refused": False, "err": 0, "dewrap": False, "frange": 0, "paths": set()}   # log the first of each event only once
    cur = {"src": source_url}      # the playlist being served; recovery below may move it to a fallback
    _spawned = time.monotonic()
    _fallbacks = [f for f in (fallbacks or []) if isinstance(f, str) and f.startswith(("http://", "https://"))]
    _seg_cache = SegmentCache(max_segments=8)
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

        # The time the receiver's end took the bytes, kept apart from the time spent waiting on
        # the source: the link's own pace, whichever way the segment was served.
        _wr = {"t": 0.0, "n": 0}

        def _put(chunk):
            _t = time.monotonic()
            h.wfile.write(chunk)
            _wr["t"] += time.monotonic() - _t
            _wr["n"] += len(chunk)

        def _sample():
            _ent = (_REPLAY["tail"] or {}).get(seq)
            _link_sample(_wr["n"], _wr["t"], _ent[1] if _ent else 0)

        if _st == "done":
            _n = os.path.getsize(_path)
            _head(_n)
            try:
                with open(_path, "rb") as f:
                    while True:
                        chunk = f.read(262144)
                        if not chunk:
                            break
                        _put(chunk)
                _t = time.monotonic()
                _await_drain(h.connection)
                _wr["t"] += time.monotonic() - _t
            finally:
                _sample()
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
        try:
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
                        _put(chunk)
                        _sent += len(chunk)
                        _SEG_SERVED["at"] = time.monotonic()
                    elif _st == "done" and _sent >= _have:
                        _t = time.monotonic()
                        _await_drain(h.connection)
                        _wr["t"] += time.monotonic() - _t
                        return
        finally:
            _sample()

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

    _align_to_request = align_to_request
    _seg_timeline = {}

    class HlsProxy(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *a): pass
        def _foreign(self):
            srv = getattr(self, "server", None)
            bound_ip = getattr(srv, "server_address", ("", 0))[0] if srv else ""
            allowed = (tv, "127.0.0.1") if not bound_ip else (tv, "127.0.0.1", bound_ip)
            return self.client_address[0] not in allowed
        def _cors(self, extra=()):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Cache-Control", "no-store")
            for k, v in extra:
                self.send_header(k, v)
        def do_OPTIONS(self):
            self.send_response(204); self._cors(); self.send_header("Content-Length", "0"); self.end_headers()
        def _serve_m3u8(self, text, base):
            if caps is not None and "#EXT-X-STREAM-INF" in text:
                from ..media.renditions import filter_master
                text, dropped = filter_master(text, caps)
                if dropped and not dbg.get("filtered"):
                    dbg["filtered"] = True
                    log(f"proxy: master served without {', '.join(dropped)} (this device can't play them)")
            else:
                acc_t = 0.0
                cur_t = 0.0
                for line in text.splitlines():
                    line = line.strip()
                    if line.startswith("#EXTINF:"):
                        try:
                            dur = float(line.split(":")[1].split(",")[0])
                        except Exception:
                            dur = 0.0
                        cur_t = acc_t
                        acc_t += dur
                    elif line and not line.startswith("#"):
                        full_u = urllib.parse.urljoin(base, line)
                        _seg_timeline[full_u] = cur_t
            if len(_playlist.items) >= 1 and not _playlist.items[0].segments and "#EXTINF" in text:
                init_u, segs = parse_hls_manifest_segments(text, base)
                _playlist.items[0].segments = segs
                _playlist.items[0].init_url = init_u
                if segs:
                    calc_dur = sum(s.duration for s in segs)
                    if calc_dur > 0:
                        _playlist.items[0].duration = calc_dur
                        _playlist.items[0].end_time = calc_dur
            if _loaded_from_queue or _playlist.count > 1:
                cur_path = getattr(self, "path", "")
                # If explicit append/concat mode requested, serve stitched manifest
                if _playlist_mode == "append" or "mode=append" in cur_path or "concat=1" in cur_path:
                    is_finished = _preload_status.get("finished", True) if _loaded_from_queue else True
                    manifest_text = _playlist.generate_hls_manifest("", finished=is_finished)
                else:
                    # Discrete Playlist Mode: serve Track 0 manifest with its own native duration
                    manifest_text = _playlist.generate_track_manifest(0)
                body = manifest_text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self._cors([("Content-Length", str(len(body))), ("Connection", "close")])
                self.end_headers()
                self.wfile.write(body)
                return
            body = _rewrite(text, base).encode()
            self.send_response(200); self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self._cors([("Content-Length", str(len(body))), ("Connection", "close")]); self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self._foreign():
                self.send_error(403)
                return
            p = self.path.split("?", 1)[0]
            if p in ("/append", "/append_item"):
                try:
                    length = int(self.headers.get("Content-Length", 0) or 0)
                    body = self.rfile.read(length).decode("utf-8", "replace") if length > 0 else "{}"
                    data = json.loads(body)
                    new_item = _process_queue_item(_playlist.count, data, client)
                    _playlist.append(new_item)
                    from ..core.session_record import write_session
                    write_session(playlist_count=_playlist.count)
                    log(f"proxy: appended video #{new_item.index} '{new_item.title}' ({new_item.duration:.1f}s) -> "
                        f"total duration {_playlist.total_duration:.1f}s ({_playlist.count} videos)")

                    resp = json.dumps({
                        "ok": True,
                        "index": new_item.index,
                        "duration": new_item.duration,
                        "total_duration": _playlist.total_duration,
                        "count": _playlist.count,
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                except Exception as e:
                    log(f"proxy: append error: {e}", logging.WARNING)
                    err = json.dumps({"ok": False, "error": str(e)}).encode("utf-8")
                    self.send_response(500)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
            else:
                self.send_error(404)
        def do_GET(self):
            if self._foreign():
                if not dbg["refused"]:
                    dbg["refused"] = True
                    log(f"proxy: REFUSED {self.client_address[0]} (cast target is {tv}): client can't reach the stream")
                self.send_error(403); return
            p = self.path.split("?", 1)[0]
            m_id = re.match(r"^/[0-9a-f]{8}(/.*)$", p)
            if m_id:
                p = m_id.group(1)
            res_tail = p                      # what we're serving, for an upstream-error log
            log(f"proxy: GET {p[:60]} range={self.headers.get('Range')} from {self.client_address[0]} "
                f"ua={(self.headers.get('User-Agent') or '')[:50]}", logging.DEBUG)
            if _dvrs and len(dbg["paths"]) < 6 and p not in dbg["paths"]:
                dbg["paths"].add(p)
                log(f"proxy: target requested {p}")

            m_track = re.match(r"^/track/(\d+)(?:/.*)?(?:\.m3u8)?$", p)
            if m_track:
                track_idx = int(m_track.group(1))
                for _ in range(50):
                    if track_idx < len(_playlist.items) and _playlist.items[track_idx].segments:
                        break
                    time.sleep(0.1)
                if track_idx < len(_playlist.items) and _playlist.items[track_idx].segments:
                    body = _playlist.generate_track_manifest(track_idx).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self._cors([("Content-Length", str(len(body))), ("Connection", "close")])
                    self.end_headers()
                    self.wfile.write(body)
                    target_title = _playlist.items[track_idx].title
                    log(f"proxy: served discrete manifest for Track #{track_idx + 1} '{target_title}' ({_playlist.items[track_idx].duration:.1f}s)")
                    try:
                        from ..core.session_record import write_session
                        track_dur = _playlist.items[track_idx].duration
                        write_session(current_track=track_idx, current_title=target_title, duration=track_dur)
                    except Exception:
                        pass
                    return
                self.send_error(404)
                return

            m_item_seg = re.match(r"^(?:/track/\d+)?/item/(\d+)/seg/(\d+)$", p)
            if m_item_seg:
                item_idx = int(m_item_seg.group(1))
                seg_idx = int(m_item_seg.group(2))
                for _ in range(50):
                    if item_idx < len(_playlist.items) and seg_idx < len(_playlist.items[item_idx].segments):
                        break
                    time.sleep(0.1)
                if item_idx < len(_playlist.items) and seg_idx < len(_playlist.items[item_idx].segments):
                    target_item = _playlist.items[item_idx]
                    target_seg = target_item.segments[seg_idx]
                    _seg_t0 = time.monotonic()
                    _SEG_SERVED["at"] = _seg_t0
                    if target_seg.url.startswith("file://"):
                        local_fp = target_seg.url[7:]
                        for _ in range(50):
                            if os.path.exists(local_fp) and os.path.getsize(local_fp) > 0:
                                break
                            time.sleep(0.1)
                        if os.path.exists(local_fp):
                            try:
                                with open(local_fp, "rb") as f:
                                    data = f.read()
                                self.send_response(200)
                                self._cors([
                                    ("Content-Type", "video/mp2t"),
                                    ("Content-Length", str(len(data))),
                                    ("Connection", "close"),
                                ])
                                self.end_headers()
                                self.wfile.write(data)
                                return
                            except Exception as e:
                                log(f"proxy: error serving local seg {local_fp}: {e}", logging.WARNING)
                                self.send_error(500)
                                return
                        self.send_error(404)
                        return

                    req_range = self.headers.get("Range")
                    try:
                        resp = client.fetch(target_seg.url, headers=target_item.headers, range_header=req_range, timeout=15)
                        st = resp.status_code
                        ct = resp.headers.get("Content-Type", "video/mp2t")
                        hdrs = [
                            ("Content-Type", ct),
                            ("Connection", "close"),
                        ]
                        if "Content-Range" in resp.headers:
                            hdrs.append(("Content-Range", resp.headers["Content-Range"]))
                        if "Content-Length" in resp.headers:
                            hdrs.append(("Content-Length", resp.headers["Content-Length"]))
                        self.send_response(st)
                        self._cors(hdrs)
                        self.end_headers()
                        for chunk in resp.iter_content(65536):
                            self.wfile.write(chunk)
                        resp.close()
                        return
                    except Exception as e:
                        log(f"proxy: error serving appended seg {item_idx}/{seg_idx}: {e}", logging.WARNING)
                        self.send_error(502)
                        return
                self.send_error(404)
                return

            m_item_init = re.match(r"^(?:/track/\d+)?/item/(\d+)/init(?:\.mp4)?$", p)
            if m_item_init:
                item_idx = int(m_item_init.group(1))
                if item_idx < len(_playlist.items):
                    target_item = _playlist.items[item_idx]
                    if target_item.init_url:
                        try:
                            resp = client.fetch(target_item.init_url, headers=target_item.headers, timeout=15)
                            self.send_response(resp.status_code)
                            hdrs = [
                                ("Content-Type", resp.headers.get("Content-Type", "video/mp4")),
                                ("Connection", "close"),
                            ]
                            if "Content-Length" in resp.headers:
                                hdrs.append(("Content-Length", resp.headers["Content-Length"]))
                            self._cors(hdrs)
                            self.end_headers()
                            for chunk in resp.iter_content(65536):
                                self.wfile.write(chunk)
                            resp.close()
                            return
                        except Exception as e:
                            log(f"proxy: error serving init {item_idx}: {e}", logging.WARNING)
                            self.send_error(502)
                            return
                self.send_error(404)
                return

            m_item_key = re.match(r"^(?:/track/\d+)?/item/(\d+)/key$", p)
            if m_item_key:
                item_idx = int(m_item_key.group(1))
                if item_idx < len(_playlist.items):
                    target_item = _playlist.items[item_idx]
                    enc_seg = next((s for s in target_item.segments if s.key_url), None)
                    if enc_seg and enc_seg.key_url:
                        try:
                            resp = client.fetch(enc_seg.key_url, headers=target_item.headers, timeout=10)
                            body = resp.read()
                            resp.close()
                            self.send_response(200)
                            self._cors([
                                ("Content-Type", "application/octet-stream"),
                                ("Content-Length", str(len(body))),
                                ("Connection", "close"),
                            ])
                            self.end_headers()
                            self.wfile.write(body)
                            return
                        except Exception as e:
                            log(f"proxy: error serving key {item_idx}: {e}", logging.WARNING)
                            self.send_error(502)
                            return
                self.send_error(404)
                return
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
                if media_kind == "dash" and (p == "/live.mpd" or p.endswith(".mpd")):
                    from ..utils.vpn import vpn_only
                    if vpn_only():
                        # the absolutized MPD sends the receiver to the origin, outside the VPN
                        log("proxy: refused to serve an origin-URL MPD (vpn_only)", logging.WARNING)
                        self.send_error(403)
                        return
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
                if (p == "/live.m3u8" or (p.endswith(".m3u8") and p not in ("/dvr.m3u8", "/window.m3u8", "/win.m3u8"))) and _REPLAY["anchor"]:
                    if not dbg["m3u8"]:
                        dbg["m3u8"] = True
                        log(f"proxy: receiver fetched {p} [replay from {_REPLAY['anchor']['seq']}] "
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
                if p == "/live.m3u8" or (p.endswith(".m3u8") and p not in ("/dvr.m3u8", "/window.m3u8", "/win.m3u8")):
                    if _loaded_from_queue or _playlist.count > 1:
                        self._serve_m3u8("", cur["src"])
                        return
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
                            f"spawn ({e.why or 'no detail'}); "
                            + ("resolving the page again" if relink else "retrying once"), logging.WARNING)
                        r = None
                        _fresh = _relink_src(_src) if relink else ""
                        if _fresh:
                            try:
                                r = _fetch(_ll_fetch_url(_fresh, self.path))
                            except _UpstreamError as e4:
                                log(f"proxy: re-resolved url -> {e4.code} ({e4.why})", logging.WARNING)
                        if r is None:
                            time.sleep(1.0)
                            try:
                                r = _fetch(_ll_fetch_url(cur["src"], self.path))
                            except _UpstreamError as e2:
                                log(f"proxy: retry -> {e2.code} ({e2.why})", logging.WARNING)
                                for fb in _fallbacks:
                                    if fb == cur["src"]:
                                        continue
                                    try:
                                        r = _fetch(fb)
                                    except _UpstreamError as e3:
                                        log(f"proxy: fallback {_redact_url(fb).rsplit('/', 1)[-1][:40]} -> {e3.code} ({e3.why})",
                                            logging.WARNING)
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

                    if not is_pl:
                        cached_data = _seg_cache.get(u)
                        if cached_data is not None:
                            _rng = re.match(r"bytes=(\d*)-(\d*)$", (self.headers.get("Range") or "").strip())
                            ct = "video/mp4" if cached_data[4:8] in (b"ftyp", b"styp", b"moof", b"moov", b"sidx", b"mdat") else "video/mp2t"
                            n = len(cached_data)
                            if _rng and (_rng.group(1) or _rng.group(2)):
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
                                self.wfile.write(cached_data[start:end + 1])
                                _PROXY_STATS["bytes_served"] += (end - start + 1)
                                _SEG_SERVED["at"] = time.monotonic()
                                return
                            else:
                                self.send_response(200)
                                self.send_header("Content-Type", ct)
                                self._cors([("Content-Length", str(n)), ("Accept-Ranges", "bytes"), ("Connection", "close")])
                                self.end_headers()
                                self.wfile.write(cached_data)
                                _PROXY_STATS["bytes_served"] += len(cached_data)
                                _SEG_SERVED["at"] = time.monotonic()
                                return

                    try:
                        seg_t = None if is_pl else _seg_timeline.get(u)
                        r = _fetch(_ll_fetch_url(u, self.path) if is_pl else u, media_t=seg_t)   # forward blocking-reload for a nested LL chunklist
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
                        _pl = r.read().decode("utf-8", "replace")
                        _lbl = _res_label(u)
                        if _lbl not in dbg["subpl"] and len(dbg["subpl"]) < 8:
                            dbg["subpl"].add(_lbl)
                            log(f"proxy: receiver fetched sub-playlist {_lbl} [{_proxy_playlist_note(_pl)}]")
                        self._serve_m3u8(_pl, u)
                        return
                    first = r.read(65536)
                    ct = ctype
                    # A segment can carry a header ahead of the real media: some hosts prepend a tiny
                    # valid image (e.g. a 1x1 PNG, then MPEG-TS) so an image-only CDN accepts the upload.
                    # Strip to where the media starts so the decoder gets a clean stream.
                    if first[:1] == b"\x89" or first[:3] == b"\xff\xd8\xff" or first[:3] == b"GIF" or ct.startswith("image/"):
                        from ..media.probe import media_signature as _media_signature  # probe imports servers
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
                        _seg_cache.put(u, body)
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
                        _PROXY_STATS["bytes_served"] += (end - start + 1)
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
                        _PROXY_STATS["bytes_served"] += len(first)
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        _sent += len(chunk)
                        _PROXY_STATS["bytes_served"] += len(chunk)
                        if time.monotonic() - _SEG_SERVED["at"] > 0.5:
                            _SEG_SERVED["at"] = time.monotonic()   # bytes still moving = still progressing
                    # What one segment costs, for the first few of a cast. Playback cannot begin until
                    # the receiver has identified the media, and it identifies it by reading a whole
                    # segment, so this is the size and the wait the first frame is behind.
                    _SEG_SERVED["at"] = time.monotonic()
                    _lbl = _res_label(u)
                    if dbg["segn"] < 3 or (_lbl not in dbg["seglbl"] and len(dbg["seglbl"]) < 8):
                        dbg["segn"] += 1
                        dbg["seglbl"].add(_lbl)
                        _sig = "ts" if first[:1] == b"\x47" else ("mp4" if first[4:8] in (b"ftyp", b"styp", b"moof", b"sidx") else first[:4].hex())
                        log(f"proxy: segment {dbg['segn']} ({_lbl}) served {_sent / 1024:.0f}KB in "
                            f"{time.monotonic() - _seg_t0:.1f}s type={ct or '?'} starts={_sig}")
                    return
                self.send_error(404)
            except _UpstreamError as e:
                if dbg["err"] < 4:               # the CDN rejected a segment/playlist -> the receiver can't play it
                    dbg["err"] += 1
                    log(f"proxy: upstream {e.code} for {res_tail}; the receiver gets {e.code}"
                        + (f" ({e.why})" if e.why else ""), logging.WARNING)
                if (p in ("/live.m3u8", "/live.mpd") or p.endswith((".m3u8", ".mpd"))) and e.code in (403, 404, 410):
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
            except urllib.error.URLError as e:
                try:
                    log(f"proxy: upstream network error ({p}): {e}")
                    self.send_error(502)
                except Exception:
                    pass
            except (BrokenPipeError, ConnectionResetError, OSError) as e:
                # requests' errors are OSErrors too: one carrying .request failed toward the CDN,
                # anything else is the receiver closing its connection (normal on seek/stop).
                if getattr(e, "request", None) is not None:
                    log(f"proxy: upstream fetch for {p} failed mid-request: {_why(e)}", logging.WARNING)
                else:
                    log(f"proxy: receiver closed {p} ({type(e).__name__})", logging.DEBUG)
            except Exception as e:
                try:
                    log(f"proxy: HLS fetch failed ({p}): {type(e).__name__}: {str(e)[:80]}")
                    self.send_error(502)
                except Exception:
                    pass
    HlsProxy._playlist = _playlist
    HlsProxy.playlist_items = q_items if _loaded_from_queue else []
    return HlsProxy



