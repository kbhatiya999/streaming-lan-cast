"""CastPipeline: Composable, decoupled request processing pipeline for casting sessions."""

from abc import ABC, abstractmethod
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from ..config import (
    PLAYLIST_FILE,
    PROXY_LINK_FILE,
    SOURCE_FILE,
)
from ..core.engine import (
    _headers_list_to_map,
    _safe_quality,
    parse_replay_headers,
    probe_stream,
)
from ..core.enums import TransportProtocol
from ..core.profile import DeviceProfileRegistry
from ..core.session import DeviceCaps
from ..core.session_record import read_session, save_last_cast
from ..core.source import Source, Timeline
from ..core.tuning import (
    extract_site_domain,
    get_tuning_combo,
    tuning_key,
)
from ..drivers.dlna import _dlna_control_for
from ..drivers.player import create_player
from ..media.candidates import CandidatePool
from ..media.probe import probe as probe_source
from ..media.renditions import choose
from ..resolvers.registry import ResolverRegistry
from ..sites.registry import SiteRegistry
from ..utils import (
    _redact_url,
    _safe_unlink,
    log,
    save_cast_state,
)
from ..utils.network import normalize_media_url
from .discovery import peek_device_by_host
from .launcher import build_cast_args, spawn_proxy
from .qualities import fetch_stream_title


_ORIG_FUNCS = {
    "peek_device_by_host": peek_device_by_host,
    "build_cast_args": build_cast_args,
    "spawn_proxy": spawn_proxy,
    "_dlna_control_for": _dlna_control_for,
    "create_player": create_player,
    "probe_source": probe_source,
    "probe_stream": probe_stream,
    "ResolverRegistry": ResolverRegistry,
    "fetch_stream_title": fetch_stream_title,
    "save_last_cast": save_last_cast,
    "save_cast_state": save_cast_state,
    "read_session": read_session,
}


def _srv_attr(name: str, default: Any) -> Any:
    """Resolve control.pipeline or control.server attribute dynamically for test isolation."""
    local_val = globals().get(name, default)
    orig_val = _ORIG_FUNCS.get(name)
    if orig_val is not None and local_val is not orig_val:
        return local_val
    try:
        from . import server as _srv
        return getattr(_srv, name, local_val)
    except Exception:
        return local_val


class PipelineError(Exception):
    """Raised when pipeline execution cannot proceed, holding error telemetry."""

    def __init__(self, reason: str, message: str, status_code: int = 200):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.status_code = status_code


class CastContext:
    """Carries session parameters and intermediate artifacts through the CastPipeline."""

    def __init__(
        self,
        request: Dict[str, Any],
        state_mgr: Any = None,
        lock_refusal: Optional[Callable[[str], bool]] = None,
        self_script: Optional[str] = None,
        handoff_fn: Optional[Callable[..., Any]] = None,
        last_src: Optional[Dict[str, Any]] = None,
        finalize_attempt_fn: Optional[Callable[..., Any]] = None,
    ):
        self.req: Dict[str, Any] = request
        self.state_mgr = state_mgr
        self.lock_refusal = lock_refusal
        self.self_script = self_script
        self.handoff_fn = handoff_fn
        self.last_src = last_src
        self.finalize_attempt_fn = finalize_attempt_fn

        # Normalized request inputs
        self.hold: bool = False
        self.url: str = ""
        self.device: str = ""
        self.name: str = ""
        self.title: str = ""
        self.quality: str = "best"
        self.media: str = ""
        self.medias_raw: str = ""
        self.headers: List[str] = []
        self.hmap: Dict[str, str] = {}
        self.queue_items: List[Dict[str, Any]] = []
        self.queue_mode: str = "playlist"
        self.is_append_mode: bool = False

        # Device & Capabilities
        self.cast_info: Optional[Dict[str, Any]] = None
        self.is_cast: bool = False
        self.kind_proto: TransportProtocol = TransportProtocol.DLNA
        self.dev_caps: Optional[DeviceCaps] = None
        self.target_profile: Any = None
        self.site_plugin: Any = None

        # Media resolution
        self.chosen_url: str = ""
        self.source_obj: Optional[Source] = None
        self.from_page: bool = False
        self.source_file: str = ""
        self.rendition_label: str = ""
        self.rendition_forced: bool = False
        self.candidate_pool: Optional[CandidatePool] = None
        self.ladder: Dict[int, str] = {}

        # Tuning & Strategy
        self.strategy: str = ""
        self.force_hls: bool = False
        self.params: Dict[str, Any] = {}
        self.saved_pinned: bool = False
        self.pinned_by: str = ""

        # Telemetry & Output
        self.cast_snap: Dict[str, Any] = {}
        self.session_snap: Dict[str, Any] = {}


class PipelineStage(ABC):
    """Abstract stage in the cast execution pipeline."""

    @abstractmethod
    def process(self, ctx: CastContext) -> None:
        """Process context; mutate state or raise PipelineError on fatal condition."""
        pass


def _is_screen_cast(ctx: CastContext) -> bool:
    """True when the request targets live browser tab/screen capture ingest."""
    strat = (ctx.req.get("strategy", [""])[0]).strip().lower()
    return bool(
        strat == "screen-cast"
        or (ctx.url or "").startswith("screen://")
        or "/screen/pull" in (ctx.media or "")
    )


class NormalizeRequestStage(PipelineStage):
    """Extracts, normalizes, and validates user inputs, headers, and playlists."""

    def process(self, ctx: CastContext) -> None:
        q = ctx.req
        _safe_unlink(PROXY_LINK_FILE)

        ctx.hold = (q.get("hold", [""])[0]).strip() == "1"
        ctx.url = normalize_media_url((q.get("url", [""])[0]).strip())
        ctx.device = (q.get("device", [""])[0]).strip()

        if ctx.lock_refusal and ctx.lock_refusal(ctx.device):
            raise PipelineError("device-locked", "Device is locked by another session", status_code=200)

        ctx.name = (q.get("name", [""])[0]).strip()
        ctx.title = (q.get("title", [""])[0]).strip()
        ctx.quality = _safe_quality(q.get("quality", [""])[0])
        ctx.media = normalize_media_url((q.get("media", [""])[0]).strip())
        ctx.medias_raw = (q.get("medias", [""])[0]).strip()
        ctx.headers = parse_replay_headers(q.get("headers", [""])[0])
        ctx.hmap = _headers_list_to_map(ctx.headers)

        items_raw = (q.get("items", [""])[0]).strip()
        queue_items = []
        if items_raw:
            try:
                queue_items = json.loads(items_raw)
            except Exception:
                queue_items = []

        if isinstance(queue_items, list) and len(queue_items) >= 1:
            it0 = queue_items[0]
            if not ctx.url:
                ctx.url = it0.get("url", "")
            if not ctx.media:
                ctx.media = it0.get("media", "")
            if not ctx.url and ctx.media:
                ctx.url = ctx.media
            if not (ctx.url.startswith("http://") or ctx.url.startswith("https://")) and ctx.media:
                ctx.url = ctx.media
            if not ctx.media and (ctx.url.startswith("http://") or ctx.url.startswith("https://")):
                ctx.media = it0.get("media", "")
            if not ctx.headers and it0.get("headers"):
                ctx.headers = parse_replay_headers(json.dumps(it0.get("headers", {})))
                ctx.hmap = _headers_list_to_map(ctx.headers)
            if not ctx.title:
                ctx.title = f"{it0.get('title', 'Video 1')} (+{len(queue_items)-1} more)" if len(queue_items) > 1 else it0.get("title", "Video 1")

            ctx.queue_mode = (q.get("mode", [""])[0] or q.get("queue_mode", [""])[0]).strip().lower()
            if not ctx.queue_mode:
                ctx.queue_mode = "append" if (q.get("append_mode", ["0"])[0] in ("1", "true", "yes")) else "playlist"
            ctx.is_append_mode = (ctx.queue_mode == "append")
            ctx.queue_items = queue_items

            if len(queue_items) > 1:
                from ..servers.media_server import save_queue_items
                try:
                    with open(PLAYLIST_FILE, "w", encoding="utf-8") as f:
                        json.dump({"items": queue_items, "mode": ctx.queue_mode}, f)
                    save_queue_items(queue_items)
                except Exception as e:
                    log(f"control: error writing PLAYLIST_FILE: {e}", logging.WARNING)
            else:
                _safe_unlink(PLAYLIST_FILE)
        else:
            ctx.queue_mode = (q.get("mode", [""])[0] or q.get("queue_mode", [""])[0]).strip().lower()
            if not ctx.queue_mode:
                ctx.queue_mode = "append" if (q.get("append_mode", ["0"])[0] in ("1", "true", "yes")) else "playlist"
            ctx.is_append_mode = (ctx.queue_mode == "append")
            _safe_unlink(PLAYLIST_FILE)

        if ctx.media and not (ctx.media.startswith("http://") or ctx.media.startswith("https://")):
            ctx.media = ""
        if not ctx.url and ctx.media:
            ctx.url = ctx.media

        ctx.cast_snap = {
            "time": time.time(),
            "time_iso": time.strftime("%Y-%m-%d %H:%M:%S"),
            "url": ctx.url,
            "device": ctx.device,
            "name": ctx.name,
            "title": ctx.title,
            "quality": ctx.quality,
            "media": ctx.media,
            "medias": ctx.medias_raw,
            "headers": ctx.headers,
            "items": ctx.queue_items,
            "strategy": (q.get("strategy", [""])[0]).strip(),
            "profile": (q.get("profile", [""])[0]).strip(),
            "status": "starting",
        }
        _srv_attr("save_last_cast", save_last_cast)(ctx.cast_snap)

        if not (ctx.url.startswith("http://") or ctx.url.startswith("https://") or ctx.url.startswith("screen://") or ctx.media):
            err = "invalid URL: " + ctx.url[:60]
            raise PipelineError("invalid-url", err)


class DeviceResolutionStage(PipelineStage):
    """Inspects target endpoint, detects unresponsive devices, and resolves capabilities & profiles."""

    def process(self, ctx: CastContext) -> None:
        q = ctx.req
        peek_fn = _srv_attr("peek_device_by_host", peek_device_by_host)
        ctx.cast_info = peek_fn(ctx.device) if ctx.device else None
        if ctx.cast_info and ctx.cast_info.get("unresponsive"):
            err = f"{ctx.cast_info.get('name') or ctx.device} isn't responding: restart its player app"
            raise PipelineError("unresponsive", err)

        ctx.is_cast = bool(ctx.cast_info and ctx.cast_info.get("kind") == "cast")
        ctx.kind_proto = TransportProtocol.CAST if ctx.is_cast else TransportProtocol.DLNA

        dev_name = ctx.name or (ctx.cast_info.get("name") if ctx.cast_info else "") or ctx.device
        dev_model = (ctx.cast_info.get("model") if ctx.cast_info else "") or ""
        ctx.dev_caps = DeviceCaps(model=dev_model or dev_name, transport="cast" if ctx.is_cast else "dlna")

        explicit_profile = (q.get("profile", [""])[0]).strip()
        auto_prof = DeviceProfileRegistry.resolve(model=dev_model, name=dev_name)
        if explicit_profile and explicit_profile.lower() != "auto":
            cand_prof = DeviceProfileRegistry.get(explicit_profile)
            if ctx.is_cast and cand_prof and cand_prof.preferred_transport == "dlna" and cand_prof.name != auto_prof.name:
                ctx.target_profile = auto_prof
            else:
                ctx.target_profile = cand_prof
        else:
            ctx.target_profile = auto_prof

        ctx.site_plugin = SiteRegistry.resolve(ctx.url or ctx.media)


class CandidateSelectionStage(PipelineStage):
    """Populates CandidatePool, probes HTTP status, handles deobfuscation, and resolves ladder/media."""

    def process(self, ctx: CastContext) -> None:
        if _is_screen_cast(ctx):
            return
        q = ctx.req
        pool = CandidatePool(site_plugin=ctx.site_plugin, headers=ctx.hmap, page_url=ctx.url)
        ladder_json = q.get("ladder", ["{}"])[0] or "{}"
        picked_url = pool.add_ladder(ladder_json, ctx.dev_caps, ctx.quality)
        ctx.ladder = pool.ladder

        if not ctx.medias_raw and not picked_url:
            return

        if ctx.medias_raw:
            pool.add_candidates(ctx.medias_raw)
        if ctx.media:
            pool.add_candidates(ctx.media)

        ctx.candidate_pool = pool
        chosen_url, src, from_page = pool.resolve_best_playable(probe_media=False)
        ctx.chosen_url = chosen_url
        ctx.source_obj = src
        ctx.from_page = from_page
        if chosen_url:
            ctx.media = chosen_url


class SourceResolutionStage(PipelineStage):
    """Validates candidate Source or falls back to ResolverRegistry / streamlink probing."""

    def process(self, ctx: CastContext) -> None:
        if _is_screen_cast(ctx):
            target_url = ctx.media or ctx.url
            ctx.source_obj = Source(
                protocol="screen",
                url=target_url,
                resolver="screen",
                title=ctx.title or "Tab / Screen Cast",
                timeline=Timeline(kind="live"),
                castable=True,
            )
            ctx.chosen_url = target_url
            ctx.media = target_url
            return
        src = ctx.source_obj
        media = ctx.media
        url = ctx.url
        probe_fn = _srv_attr("probe_source", probe_source)
        probe_stream_fn = _srv_attr("probe_stream", probe_stream)
        resolver_reg = _srv_attr("ResolverRegistry", ResolverRegistry)

        if src is None and media:
            log("control: casting the stream the browser found; the page isn't fetched")
            try:
                src = probe_fn([media], ctx.hmap)
            except Exception as e:
                log(f"control: probe of captured stream failed: {type(e).__name__}", logging.WARNING)

        if src is not None and not src.castable and src.reason == "not-media" and url:
            log(f"control: media is not a direct media stream ({_redact_url(media)[:60]}); attempting page resolution on {url[:60]}")
            src = None
            media = ""

        if src is None and url and not media:
            try:
                resolved = ctx.site_plugin.resolve_source(url, headers=ctx.hmap, caps=ctx.dev_caps, quality=ctx.quality)
                if not resolved:
                    resolved = resolver_reg.resolve(url, hmap=ctx.hmap, caps=ctx.dev_caps, quality=ctx.quality)
                if resolved:
                    src = resolved[0]
                    media = src.url
            except Exception as e:
                log(f"control: resolver failure: {e}", logging.DEBUG)

        if src is not None:
            if not src.url or not src.castable:
                reason = src.reason or "unplayable"
                emsg = {
                    "obfuscated": "this server hides the video inside images - try another server",
                    "drm": "this stream is DRM-protected",
                    "not-media": "No castable video stream found on this page. Try playing the video first.",
                    "upcoming": "This YouTube premiere/stream is scheduled and has not started yet.",
                }
                err = emsg.get(reason, f"stream not castable ({reason})")
                raise PipelineError(reason, err)
            media = src.url
            if getattr(getattr(src, "timeline", None), "kind", "") == "unknown":
                if ctx.from_page:
                    src.timeline = Timeline(kind="vod", duration=src.timeline.duration)
                elif src.protocol in ("hls", "dash") and (src.playing_url or src.url):
                    try:
                        probed = probe_fn([src.playing_url or src.url], ctx.hmap, probe_media=True, guess=False)
                        if getattr(probed, "timeline", None) and probed.timeline.kind != "unknown":
                            src.timeline = probed.timeline
                    except Exception:
                        pass

        if not media and url:
            probe_res = probe_stream_fn(url, headers=ctx.headers)
            reason = "not-media"
            err = "No castable video stream found on this page. Try playing the video first."
            if (isinstance(probe_res, dict) and probe_res.get("status") == "drm") or getattr(probe_res, "reason", "") == "drm":
                reason = "drm"
                err = "this stream is DRM-protected and cannot be cast"
            raise PipelineError(reason, err)

        ctx.source_obj = src
        ctx.media = media


class TuningResolutionStage(PipelineStage):
    """Evaluates strategy selection, parameters, force_hls overrides, and saved presets."""

    def process(self, ctx: CastContext) -> None:
        q = ctx.req
        force_hls = (q.get("force_hls", ["0"])[0]).strip().lower() in ("1", "true", "yes")
        strategy = (q.get("strategy", [""])[0]).strip()

        if isinstance(ctx.queue_items, list) and len(ctx.queue_items) > 1:
            if ctx.is_append_mode:
                force_hls = True
                if not strategy or strategy == "auto":
                    strategy = "proxied-hls"
            elif getattr(ctx.target_profile, "hls_fmp4", True) or not getattr(ctx.target_profile, "file_fmp4", False):
                force_hls = True
                if not strategy or strategy == "auto":
                    strategy = "proxied-hls"

        saved_params = {}
        saved_pinned = False

        if strategy and strategy != "auto":
            try:
                explicit = json.loads(q.get("params", ["{}"])[0] or "{}")
            except Exception:
                explicit = {}
            if isinstance(explicit, dict) and explicit:
                from ..strategies import get as get_strategy
                st = get_strategy(strategy)
                unknown = sorted(set(explicit) - {p.id for p in st.params}) if st else []
                if unknown:
                    raise PipelineError("invalid-params", f"{strategy} has no parameter {', '.join(unknown)}")
                saved_params = explicit
            log(f"control: cast with chosen strategy {strategy}" + (f" params={saved_params}" if saved_params else ""))

        skip_saved = (q.get("nosaved", ["0"])[0]).strip() in ("1", "true", "yes")
        if skip_saved:
            log("control: Auto chosen in Tune; the saved preset is skipped for this cast")
        if (not strategy or strategy == "auto") and not skip_saved:
            saved_combo = get_tuning_combo(ctx.url, ctx.device)
            if saved_combo:
                strategy = saved_combo.get("strategy", "")
                saved_params = saved_combo.get("params") or {}
                if isinstance(saved_params, str):
                    try:
                        saved_params = json.loads(saved_params)
                    except Exception:
                        saved_params = {}
                if not isinstance(saved_params, dict):
                    saved_params = {}
                if not ctx.quality or ctx.quality == "best":
                    ctx.quality = saved_combo.get("quality", ctx.quality)
                saved_pinned = True
                tkey = tuning_key(extract_site_domain(ctx.url), ctx.device)
                log(f"control: saved combo pinned for <{tkey}>: strategy={strategy}, quality={ctx.quality}, params={saved_params}")

        if _is_screen_cast(ctx):
            strategy = "screen-cast"
        ctx.strategy = strategy
        ctx.force_hls = force_hls
        ctx.params = saved_params
        ctx.saved_pinned = saved_pinned
        ctx.pinned_by = "saved" if saved_pinned else ""


class WorkerSpawnStage(PipelineStage):
    """Serializes Source handoff, spawns detached worker subprocess, stages next tracks, and records state."""

    def process(self, ctx: CastContext) -> None:
        q = ctx.req
        source_file = ""
        src = ctx.source_obj
        media = ctx.media

        build_fn = _srv_attr("build_cast_args", build_cast_args)
        spawn_fn = _srv_attr("spawn_proxy", spawn_proxy)
        peek_fn = _srv_attr("peek_device_by_host", peek_device_by_host)
        dlna_ctrl_fn = _srv_attr("_dlna_control_for", _dlna_control_for)
        create_player_fn = _srv_attr("create_player", create_player)
        title_fn = _srv_attr("fetch_stream_title", fetch_stream_title)
        save_last_fn = _srv_attr("save_last_cast", save_last_cast)
        save_state_fn = _srv_attr("save_cast_state", save_cast_state)
        read_sess_fn = _srv_attr("read_session", read_session)

        if ctx.state_mgr and ctx.state_mgr.is_alive():
            if ctx.finalize_attempt_fn:
                ctx.finalize_attempt_fn(ctx.state_mgr.state.url, ctx.state_mgr.state.device, wait_s=2.0)

        if src is not None:
            if ctx.handoff_fn:
                media, ctx.quality, ok = ctx.handoff_fn(
                    ctx.url, src, ctx.dev_caps, ctx.quality, ctx.from_page, ctx.params,
                    pinned_by=ctx.pinned_by,
                )
                source_file = SOURCE_FILE if ok else ""
            else:
                pick = choose(src, ctx.dev_caps, ctx.quality)
                ctx.rendition_label = pick.rendition.label if pick.rendition else ""
                ctx.rendition_forced = pick.forced
                target = pick.rendition.url if pick.rendition else (media or src.url)
                media = target
                data = {
                    "source": src.to_dict(),
                    "target": target,
                    "quality": ctx.quality,
                    "rendition": ctx.rendition_label,
                    "forced": ctx.rendition_forced,
                    "pinned_by": ctx.pinned_by,
                    "params": ctx.params,
                }
                try:
                    with open(SOURCE_FILE, "w", encoding="utf-8") as f:
                        json.dump(data, f)
                    source_file = SOURCE_FILE
                except Exception as e:
                    log(f"control: error writing SOURCE_FILE: {e}", logging.WARNING)
        elif ctx.last_src is not None:
            ctx.last_src.update(url="", src=None)

        ctx.media = media
        ctx.source_file = source_file

        resume_at = None
        is_queue_cast = bool(ctx.queue_items) or q.get("queue", [""])[0] == "1"
        if not is_queue_cast:
            if q.get("start", [""])[0]:
                try:
                    resume_at = float(q["start"][0])
                except ValueError:
                    pass
            elif not (src is not None and src.is_live) and not (q.get("dvrstart", [""])[0] or q.get("fromstart", [""])[0]):
                try:
                    from .resume import point as _resume_point
                    resume_at = _resume_point(ctx.url)
                    if resume_at:
                        log(f"control: resuming at {int(resume_at) // 60}:{int(resume_at) % 60:02d} "
                            "(where this video was when it was last cast)")
                except Exception:
                    pass

        prof_name = (
            ctx.target_profile.name
            if (ctx.target_profile and ctx.target_profile != DeviceProfileRegistry._DEFAULT)
            else ""
        )
        cands = ctx.candidate_pool.candidates if ctx.candidate_pool else []

        # "Let other devices control the cast"; remembered so a re-cast keeps it
        others = q.get("others", [""])[0] == "1"
        if ctx.last_src is not None:
            ctx.last_src["others"] = others

        extra = build_fn(
            url=ctx.url,
            device=ctx.device,
            quality=ctx.quality,
            media="" if source_file else media,
            source_file=source_file,
            kind=ctx.kind_proto.value,
            cast_info=ctx.cast_info,
            title=ctx.title or ctx.url,
            headers=ctx.headers,
            others=others,
            awake=True,
            meta=True,
            profile=prof_name,
            force_hls=ctx.force_hls,
            strategy=ctx.strategy,
            start_at=resume_at,
            params=ctx.params,
            pinned_by=ctx.pinned_by,
            hold=ctx.hold,
            queue_mode=ctx.queue_mode,
            fallback_media=json.dumps(cands) if cands else "",
        )

        epoch = 0
        if ctx.state_mgr:
            ctx.state_mgr.state.queue_mode = ctx.queue_mode
            ctx.state_mgr.update_session(
                url=ctx.url,
                device=ctx.device,
                name=ctx.name or (ctx.cast_info.get("name") if ctx.cast_info else "") or ctx.device,
                title=ctx.title or ctx.url,
                quality=ctx.quality,
                kind=ctx.kind_proto,
                media_url=media,
                cast_uuid=ctx.cast_info.get("uuid") if ctx.is_cast else None,
                cast_port=ctx.cast_info.get("port", 8009) if ctx.is_cast else 8009,
                cast_model=ctx.cast_info.get("model", "") if ctx.is_cast else "",
                cast_name=ctx.cast_info.get("name", "") if ctx.is_cast else "",
                headers=ctx.hmap,
                strategy=ctx.strategy,
                duration=float(getattr(getattr(src, "timeline", None), "duration", 0.0) or 0.0),
            )
            if isinstance(ctx.queue_items, list) and len(ctx.queue_items) >= 1:
                from ..core.playlist import AppendedPlaylist, PlaylistItem
                ctx.state_mgr.playlist = AppendedPlaylist()
                for q_idx, q_it in enumerate(ctx.queue_items):
                    u_it = q_it.get("url", "") or q_it.get("media", "")
                    m_it = q_it.get("media", "") or u_it
                    ctx.state_mgr.playlist.append(PlaylistItem(
                        index=q_idx,
                        url=u_it,
                        media_url=m_it,
                        title=q_it.get("title", f"Video {q_idx+1}"),
                        duration=float(q_it.get("duration", 0.0) or 0.0),
                        headers=q_it.get("headers", {}),
                    ))
                # Chromecast cannot stream /queue/combined.ts for non-HLS MP4 queues; treat non-combined
                # Cast queues as sequential playlist tracks so auto-advance and Next/Prev always work.
                effective_append = ctx.is_append_mode and not (
                    ctx.is_cast and len(ctx.state_mgr.playlist.items) > 1
                    and (ctx.strategy or "").lower() not in ("proxied-hls", "stitched-mp4")
                )
                if effective_append:
                    ctx.state_mgr.state.duration = ctx.state_mgr.playlist.total_duration
                    ctx.state_mgr.state.queue_mode = "append"
                else:
                    ctx.state_mgr.state.duration = ctx.state_mgr.playlist.items[0].duration if ctx.state_mgr.playlist.items else 0.0
                    ctx.state_mgr.state.queue_mode = "playlist"
                ctx.is_append_mode = effective_append
                ctx.state_mgr.state.playlist_count = ctx.state_mgr.playlist.count
                ctx.state_mgr.state.playlist = ctx.state_mgr.playlist.to_snap()
                ctx.state_mgr.state.current_track = 0
                ctx.state_mgr.state.current_track_title = ctx.state_mgr.playlist.items[0].title if ctx.state_mgr.playlist.items else ""
                save_state_fn(ctx.state_mgr.state.to_dict())
                if len(ctx.queue_items) > 1:
                    try:
                        with open(PLAYLIST_FILE, "w", encoding="utf-8") as f:
                            json.dump({"items": ctx.queue_items, "mode": ctx.state_mgr.state.queue_mode}, f)
                    except Exception:
                        pass

            ctx.state_mgr.state.hold = ctx.hold
            ctx.state_mgr.state.auto_note = {}
            ctx.state_mgr.state.ladder = ctx.ladder
            ctx.state_mgr.state.profile = prof_name

            ctrl = ctx.cast_info.get("control_url", "") if (ctx.cast_info and not ctx.is_cast) else ""
            if not ctrl and not ctx.is_cast and ctx.device:
                dev_peek = peek_fn(ctx.device)
                ctrl = dev_peek.get("control_url", "") if dev_peek else ""
                if not ctrl:
                    ctrl = dlna_ctrl_fn(ctx.device, "")

            active_player = create_player_fn(
                kind=ctx.kind_proto.value,
                target=ctx.device,
                control_url=ctrl,
                port=ctx.cast_info.get("port", 8009) if (ctx.cast_info and ctx.is_cast) else 8009,
                uuid=ctx.cast_info.get("uuid", "") if (ctx.cast_info and ctx.is_cast) else "",
                model=ctx.cast_info.get("model", "") if (ctx.cast_info and ctx.is_cast) else "",
                name=ctx.cast_info.get("name", "") if (ctx.cast_info and ctx.is_cast) else "",
            )
            ctx.state_mgr.set_player(active_player)

            if len(ctx.state_mgr.playlist.items) > 1 and not ctx.is_cast and not ctx.is_append_mode:
                def _stage_initial_next(p):
                    for _ in range(10):
                        time.sleep(1.0)
                        rec = read_sess_fn() or {}
                        if rec.get("local_url"):
                            break
                    try:
                        nxt_url, nxt_title, nxt_meta = ctx.state_mgr._get_track_target(1)
                        p.set_next(nxt_url, nxt_title, meta=nxt_meta)
                        log(f"control: staged initial Track #2 '{nxt_title}' at {nxt_url} via SetNextAVTransportURI")
                    except Exception as e_stg:
                        log(f"control: stage initial Track #2 error: {e_stg}")
                threading.Thread(target=_stage_initial_next, args=(active_player,), daemon=True).start()

            ctx.state_mgr.set_grace(12.0)
            epoch = ctx.state_mgr.bump_epoch()
            ctx.session_snap = ctx.state_mgr.state.to_snap()

        spawn_fn(extra, headers=ctx.headers, self_script=ctx.self_script)

        ctx.cast_snap.update({
            "status": "spawned",
            "strategy": ctx.strategy,
            "profile": prof_name,
            "media": media,
        })
        save_last_fn(ctx.cast_snap)
        log(f"control: cast {_redact_url(ctx.url)} -> {ctx.name or ctx.device or 'default'}")

        if not ctx.title and ctx.url and ctx.url.startswith("http") and ctx.state_mgr:
            def _title_worker(target_url, cur_epoch):
                t = title_fn(target_url)
                if t:
                    ctx.state_mgr.update_title(t, cur_epoch)
            threading.Thread(target=_title_worker, args=(ctx.url, epoch), daemon=True).start()


class CastPipeline:
    """Orchestrates an ordered series of PipelineStages for a cast session."""

    def __init__(self, stages: Optional[List[PipelineStage]] = None):
        self.stages = stages or []

    @classmethod
    def default(cls) -> "CastPipeline":
        """Builds default production cast execution pipeline."""
        return cls([
            NormalizeRequestStage(),
            DeviceResolutionStage(),
            CandidateSelectionStage(),
            SourceResolutionStage(),
            TuningResolutionStage(),
            WorkerSpawnStage(),
        ])

    def execute(self, ctx: CastContext) -> None:
        """Executes each stage sequentially, stopping on first PipelineError."""
        for stage in self.stages:
            stage.process(ctx)
