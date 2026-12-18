"""Delivery strategies: the registry, the selector, and the options the popup shows.

REGISTRY is the preference order. The selector walks it calling each strategy's accepts(); a pinned
strategy runs alone (pinned means pinned: no fallback, logged as forced when accepts() says no). In
automatic mode a strategy that fails to start hands over to the next one that accepts.
"""

import logging
from typing import Dict, List, Optional, Tuple

from ..utils import log
from .base import ParamSpec, Provides, Strategy, StrategyContext
from .dash_mpd import DashMpd
from .direct_url import DirectUrl
from .file_proxy import FileProxy
from .file_remux import FileRemux
from .hls_ts import HlsTs
from .live_pipe import LivePipe
from .proxied_hls import ProxiedHls
from .remux_hls import RemuxHls
from .screen_cast import ScreenCast
from .seekable_file import SeekableFile
from .transcode_h264 import TranscodeH264

REGISTRY: List[Strategy] = [
    TranscodeH264(),     # only when the device can't decode the source
    SeekableFile(),      # finished HLS (fMP4/sidx or TS) as one seekable file
    DashMpd(),
    RemuxHls(),
    HlsTs(),             # HLS -> one TS stream, for a DLNA renderer whose HLS player fails (hls_prefer_ts)
    ProxiedHls(),
    FileRemux(),         # only when the MP4's moov is at the end
    FileProxy(),
    DirectUrl(),         # pinned only
    LivePipe(),
    ScreenCast(),        # pinned or protocol=="screen" only
]
_BY_ID = {s.id: s for s in REGISTRY}

ALIASES: Dict[str, str] = {
    "hls-file": "seekable-file",
    "stitched-mp4": "seekable-file",
    "spool": "auto",
}


def get(sid: str) -> Optional[Strategy]:
    norm = (sid or "").strip().lower()
    if norm in ALIASES:
        target = ALIASES[norm]
        if norm == "spool":
            log("strategies: 'spool' is retired; choosing automatically", logging.INFO)
            return None
        log(f"strategies: '{norm}' is now '{target}'", logging.DEBUG)
        norm = target
    return _BY_ID.get(norm)


def extract_site(url: str) -> str:
    """Extract registrable host/domain with port and leading www. stripped."""
    if not url:
        return ""
    try:
        from urllib.parse import urlparse
        p = urlparse(url)
        host = p.netloc or p.path.split("/")[0]
        if ":" in host:
            host = host.split(":")[0]
        host = host.strip().lower()
        if host.startswith("www."):
            host = host[4:]
        return host
    except Exception:
        return ""


def is_tag_allowed(site: str, tag: str, site_allow: Optional[Dict[str, List[str]]] = None) -> bool:
    """Whether tag is allowed on site according to site_allow config, falling back to SitePlugin defaults."""
    if tag in ("player", "outside-vpn"):
        return True
    if site_allow is None:
        from ..config.loader import get_settings
        site_allow = getattr(get_settings(), "site_allow", {})
    if not site:
        return False
    site = site.strip().lower()
    if site.startswith("www."):
        site = site[4:]
    matched_explicit = False
    for s_key, tags in site_allow.items():
        s_norm = s_key.strip().lower()
        if s_norm.startswith("www."):
            s_norm = s_norm[4:]
        if site == s_norm or site.endswith("." + s_norm):
            matched_explicit = True
            if tag in tags:
                return True
    if matched_explicit:
        return False
    from ..sites.registry import SiteRegistry
    plugin = SiteRegistry.resolve(site)
    return tag in (getattr(plugin, "default_site_allow", None) or ())


def select(src, caps, pin: str = "", site: str = "") -> List[Tuple[Strategy, bool, str]]:
    """[(strategy, accepted, why)] to try in order: the pinned one alone, else every automatic strategy
    whose accepts() says yes."""
    from ..config.loader import get_settings
    settings = get_settings()
    site_allow = getattr(settings, "site_allow", {})
    if not site and src and getattr(src, "url", ""):
        site = extract_site(src.url)

    if pin and pin != "auto":
        norm_pin = pin.strip().lower()
        if norm_pin in ALIASES:
            target = ALIASES[norm_pin]
            if norm_pin == "spool":
                log("strategies: 'spool' is retired; choosing automatically", logging.INFO)
                pin = "auto"
            else:
                log(f"strategies: '{norm_pin}' is now '{target}'", logging.DEBUG)
                pin = target

    if pin and pin != "auto":
        st = get(pin)
        if st is None:
            log(f"strategies: unknown pinned strategy '{pin}'; choosing automatically", logging.WARNING)
        else:
            tag = st.requests_for(src)
            if not is_tag_allowed(site, tag, site_allow):
                why = f"{tag} not allowed on {site} (config.ini [site_allow])"
                log(f"strategies: pinned {st.id} rejected: {why}", logging.WARNING)
                return []
            ok, why = st.accepts(src, caps)
            return [(st, ok, why)]

    out = []
    for st in REGISTRY:
        if st.auto:
            ok, why = st.accepts(src, caps)
            tag = st.requests_for(src)
            if not is_tag_allowed(site, tag, site_allow):
                continue
            if ok:
                out.append((st, ok, why))
    return out


def run(ctx: StrategyContext, pin: str = ""):
    """Start the first strategy that serves ctx.src; returns its MediaSession (strategy set) or None."""
    site = extract_site(getattr(ctx.args, "url", "")) or extract_site(getattr(ctx.args, "media_url", "")) or extract_site(ctx.target)
    cands = select(ctx.src, ctx.caps, pin, site=site)
    if not cands:
        from ..config.loader import get_settings
        site_allow = getattr(get_settings(), "site_allow", {})
        dev_name = getattr(getattr(ctx.caps, "profile", None), "name", "") or getattr(ctx.caps, "model", "") or "this device"
        blocked = []
        for st in REGISTRY:
            ok, _ = st.accepts(ctx.src, ctx.caps)
            if ok:
                tag = st.requests_for(ctx.src)
                if not is_tag_allowed(site, tag, site_allow):
                    blocked.append((st, tag))
        if blocked:
            st, tag = blocked[0]
            act = "measures every segment" if tag == "measures" else (f"reads ahead ({tag})" if tag == "reads-ahead" else f"downloads ({tag})")
            msg = f"nothing safe can play this on {dev_name}: {st.id} would work but {act}; allow '{tag}' for {site} to use it"
            log(f"strategies: {msg}", logging.WARNING)
            from ..utils.state import write_cast_notice
            write_cast_notice(msg, fatal=True)
        else:
            log(f"strategies: nothing accepts this source ({ctx.src.describe() if ctx.src else 'unknown'})", logging.WARNING)
        return None

    pinned = bool(pin and pin != "auto" and get(pin))
    log("strategies: " + (f"pinned {cands[0][0].id}" if pinned else "candidates " + ", ".join(st.id for st, _, _ in cands)))
    if not pinned:
        from ..config.loader import get_settings
        site_allow = getattr(get_settings(), "site_allow", {})
        chosen = {st.id for st, _, _ in cands}
        declined = []
        for st in REGISTRY:
            if st.auto and st.id not in chosen:
                tag = st.requests_for(ctx.src)
                if not is_tag_allowed(site, tag, site_allow):
                    reason = f"{tag} not allowed on {site} (config.ini [site_allow])"
                else:
                    reason = st.accepts(ctx.src, ctx.caps)[1]
                declined.append(f"{st.id} ({reason})")
        if declined:
            log("strategies: declined " + "; ".join(declined))
    for st, ok, why in cands:
        if not ok:
            log(f"strategies: {st.id} FORCED although it says: {why}", logging.WARNING)
        try:
            session = st.start(ctx)
        except Exception as e:
            log(f"strategies: {st.id} failed to start: {type(e).__name__}: {str(e)[:120]}", logging.WARNING)
            session = None
        if session is not None:
            session.strategy = st.id
            return session
        if pin and pin != "auto" and get(pin):
            log(f"strategies: pinned {st.id} didn't start; no fallback (pinned means pinned)", logging.WARNING)
            return None
        log(f"strategies: {st.id} didn't start; trying the next")
    return None


def options(src, caps, site: str = "") -> List[Dict]:
    """Every strategy as the popup lists it: whether it applies to this source on this device and why,
    whether it can be forced, and the parameters it actually reads."""
    from ..config.loader import get_settings
    site_allow = getattr(get_settings(), "site_allow", {})
    out = []
    for st in REGISTRY:
        ok, why = st.accepts(src, caps)
        tag = st.requests_for(src)
        allowed = is_tag_allowed(site, tag, site_allow)
        blocked_why = "" if allowed else f"{tag} not allowed on {site} (config.ini [site_allow])"
        out.append({
            "id": st.id,
            "name": st.label,
            "applies": ok,
            "why": why,
            "auto": st.auto,
            "forceable": not ok,
            "observability": st.observability,
            "requests": tag,
            "allowed": allowed,
            "blocked_why": blocked_why,
            "provides": st.provides(src).__dict__,
            "params": [p.to_dict() for p in st.params],
        })
    return out


__all__ = [
    "ALIASES",
    "REGISTRY",
    "ParamSpec",
    "Provides",
    "Strategy",
    "StrategyContext",
    "extract_site",
    "get",
    "is_tag_allowed",
    "options",
    "run",
    "select",
]
