"""Orchestrator: resolves sources, chooses renditions, negotiates delivery strategies, and starts sessions.

Replaces the legacy adapter registry with a unified pipeline:
  Resolver (site) -> Rendition choice -> Strategy registry -> Session record publication.
"""

from contextlib import ExitStack
import json
import logging
import os
from typing import List, Optional

from ..core.codecs import codec_label
from ..core.session import DeviceCaps, MediaSession
from ..core.source import Auth, Source, Timeline
from ..media.probe import probe
from ..media.renditions import choose
from ..resolvers import ResolverRegistry
from ..strategies import StrategyContext
from ..strategies import run as run_strategy
from ..utils import _safe_unlink, log, write_cast_notice
from .engine import _headers_list_to_map, _load_handoff, _publish_session, _write_header_config


def cast_session(args, ip: str, caps: DeviceCaps, tv: str = "") -> Optional[MediaSession]:
    """Unified Media Engine Orchestrator: prepares and launches the optimal media delivery strategy.

    1. Loads control server handoff (--source FILE) or resolves Source via ResolverRegistry.
    2. Selects optimal Rendition based on device capabilities (choose()).
    3. Negotiates and starts delivery strategy via strategies.run(ctx, pin).
    4. Falls back through alternate sources when unpinned if initial start fails.
    5. Publishes session record and manages server process cleanups.
    """
    hdrs = [h for h in os.environ.get("SLC_HEADERS", "").split("\n") if h]
    hdrs += list(getattr(args, "add_header", None) or [])
    hmap = _headers_list_to_map(hdrs)
    _load_handoff(args, hmap)

    page_url = getattr(args, "url", "") or ""
    media_url = getattr(args, "media_url", "") or ""
    target = media_url or page_url
    vq = getattr(args, "quality", "best") or "best"
    pin = getattr(args, "strategy", "")
    pin = pin.strip().lower() if isinstance(pin, str) else ""

    from ..config.loader import get_settings
    from .lifecycle import AppLifecycle
    from .pacer import Pacer, PlaybackClock
    settings = get_settings()
    max_ahead = getattr(getattr(settings, "playback", None), "max_ahead_s", 180.0)
    start_at = getattr(args, "start_at", -1.0)
    clock = PlaybackClock(start_offset=start_at if (isinstance(start_at, (int, float)) and start_at > 0) else 0.0)
    pacer = Pacer(clock, max_ahead_s=max_ahead)
    log(f"pacer: active limit {int(max_ahead)}s ahead of playback", logging.INFO)

    with ExitStack() as stack:
        cfg = _write_header_config(hdrs)
        if cfg:
            stack.callback(_safe_unlink, cfg)
        args._header_cfg = cfg
        cleanups = []

        def _cleanup_pending():
            for c in cleanups:
                try:
                    c()
                except Exception:
                    pass
        stack.callback(_cleanup_pending)

        def _finish(sess: MediaSession, active_src: Source) -> MediaSession:
            sess.clock = clock
            sess.pacer = pacer
            _publish_session(sess, active_src, args)
            stack.pop_all()
            if cfg:
                sess.add_cleanup(lambda p=cfg: _safe_unlink(p))
            return sess

        # 1. Acquire candidate Source objects (from handoff or resolvers)
        handed = getattr(args, "source_obj", None)
        if handed is not None:
            sources = [handed]
        else:
            extra = {
                "fallback_media": getattr(args, "fallback_media", ""),
                "dvr_media": getattr(args, "dvr_media", ""),
                "title": getattr(args, "title", ""),
            }
            sources = ResolverRegistry.resolve(target, hmap=hmap, caps=caps, quality=vq, extra=extra)

        if not sources:
            # Universal fallback to pipe Source (streamlink MPEG-TS pipe or spool)
            src_pipe = Source(
                protocol="pipe",
                url=target,
                auth=Auth(headers=dict(hmap)),
                timeline=Timeline(kind="vod" if ((handed is not None and handed.is_vod) or clock.start_offset > 0) else "unknown"),
                resolver="pipe",
            )
            sources = [src_pipe]

        # Build ordered candidate list: primary sources and their alternates
        candidates: List[Source] = []
        for s in sources:
            candidates.append(s)
            for alt in s.alternates:
                candidates.append(alt)

        session = None
        for idx, src in enumerate(candidates):
            if not src.castable:
                if src.reason == "drm":
                    log("orchestrator: stream is DRM-protected; stopping")
                    write_cast_notice("This stream is DRM-protected and can't be cast", code=451, fatal=True)
                    from .session_record import write_session
                    write_session(
                        result="failed",
                        evidence="DRM-protected stream (SAMPLE-AES)",
                        metrics={"error": "DRM-protected"},
                    )
                    return None
                if src.reason == "upcoming":
                    log("orchestrator: YouTube premiere/stream is scheduled/upcoming; stopping")
                    write_cast_notice("This YouTube premiere/stream hasn't started yet.", fatal=True)
                    from .session_record import write_session
                    write_session(
                        result="failed",
                        evidence="Upcoming / scheduled stream",
                        metrics={"error": "upcoming"},
                    )
                    return None
            if idx > 0:
                log(f"orchestrator: trying alternate source [{src.resolver}] {src.url}")

            # 2. Select Rendition and target URL
            source_url = src.url or target
            cast_r = None
            want_pick = False

            if handed is not None and src is handed:
                cast_r = next((r for r in src.renditions if r.url == (media_url or src.url)), None)
                if cast_r is None and len(src.renditions) == 1:
                    cast_r = src.renditions[0]
                if src.protocol == "hls" and (src.is_live or src.separate_audio):
                    source_url = src.playing_url or src.url
                else:
                    source_url = media_url or src.url
                log(f"media: casting the control layer's choice ({(getattr(args, 'handoff', None) or {}).get('rendition') or 'as is'})")
                if len(src.renditions) == 1:
                    cast_r = src.renditions[0]

            if src.timeline.kind == "unknown":
                if src.protocol == "file":
                    src.timeline = Timeline(kind="vod", duration=src.timeline.duration,
                                            window_s=src.timeline.window_s, low_latency=False)
                elif src.protocol in ("hls", "dash") and source_url:
                    probed_tl = probe([source_url], hmap, probe_media=True, guess=False).timeline
                    if probed_tl.kind != "unknown":
                        if probed_tl.duration <= 0 and src.timeline.duration > 0:
                            probed_tl = Timeline(
                                kind=probed_tl.kind,
                                duration=src.timeline.duration,
                                window_s=probed_tl.window_s,
                                low_latency=probed_tl.low_latency,
                            )
                        src.timeline = probed_tl

            # 3. Codec mismatch warning for video playback
            _vcodecs = {cast_r.vcodec} if (cast_r and cast_r.vcodec) else src.vcodecs
            _dev = set(getattr(caps, "vcodecs", None) or ())
            codec_msg = ""
            if _vcodecs:
                log(f"media: source video codecs {sorted(_vcodecs)}; device decodes {sorted(_dev)}")
                if _dev and not (_vcodecs & _dev):
                    _who = getattr(getattr(caps, "profile", None), "name", "") or "this device"
                    codec_msg = (f"{_who} can't decode {'/'.join(sorted(codec_label(c) for c in _vcodecs))} video "
                                 f"(it plays {', '.join(sorted(codec_label(c) for c in _dev))}); this cast will probably fail")

            # 4. Build strategy context and execute
            title = getattr(args, "title", "") or getattr(src, "title", "") or page_url or source_url
            params = (getattr(args, "handoff", None) or {}).get("params") or {}
            if isinstance(params, str):
                try:
                    params = json.loads(params)
                except Exception:
                    params = {}
            if not params and getattr(args, "params", ""):
                try:
                    params = json.loads(args.params)
                except Exception:
                    params = {}
            if not isinstance(params, dict):
                params = {}
            extras = dict(src.extras)
            if "page_url" not in extras and page_url:
                extras["page_url"] = page_url

            ctx = StrategyContext(
                args=args, ip=ip, caps=caps, tv=tv, hmap=hmap, cleanups=cleanups,
                src=src, target=source_url, title=title, quality=vq, rendition=cast_r,
                params=params, extras=extras, clock=clock, pacer=pacer,
            )

            session = run_strategy(ctx, pin)

            if codec_msg and session is not None and session.strategy != "transcode-h264":
                log(f"media: {codec_msg}", logging.WARNING)
                write_cast_notice(codec_msg)

            if session is not None:
                return _finish(session, src)

            if pin and pin != "auto":
                log(f"orchestrator: pinned strategy '{pin}' failed; no fallback (pinned means pinned)", logging.WARNING)
                break

        if session is None and not (pin and pin != "auto"):
            if not any(c.protocol == "pipe" for c in candidates):
                log("orchestrator: all candidate sources failed; trying universal fallback to streamlink pipe")
                pipe_src = Source(
                    protocol="pipe",
                    url=target,
                    auth=Auth(headers=dict(hmap)),
                    timeline=Timeline(kind="vod" if ((handed is not None and handed.is_vod) or clock.start_offset > 0) else "unknown"),
                    resolver="pipe",
                )
                title = getattr(args, "title", "") or page_url or target
                params = (getattr(args, "handoff", None) or {}).get("params") or {}
                if isinstance(params, str):
                    try:
                        params = json.loads(params)
                    except Exception:
                        params = {}
                if not params and getattr(args, "params", ""):
                    try:
                        params = json.loads(args.params)
                    except Exception:
                        params = {}
                if not isinstance(params, dict):
                    params = {}
                ctx = StrategyContext(
                    args=args, ip=ip, caps=caps, tv=tv, hmap=hmap, cleanups=cleanups,
                    src=pipe_src, target=target, title=title, quality=vq, rendition=None,
                    params=params, extras={"page_url": page_url} if page_url else {},
                    clock=clock, pacer=pacer,
                )
                session = run_strategy(ctx, pin)
                if session is not None:
                    return _finish(session, pipe_src)

    return None
