"""Choosing a rendition: every quality decision in one place.

A Source lists its renditions (media/probe.py, resolvers/). This module decides which one a cast plays,
what the popup offers, and which variants an adaptive player may switch between, all against the same
device limits (DeviceCaps.vcodecs, DeviceCaps.max_height):

- automatic picks ("best", a saved preset) only take renditions the device can play;
- an explicit pick of one the profile says it can't play is honoured, with a note: profiles can be wrong
  (4XVR was thought not to decode AV1, and does), so forcing stays possible;
- a strategy that can only serve some renditions (YouTube's as-is DASH needs mp4 codecs) passes
  `accept`; that restriction is absolute, unlike the device's.
"""

import re
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

from ..core.codecs import codec_family, codec_label
from ..core.source import Rendition, Source

# Most broadly decodable first: the default when two renditions differ only by codec.
COMPAT_FIRST = ("avc", "av1", "hevc", "vp9", "vp8")


def _limits(caps) -> Tuple[int, set]:
    if caps is None:
        return 0, set()
    max_h = getattr(caps, "max_height", 0) or getattr(getattr(caps, "profile", None), "max_height", 0) or 0
    return int(max_h), set(getattr(caps, "vcodecs", None) or ())


def playable(r: Rendition, caps) -> Tuple[bool, str]:
    """Whether the device's profile says it can play r, and if not, why. Unknown facts count as playable."""
    max_h, vcodecs = _limits(caps)
    if r.vcodec and vcodecs and r.vcodec not in vcodecs:
        return False, f"this device doesn't decode {codec_label(r.vcodec)}"
    if max_h and r.height > max_h:
        return False, f"taller than this device's {max_h}p limit"
    return True, ""


@dataclass
class Choice:
    rendition: Optional[Rendition]
    notes: List[str] = field(default_factory=list)
    forced: bool = False             # an explicit pick the profile says won't play

    def describe(self) -> str:
        if self.rendition is None:
            return "no rendition: " + "; ".join(self.notes)
        return self.rendition.label + (f" ({'; '.join(self.notes)})" if self.notes else "")


def _parse_request(request: str):
    """'best' -> ('best', None); '720p'/'720p60' -> ('height', (720, 60)); anything else -> ('id', it)."""
    q = (request or "best").strip()
    if q in ("", "best", "auto"):
        return "best", None
    m = re.match(r"^(\d{3,4})p?(\d{2,3})?$", q)
    if m:
        return "height", (int(m.group(1)), int(m.group(2) or 0))
    return "id", q


def choose(source: Source, caps, request: str = "best", prefer=COMPAT_FIRST,
           accept: Optional[Callable[[Rendition], bool]] = None) -> Choice:
    """The rendition to cast for request ('best', '720p', '1080p60', 'itag:137', a rendition id)."""
    rs = [r for r in source.renditions if accept is None or accept(r)]
    notes: List[str] = []
    if len(rs) < len(source.renditions):
        notes.append(f"{len(source.renditions) - len(rs)} rendition(s) this path can't serve left out")
    if not rs:
        return Choice(None, notes + ["nothing this path can serve"])

    def rank(r):
        ok = playable(r, caps)[0]
        pref = prefer.index(r.vcodec) if r.vcodec in prefer else len(prefer)
        return (ok, r.height, r.fps, not r.hdr, -pref, r.bandwidth)

    def explicit(r):
        ok, why = playable(r, caps)
        if ok:
            return Choice(r, notes)
        return Choice(r, notes + [f"picked explicitly although {why}"], forced=True)

    pool = [r for r in rs if playable(r, caps)[0]]
    kind, val = _parse_request(request)
    if kind == "id":
        exact = [r for r in rs if r.id == val or r.quality == val]
        if exact:
            return explicit(max(exact, key=rank))
        notes.append(f"{val} isn't offered here; choosing automatically")
        kind = "best"
    if kind == "height":
        h, fps = val
        at = [r for r in rs if r.height == h and (not fps or round(r.fps) == fps)] or \
             [r for r in rs if r.height == h]
        if at:
            return explicit(max(at, key=rank))
        below = [r for r in pool if r.height <= h]
        if below:
            r = max(below, key=rank)
            return Choice(r, notes + [f"no {h}p; nearest below is {r.quality}"])
        kind = "best"
    if pool:
        return Choice(max(pool, key=rank), notes)
    r = max(rs, key=rank)
    return Choice(r, notes + [f"nothing is playable per the device profile ({playable(r, caps)[1]}); trying {r.quality}"])


def bounded_request(request: str, caps) -> str:
    """For a source whose ladder we can't see (streamlink picks by name): the request with the device's
    height limit applied. 'best' becomes '<max>p'; a taller named height is lowered; ids stay."""
    max_h, _ = _limits(caps)
    if not max_h:
        return request or "best"
    kind, val = _parse_request(request)
    if kind == "best":
        return f"{max_h}p"
    if kind == "height" and val[0] > max_h:
        return f"{max_h}p"
    return request


def streamlink_selection(request: str, caps) -> Tuple[str, List[str]]:
    """streamlink picks a stream by name from a ladder we don't see. Returns (quality spec, extra options):
    a named height becomes a fallback list of streamlink's names for it ('720p60,720p,720p30,best'), and
    the device's height limit excludes taller streams from 'best' and every fallback.

    Streamlink evaluates filter expressions per stream-sorting group:
    - YouTube splits 60 fps into 'high_frame_rate' and the rest into 'pixels'.
    - Twitch and the generic plugin keep all streams in 'pixels', where 720p60 weighs 780 and >720p (weight 720)
      would erroneously drop 720p60.
    Using `[f">{max_h}p60", f">{max_h + 60}p"]` cuts `high_frame_rate` at max_h (e.g. >720p60 excludes 1080p60)
    and `pixels` at max_h+60 (e.g. >780p excludes 1080p while preserving 720p60 which weighs max_h+60)."""
    max_h, _ = _limits(caps)
    opts = ["--stream-sorting-excludes", f">{max_h}p60,>{max_h + 60}p"] if max_h else []
    kind, val = _parse_request(request)
    if kind == "height":
        h, fps = val
        names = ([f"{h}p{fps}"] if fps else []) + [f"{h}p60", f"{h}p", f"{h}p30"]
        return ",".join(dict.fromkeys(names)) + ",best", opts
    if kind == "id":
        return f"{val},best", opts
    return "best", opts


def ladder(source: Source, caps) -> List[dict]:
    """What the popup lists: one entry per quality label, highest first, each saying whether this device
    can play it and why not. Unplayable ones stay listed so they can still be forced."""
    best = {}
    for r in source.renditions:
        if not r.height:
            continue
        ok, why = playable(r, caps)
        cur = best.get(r.quality)
        # a playable codec wins over an unplayable one at the same quality
        if cur is None or (ok and not cur["playable"]):
            best[r.quality] = {"id": r.id or r.quality, "quality": r.quality, "label": r.label,
                               "height": r.height, "vcodec": r.vcodec, "playable": ok, "why": why}
    return sorted(best.values(), key=lambda e: e["height"], reverse=True)


def filter_master(text: str, caps) -> Tuple[str, List[str]]:
    """A master playlist with the variants this device can't play removed, for an adaptive player that
    would otherwise switch up into them. Returns (text, dropped labels). Never removes every variant:
    when none would remain, the master is returned unchanged."""
    max_h, vcodecs = _limits(caps)
    if not (max_h or vcodecs) or "#EXT-X-STREAM-INF" not in (text or ""):
        return text, []
    lines = text.splitlines()
    out, dropped, kept, i = [], [], 0, 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("#EXT-X-STREAM-INF"):
            j = i + 1
            while j < len(lines) and (not lines[j].strip() or lines[j].startswith("#")):
                j += 1
            mres = re.search(r"RESOLUTION=\d+x(\d+)", ln)
            mcod = re.search(r'CODECS="([^"]+)"', ln)
            h = int(mres.group(1)) if mres else 0
            vc = codec_family(mcod.group(1)) if mcod else ""
            vc = vc if vc in COMPAT_FIRST else ""
            bad = (max_h and h > max_h) or (vc and vcodecs and vc not in vcodecs)
            if bad:
                dropped.append(f"{h}p {codec_label(vc) if vc else ''}".strip())
                i = j + 1
                continue
            kept += 1
            out.extend(lines[i:j + 1])
            i = j + 1
            continue
        out.append(ln)
        i += 1
    if not kept:
        return text, []
    return "\n".join(out) + ("\n" if text.endswith("\n") else ""), dropped
