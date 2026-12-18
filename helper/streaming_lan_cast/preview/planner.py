"""Unified browser preview planner and segment/range proxy handlers."""

from collections import OrderedDict
import logging
import re
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..core.pacer import NullPacer
from ..core.session import DeviceCaps
from ..media.probe import media_signature, parse_iso8601_duration, strip_picture
from ..resolvers.registry import ResolverRegistry
from ..servers.fetch import FetchClient, FetchError
from ..servers.hls_file import aes128_cbc_decrypt
from ..servers.manifest import KeyCache, ManifestAST, fetch_key, parse_master_variants
from ..servers.segment_cache import SegmentCache
from ..utils import _ffmpeg_bin, _redact_url, log
from ..utils.network import normalize_media_url
from .isobmff import extract_mp4_codecs, fetch_bytes_range, probe_isobmff_dash, read_init_tracks
from .live_stream import send_live_preview
from .mpd import parse_mpd_manifest
from .ts_remux import pts_delta_seconds, transmux_ts_segment, ts_earliest_pts

_MAX_SESSIONS = 16
_SESSION_TTL_S = 7200.0
_SEG_HEAD_BYTES = 16384
_YT_LIVE_TTL_S = 30.0

_SESSIONS_LOCK = threading.Lock()
_SESSIONS: "OrderedDict[str, PreviewSession]" = OrderedDict()

_YT_LIVE_LOCK = threading.Lock()
_YT_LIVE_CACHE: Dict[Tuple[str, str], Tuple[float, str]] = {}


class PreviewPlanError(Exception):
    """Structured error raised during preview resolution."""

    def __init__(self, code: int, reason: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.reason = reason
        self.message = message


def _is_http_url(u: str) -> bool:
    try:
        p = urllib.parse.urlsplit(u)
        return p.scheme.lower() in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def _is_hls_url(u: str, ct: str = "") -> bool:
    path_low = urllib.parse.urlsplit(u).path.lower()
    ctl = (ct or "").lower()
    return path_low.endswith((".m3u8", ".m3u")) or "mpegurl" in ctl


def _is_dash_url(u: str, ct: str = "") -> bool:
    path_low = urllib.parse.urlsplit(u).path.lower()
    ctl = (ct or "").lower()
    return path_low.endswith(".mpd") or "dash+xml" in ctl


def _default_headers(headers: Optional[Dict[str, str]], page_url: str, raw_url: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for k, v in (headers or {}).items():
        if k and v is not None:
            out[str(k)] = str(v)
    if not any(k.lower() == "referer" for k in out):
        ref_base = page_url if _is_http_url(page_url) else raw_url
        if _is_http_url(ref_base):
            parts = urllib.parse.urlsplit(ref_base)
            if "astalavr" in parts.netloc:
                out["Referer"] = "https://astalavr.com/"
                out["Origin"] = "https://astalavr.com"
            else:
                out["Referer"] = ref_base if page_url and _is_http_url(page_url) else f"{parts.scheme}://{parts.netloc}/"
                out["Origin"] = f"{parts.scheme}://{parts.netloc}"
    if not any(k.lower() == "user-agent" for k in out):
        out["User-Agent"] = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
    return out


def _parse_hls_byterange(br: Optional[str], prev_end: int = 0) -> Tuple[Optional[Tuple[int, int]], int]:
    """Parse an HLS BYTERANGE 'len[@offset]' string into ((start, end), next_prev_end)."""
    if not br:
        return None, prev_end
    if "@" in br:
        len_s, off_s = br.split("@", 1)
        if len_s.isdigit() and off_s.isdigit():
            length, offset = int(len_s), int(off_s)
            if length > 0:
                return (offset, offset + length - 1), offset + length
    elif br.isdigit():
        length = int(br)
        if length > 0:
            offset = prev_end
            return (offset, offset + length - 1), offset + length
    return None, prev_end


def _decrypt_hls_bytes(data: bytes, seg: Dict[str, Any], key_cache: KeyCache, client: FetchClient, headers: Dict[str, str]) -> bytes:
    key_tag = seg.get("key_tag")
    if not key_tag:
        return data
    method = (key_tag.attrs.get("METHOD") or "NONE").upper()
    if method != "AES-128":
        return data
    key_uri = key_tag.attrs.get("URI") or ""
    if not key_uri:
        return data
    abs_key = urllib.parse.urljoin(seg.get("playlist_url") or "", key_uri)
    key_bytes = fetch_key(
        abs_key,
        key_cache,
        lambda u: fetch_bytes_range(client, u, headers=headers, timeout=8),
    )
    if not key_bytes or len(key_bytes) != 16:
        raise FetchError(502, "Failed to fetch AES-128 key")
    iv_attr = key_tag.attrs.get("IV") or ""
    if iv_attr.lower().startswith("0x"):
        iv = bytes.fromhex(iv_attr[2:].rjust(32, "0"))[:16]
    else:
        iv = int(seg.get("sequence_number") or 0).to_bytes(16, "big")
    return aes128_cbc_decrypt(key_bytes, iv, data)


@dataclass
class PreviewTrack:
    """One MSE SourceBuffer track (video, audio, or muxed av) within a PreviewSession."""
    track_id: str
    kind: str  # "dash_sidx" | "dash_segments" | "hls_fmp4" | "hls_ts"
    mime: str
    source_url: str = ""
    segments: List[Dict[str, Any]] = field(default_factory=list)
    init_bytes_by_id: Dict[str, bytes] = field(default_factory=dict)
    init_urls_by_id: Dict[str, Tuple[str, Optional[Tuple[int, int]]]] = field(default_factory=dict)
    init_offsets_by_id: Dict[str, float] = field(default_factory=dict)
    init_tracks_by_id: Dict[str, Dict[int, Tuple[str, int]]] = field(default_factory=dict)
    epoch_base_pts: Dict[int, Optional[int]] = field(default_factory=dict)
    url_refresher: Optional[Callable[[str], Optional[str]]] = None
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class PreviewSession:
    """Active preview session backing /preview/{sid}/* endpoints."""
    sid: str
    mode: str  # "progressive" | "mse_dash" | "mse_hls_fmp4" | "mse_hls_ts" | "live"
    timeline_kind: str  # "vod" | "live"
    duration: float = 0.0
    yt_state: str = ""
    title: str = ""
    quality: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    client: FetchClient = field(default_factory=lambda: FetchClient(pacer=NullPacer(max_bytes=0)))
    segment_cache: SegmentCache = field(default_factory=lambda: SegmentCache(max_segments=16))
    key_cache: KeyCache = field(default_factory=KeyCache)
    # Progressive fields
    media_url: str = ""
    media_mime: str = "video/mp4"
    wrapped_at: int = 0
    total_bytes: int = 0
    url_refresher: Optional[Callable[[str], Optional[str]]] = None
    # MSE fields
    tracks: Dict[str, PreviewTrack] = field(default_factory=dict)
    # Live fields
    live_url: str = ""
    live_is_hls: bool = True
    low_latency: bool = False
    created_at: float = field(default_factory=time.monotonic)
    last_used_at: float = field(default_factory=time.monotonic)

    def to_plan_dict(self, token: str = "") -> Dict[str, Any]:
        """Serialize browser-ready preview plan without exposing upstream credentials or cookie headers."""
        tok_q = f"?token={urllib.parse.quote(token)}" if token else ""
        base = f"/preview/{self.sid}"
        out: Dict[str, Any] = {
            "ok": True,
            "sid": self.sid,
            "mode": self.mode,
            "timeline_kind": self.timeline_kind,
            "duration": round(float(self.duration or 0.0), 3),
            "yt_state": self.yt_state,
            "title": self.title,
            "quality": self.quality,
        }
        if self.mode == "progressive":
            out["media_url"] = f"{base}/media{tok_q}"
        elif self.mode == "live":
            out["media_url"] = f"{base}/live{tok_q}"
        else:
            tr_list = []
            for tid, tr in self.tracks.items():
                init_ids = sorted(
                    set(tr.init_bytes_by_id) | set(tr.init_urls_by_id),
                    key=lambda x: (0, int(x)) if x.isdigit() else (1, x),
                )
                init_urls = {iid: f"{base}/init/{tid}/{iid}{tok_q}" for iid in init_ids}
                init_offsets = {iid: round(float(tr.init_offsets_by_id.get(iid, 0.0)), 6) for iid in init_ids}
                compact_segs = [
                    [
                        round(float(seg["start_s"]), 4),
                        round(float(seg["duration_s"]), 4),
                        str(seg.get("init_id", "0")),
                    ]
                    for seg in tr.segments
                ]
                tr_list.append({
                    "id": tid,
                    "mime": tr.mime,
                    "init_urls": init_urls,
                    "init_offsets": init_offsets,
                    "seg_url_template": f"{base}/seg/{tid}/{{index}}{tok_q}",
                    "segments": compact_segs,
                })
            out["tracks"] = tr_list
        return out

    def close(self) -> None:
        try:
            self.segment_cache.clear()
        except Exception:
            pass
        try:
            self.key_cache.clear()
        except Exception:
            pass
        self.tracks.clear()


def _store_session(session: PreviewSession) -> PreviewSession:
    now = time.monotonic()
    with _SESSIONS_LOCK:
        stale = [
            k for k, v in _SESSIONS.items()
            if (now - v.last_used_at) > _SESSION_TTL_S
        ]
        for k in stale:
            old = _SESSIONS.pop(k, None)
            if old:
                old.close()
        _SESSIONS[session.sid] = session
        _SESSIONS.move_to_end(session.sid)
        while len(_SESSIONS) > _MAX_SESSIONS:
            _, evicted = _SESSIONS.popitem(last=False)
            evicted.close()
    return session


def get_preview_session(sid: str) -> Optional[PreviewSession]:
    if not sid:
        return None
    with _SESSIONS_LOCK:
        sess = _SESSIONS.get(sid)
        if sess is not None:
            sess.last_used_at = time.monotonic()
            _SESSIONS.move_to_end(sid)
        return sess


def close_preview_session(sid: str) -> bool:
    if not sid:
        return False
    with _SESSIONS_LOCK:
        sess = _SESSIONS.pop(sid, None)
    if sess is not None:
        sess.close()
        return True
    return False


def _extract_yt_headers(yt_pick: Dict[str, Any], base_headers: Dict[str, str]) -> Dict[str, str]:
    yt_h = dict(((yt_pick.get("v") or {}).get("http_headers")) or {})
    if yt_pick.get("ua") and not any(k.lower() == "user-agent" for k in yt_h):
        yt_h["User-Agent"] = yt_pick["ua"]
    if yt_h:
        return yt_h
    return dict(base_headers or {})


def _youtube_codecs_from_supported(supported_codecs: Optional[List[str]]) -> str:
    if not supported_codecs:
        return "avc"
    joined = " ".join(supported_codecs).lower()
    if "av01" in joined or "av1" in joined:
        return "any"
    return "avc"


def _browser_supports_codec(codec_str: str, supported_codecs: Optional[List[str]]) -> bool:
    if not supported_codecs or not codec_str:
        return True
    fam = codec_str.split(".", 1)[0].lower()
    for sc in supported_codecs:
        sl = sc.lower()
        if codec_str.lower() in sl or fam in sl:
            return True
    return False


def _build_youtube_dash_session(
    resolve_target: str,
    quality: str,
    headers: Dict[str, str],
    supported_codecs: Optional[List[str]],
    yt_state: str,
    insp: Dict[str, Any],
) -> PreviewSession:
    from ..resolvers.youtube import _resolve_youtube

    want_prog = quality in ("360p", "itag:18")
    if want_prog and insp.get("muxed_mp4"):
        pm_fmt = next((f for f in insp["muxed_mp4"] if str(f.get("format_id")) == "18"), None) or insp["muxed_mp4"][0]
        pm_hdrs = dict(pm_fmt.get("http_headers") or {})
        if not any(k.lower() == "user-agent" for k in pm_hdrs):
            pm_hdrs["User-Agent"] = "Mozilla/5.0"
        return _store_session(PreviewSession(
            sid=uuid.uuid4().hex[:12],
            mode="progressive",
            timeline_kind="vod",
            duration=float(insp.get("duration") or 0.0),
            yt_state=yt_state,
            title=insp.get("title") or "",
            quality=quality or "360p",
            headers=pm_hdrs,
            client=FetchClient(pacer=NullPacer(max_bytes=0), default_headers=pm_hdrs),
            media_url=pm_fmt["url"],
            media_mime="video/mp4",
        ))

    codec_pref = _youtube_codecs_from_supported(supported_codecs)
    preview_caps = DeviceCaps(
        model="Chrome Preview",
        transport="cast",
        can_dash=True,
        vcodecs={"avc", "av1"} if codec_pref == "any" else {"avc"},
    )
    yt_pick = _resolve_youtube(resolve_target, caps=preview_caps, request=quality or "best", codecs=codec_pref)
    if not yt_pick:
        yt_pick = _resolve_youtube(resolve_target, caps=preview_caps, request=quality or "best", codecs="avc")

    if not yt_pick or yt_pick.get("kind") != "vod" or not (yt_pick.get("video") and yt_pick.get("audio")):
        if insp.get("muxed_mp4"):
            pm_fmt = insp["muxed_mp4"][0]
            return _store_session(PreviewSession(
                sid=uuid.uuid4().hex[:12],
                mode="progressive",
                timeline_kind="vod",
                duration=float(insp.get("duration") or 0.0),
                yt_state=yt_state,
                title=insp.get("title") or "",
                quality="360p",
                headers=dict(pm_fmt.get("http_headers") or {"User-Agent": "Mozilla/5.0"}),
                client=FetchClient(pacer=NullPacer(max_bytes=0), default_headers=dict(pm_fmt.get("http_headers") or {"User-Agent": "Mozilla/5.0"})),
                media_url=pm_fmt["url"],
                media_mime="video/mp4",
            ))
        raise PreviewPlanError(502, "upstream_rejected", "Could not resolve playable YouTube VOD formats")

    yt_hdrs = _extract_yt_headers(yt_pick, headers)
    client = FetchClient(pacer=NullPacer(max_bytes=0), default_headers=yt_hdrs)
    v_probe = probe_isobmff_dash(yt_pick["video"], yt_hdrs, client=client)
    a_probe = probe_isobmff_dash(yt_pick["audio"], yt_hdrs, client=client)
    if not v_probe or not a_probe:
        if insp.get("muxed_mp4"):
            pm_fmt = insp["muxed_mp4"][0]
            pm_hdrs = dict(pm_fmt.get("http_headers") or {"User-Agent": "Mozilla/5.0"})
            return _store_session(PreviewSession(
                sid=uuid.uuid4().hex[:12],
                mode="progressive",
                timeline_kind="vod",
                duration=float(insp.get("duration") or 0.0),
                yt_state=yt_state,
                title=insp.get("title") or "",
                quality="360p",
                headers=pm_hdrs,
                client=FetchClient(pacer=NullPacer(max_bytes=0), default_headers=pm_hdrs),
                media_url=pm_fmt["url"],
                media_mime="video/mp4",
            ))
        raise PreviewPlanError(502, "upstream_rejected", "Failed to read DASH video/audio sidx index")

    v_codec = v_probe["codecs"].get("video") or ((yt_pick.get("v") or {}).get("vcodec") or "avc1.640028")
    a_codec = a_probe["codecs"].get("audio") or ((yt_pick.get("a") or {}).get("acodec") or "mp4a.40.2")
    if v_codec.startswith("av01") and supported_codecs and not _browser_supports_codec(v_codec, supported_codecs):
        if yt_pick.get("v_avc") and yt_pick["v_avc"].get("url"):
            v_avc_probe = probe_isobmff_dash(yt_pick["v_avc"]["url"], yt_hdrs, client=client)
            if v_avc_probe:
                v_probe = v_avc_probe
                yt_pick["video"] = yt_pick["v_avc"]["url"]
                yt_pick["v"] = yt_pick["v_avc"]
                v_codec = v_probe["codecs"].get("video") or yt_pick["v"].get("vcodec") or "avc1.640028"

    v_itag = str((yt_pick.get("v") or {}).get("format_id") or "")
    a_itag = str((yt_pick.get("a") or {}).get("format_id") or "")
    refresh_lock = threading.Lock()
    last_refresh = [0.0]

    def _make_refresher(itag: str):
        def _refresh_url(_stale: str) -> Optional[str]:
            if not itag:
                return None
            with refresh_lock:
                if time.monotonic() - last_refresh[0] < 5.0:
                    pass
                else:
                    last_refresh[0] = time.monotonic()
                from ..sites.youtube import inspect_youtube
                fresh_insp = inspect_youtube(resolve_target, bypass_cache=True)
                if not fresh_insp:
                    return None
                f_info = fresh_insp.get("info") or {}
                top_h = f_info.get("http_headers") or {}
                if isinstance(top_h, dict):
                    for hk, hv in top_h.items():
                        if hk and hv:
                            yt_hdrs[str(hk)] = str(hv)
                for fmt in f_info.get("formats") or []:
                    if str(fmt.get("format_id") or "") == itag:
                        fh = fmt.get("http_headers") or {}
                        if isinstance(fh, dict):
                            for hk, hv in fh.items():
                                if hk and hv:
                                    yt_hdrs[str(hk)] = str(hv)
                        break
                client.default_headers.update(yt_hdrs)
                return (fresh_insp.get("urls_by_itag") or {}).get(itag)
        return _refresh_url

    dur = float(yt_pick.get("duration") or insp.get("duration") or v_probe["sidx"]["duration_s"] or 0.0)
    v_track = PreviewTrack(
        track_id="video",
        kind="dash_sidx",
        mime=f'video/mp4; codecs="{v_codec}"',
        source_url=yt_pick["video"],
        segments=[{**s, "init_id": "0"} for s in v_probe["sidx"]["segments"]],
        init_bytes_by_id={"0": v_probe["init_bytes"]},
        init_offsets_by_id={"0": 0.0},
        url_refresher=_make_refresher(v_itag),
    )
    a_track = PreviewTrack(
        track_id="audio",
        kind="dash_sidx",
        mime=f'audio/mp4; codecs="{a_codec}"',
        source_url=yt_pick["audio"],
        segments=[{**s, "init_id": "0"} for s in a_probe["sidx"]["segments"]],
        init_bytes_by_id={"0": a_probe["init_bytes"]},
        init_offsets_by_id={"0": 0.0},
        url_refresher=_make_refresher(a_itag),
    )

    h_val = (yt_pick.get("v") or {}).get("height") or yt_pick.get("height") or 0
    q_label = f"{h_val}p" if h_val else (quality or "")
    return _store_session(PreviewSession(
        sid=uuid.uuid4().hex[:12],
        mode="mse_dash",
        timeline_kind="vod",
        duration=dur,
        yt_state=yt_state,
        title=yt_pick.get("title") or insp.get("title") or "",
        quality=q_label,
        headers=yt_hdrs,
        client=client,
        tracks={"video": v_track, "audio": a_track},
    ))


def _pick_hls_variant_and_audio(
    master_url: str,
    master_text: str,
    quality: str,
    supported_codecs: Optional[List[str]],
) -> Tuple[str, str, str]:
    """Return (video_playlist_url, audio_playlist_url, declared_codecs) from an HLS master."""
    variants = parse_master_variants(master_url, master_text)
    if not variants:
        return master_url, "", ""

    want_h = 0
    if quality and quality not in ("best", "auto"):
        m_h = re.match(r"(\d+)", quality)
        if m_h:
            want_h = int(m_h.group(1))

    def _var_score(v: Dict[str, Any]) -> Tuple[int, int, int, int, int]:
        vc = v.get("vcodec") or ""
        codecs = v.get("codecs") or ""
        c_ok = 1
        if supported_codecs and codecs:
            c_ok = 1 if _browser_supports_codec(codecs.split(",")[0], supported_codecs) else 0
        elif vc == "av1" and supported_codecs and not _browser_supports_codec("av01", supported_codecs):
            c_ok = 0
        h = int(v.get("height") or 0)
        if want_h > 0:
            fit = 2 if h == want_h else (1 if 0 < h <= want_h else 0)
            dist = -abs(h - want_h)
        else:
            fit = 1
            dist = h
        pref_h264 = 1 if vc == "avc" else 0
        return (c_ok, fit, dist, pref_h264, int(v.get("bw") or 0))

    picked = max(variants, key=_var_score)
    video_u = picked["url"]
    audio_u = ""
    inf = picked.get("inf") or ""
    m_grp = re.search(r'AUDIO="([^"]+)"', inf)
    if m_grp:
        grp = re.escape(m_grp.group(1))
        m_media = re.search(
            rf'#EXT-X-MEDIA:[^\n]*TYPE=AUDIO[^\n]*GROUP-ID="{grp}"[^\n]*URI="([^"]+)"',
            master_text,
        )
        if m_media:
            audio_u = urllib.parse.urljoin(master_url, m_media.group(1))
    else:
        m_def = re.search(r'#EXT-X-MEDIA:[^\n]*TYPE=AUDIO[^\n]*URI="([^"]+)"', master_text)
        if m_def:
            audio_u = urllib.parse.urljoin(master_url, m_def.group(1))
    return video_u, audio_u, picked.get("codecs") or ""


def _build_hls_fmp4_track(
    track_id: str,
    media_url: str,
    ast: ManifestAST,
    client: FetchClient,
    headers: Dict[str, str],
    key_cache: KeyCache,
    is_audio_only: bool = False,
) -> PreviewTrack:
    map_ids: Dict[Tuple[str, Optional[Tuple[int, int]]], str] = {}
    init_urls_by_id: Dict[str, Tuple[str, Optional[Tuple[int, int]]]] = {}
    init_bytes_by_id: Dict[str, bytes] = {}
    init_offsets_by_id: Dict[str, float] = {}
    segs_out: List[Dict[str, Any]] = []
    acc_s = 0.0
    prev_seg_br_end = 0

    for idx, seg in enumerate(ast.segments):
        m_tag = seg.map_tag
        if m_tag and m_tag.attrs.get("URI"):
            m_uri = urllib.parse.urljoin(media_url, m_tag.attrs["URI"])
            m_br, _ = _parse_hls_byterange(m_tag.attrs.get("BYTERANGE"), 0)
        else:
            m_uri = ""
            m_br = None
        m_key = (m_uri, m_br)
        if m_key not in map_ids:
            iid = str(len(map_ids))
            map_ids[m_key] = iid
            init_urls_by_id[iid] = (m_uri, m_br)
        else:
            iid = map_ids[m_key]

        seg_u = urllib.parse.urljoin(media_url, seg.uri)
        seg_br, prev_seg_br_end = _parse_hls_byterange(seg.byterange, prev_seg_br_end)
        segs_out.append({
            "index": idx,
            "url": seg_u,
            "range": seg_br,
            "start_s": acc_s,
            "duration_s": float(seg.duration or 0.0),
            "init_id": iid,
            "key_tag": seg.key_tag,
            "sequence_number": seg.sequence_number,
            "playlist_url": media_url,
        })
        acc_s += float(seg.duration or 0.0)

    # Fetch init 0 (and probe seg 0 tfdt for ended-live offset normalization)
    codecs_map: Dict[str, str] = {}
    if "0" in init_urls_by_id and init_urls_by_id["0"][0]:
        u0, br0 = init_urls_by_id["0"]
        rh = f"bytes={br0[0]}-{br0[1]}" if br0 else None
        try:
            raw0 = fetch_bytes_range(client, u0, headers=headers, range_header=rh, timeout=10)
        except FetchError as exc:
            raise PreviewPlanError(502, "upstream_rejected", f"Failed to fetch HLS init segment: {exc}") from exc
        init0 = strip_picture(raw0)
        init_bytes_by_id["0"] = init0
        codecs_map = extract_mp4_codecs(init0)
        tracks0 = read_init_tracks(init0)
        if segs_out and tracks0:
            try:
                s0 = segs_out[0]
                if s0["range"]:
                    s0_rh = f"bytes={s0['range'][0]}-{min(s0['range'][1], s0['range'][0] + _SEG_HEAD_BYTES - 1)}"
                else:
                    s0_rh = f"bytes=0-{_SEG_HEAD_BYTES - 1}"
                s0_head = fetch_bytes_range(client, s0["url"], headers=headers, range_header=s0_rh, timeout=8)
                if s0.get("key_tag") and len(s0_head) >= 16:
                    s0_head = _decrypt_hls_bytes(s0_head[: (len(s0_head) // 16) * 16], s0, key_cache, client, headers)
                s0_head = strip_picture(s0_head)
                from ..servers.hls_stitch import _segment_tfdt
                target_htype = b"soun" if is_audio_only else b"vide"
                for tid, (ht, tscale) in tracks0.items():
                    if ht == target_htype.decode("latin-1") or len(tracks0) == 1:
                        tfdt0 = _segment_tfdt(s0_head, tid)
                        if tfdt0 is not None and tscale > 0:
                            t0_s = tfdt0 / tscale
                            if t0_s > 2.0:
                                init_offsets_by_id["0"] = -t0_s
                        break
            except Exception:
                pass

    if is_audio_only:
        c = codecs_map.get("audio") or "mp4a.40.2"
        mime = f'audio/mp4; codecs="{c}"'
    else:
        parts = [p for p in (codecs_map.get("video"), codecs_map.get("audio")) if p]
        c_str = ",".join(parts) if parts else "avc1.640028,mp4a.40.2"
        mime = f'video/mp4; codecs="{c_str}"'

    return PreviewTrack(
        track_id=track_id,
        kind="hls_fmp4",
        mime=mime,
        source_url=media_url,
        segments=segs_out,
        init_bytes_by_id=init_bytes_by_id,
        init_urls_by_id=init_urls_by_id,
        init_offsets_by_id=init_offsets_by_id,
    )


def _build_hls_ts_track(
    track_id: str,
    media_url: str,
    ast: ManifestAST,
    client: FetchClient,
    headers: Dict[str, str],
    key_cache: KeyCache,
    seg_cache: SegmentCache,
    ffmpeg_bin: str,
    is_audio_only: bool = False,
) -> PreviewTrack:
    segs_out: List[Dict[str, Any]] = []
    acc_s = 0.0
    epoch = 0
    epoch_start_s = 0.0
    epoch_first_idx = 0
    prev_seg_br_end = 0

    for idx, seg in enumerate(ast.segments):
        if idx > 0 and seg.discontinuity:
            epoch += 1
            epoch_start_s = acc_s
            epoch_first_idx = idx
        seg_u = urllib.parse.urljoin(media_url, seg.uri)
        seg_br, prev_seg_br_end = _parse_hls_byterange(seg.byterange, prev_seg_br_end)
        segs_out.append({
            "index": idx,
            "url": seg_u,
            "range": seg_br,
            "start_s": acc_s,
            "duration_s": float(seg.duration or 0.0),
            "init_id": str(epoch),
            "epoch": epoch,
            "epoch_start_s": epoch_start_s,
            "epoch_first_idx": epoch_first_idx,
            "key_tag": seg.key_tag,
            "sequence_number": seg.sequence_number,
            "playlist_url": media_url,
        })
        acc_s += float(seg.duration or 0.0)

    init_bytes_by_id: Dict[str, bytes] = {}
    init_tracks_by_id: Dict[str, Dict[int, Tuple[str, int]]] = {}
    epoch_base_pts: Dict[int, Optional[int]] = {}

    # Seed epoch 0 by transmuxing segment 0 so we know exact RFC 6381 codecs and base PTS,
    # and store segment 0's rebased fragment directly in SegmentCache.
    if segs_out:
        s0 = segs_out[0]
        rh = f"bytes={s0['range'][0]}-{s0['range'][1]}" if s0["range"] else None
        try:
            raw0 = fetch_bytes_range(client, s0["url"], headers=headers, range_header=rh, timeout=15)
            raw0 = _decrypt_hls_bytes(raw0, s0, key_cache, client, headers)
        except FetchError as exc:
            raise PreviewPlanError(502, "upstream_rejected", f"Failed to fetch HLS TS segment 0: {exc}") from exc
        raw0 = strip_picture(raw0)
        epoch_base_pts[0] = ts_earliest_pts(raw0)
        init0, frag0 = transmux_ts_segment(raw0, 0.0, ffmpeg_bin)
        if not init0 or not frag0:
            raise PreviewPlanError(502, "remux_failed", "ffmpeg could not transmux HLS MPEG-TS segment")
        init_bytes_by_id["0"] = init0
        init_tracks_by_id["0"] = read_init_tracks(init0)
        seg_cache.put(f"{track_id}:0", frag0)

    codecs_map = extract_mp4_codecs(init_bytes_by_id.get("0", b""))
    if is_audio_only:
        c = codecs_map.get("audio") or "mp4a.40.2"
        mime = f'audio/mp4; codecs="{c}"'
    else:
        parts = [p for p in (codecs_map.get("video"), codecs_map.get("audio")) if p]
        c_str = ",".join(parts) if parts else "avc1.640028,mp4a.40.2"
        mime = f'video/mp4; codecs="{c_str}"'

    # Register epoch init IDs so client knows all init_urls
    init_urls_by_id = {str(s["epoch"]): ("", None) for s in segs_out}

    return PreviewTrack(
        track_id=track_id,
        kind="hls_ts",
        mime=mime,
        source_url=media_url,
        segments=segs_out,
        init_bytes_by_id=init_bytes_by_id,
        init_urls_by_id=init_urls_by_id,
        init_offsets_by_id={iid: 0.0 for iid in init_urls_by_id},
        init_tracks_by_id=init_tracks_by_id,
        epoch_base_pts=epoch_base_pts,
    )


def _plan_hls_source(
    hls_url: str,
    playlist_text: str,
    headers: Dict[str, str],
    client: FetchClient,
    quality: str = "best",
    supported_codecs: Optional[List[str]] = None,
    yt_state: str = "",
    duration_hint: float = 0.0,
    title: str = "",
) -> PreviewSession:
    if re.search(r"#EXT-X-KEY:[^\n]*METHOD=SAMPLE-AES", playlist_text, re.I):
        raise PreviewPlanError(451, "drm", "This stream is DRM-protected (SAMPLE-AES) and can't be played.")

    ast = ManifestAST.from_string(playlist_text)
    if not ast.is_valid:
        raise PreviewPlanError(502, "upstream_rejected", "Invalid HLS playlist")

    was_master = ast.is_master
    video_url = hls_url
    audio_url = ""
    video_text = playlist_text
    if was_master:
        video_url, audio_url, _ = _pick_hls_variant_and_audio(hls_url, playlist_text, quality, supported_codecs)
        try:
            v_resp = client.fetch(video_url, headers=headers, timeout=10)
        except FetchError as exc:
            raise PreviewPlanError(502, "upstream_rejected", f"Upstream HLS variant fetch failed: {exc}") from exc
        try:
            if v_resp.status_code >= 400:
                raise PreviewPlanError(502, "upstream_rejected", f"Upstream HLS variant returned HTTP {v_resp.status_code}")
            video_text = b"".join(v_resp.iter_content(65536)).decode("utf-8", "replace")
        finally:
            v_resp.close()
        if re.search(r"#EXT-X-KEY:[^\n]*METHOD=SAMPLE-AES", video_text, re.I):
            raise PreviewPlanError(451, "drm", "This stream is DRM-protected (SAMPLE-AES) and can't be played.")
        ast = ManifestAST.from_string(video_text)

    if not ast.is_vod:
        # Unbounded live HLS stream
        ll = ("#EXT-X-PART" in video_text or "#EXT-X-PRELOAD-HINT" in video_text or "CAN-BLOCK-RELOAD" in video_text)
        return _store_session(PreviewSession(
            sid=uuid.uuid4().hex[:12],
            mode="live",
            timeline_kind="live",
            duration=0.0,
            yt_state=yt_state,
            title=title,
            quality=quality,
            headers=headers,
            client=client,
            live_url=hls_url if (was_master or audio_url) else video_url,
            live_is_hls=True,
            low_latency=ll,
        ))

    # Bounded HLS VOD (fMP4 or MPEG-TS, muxed or separate audio)
    key_cache = KeyCache()
    seg_cache = SegmentCache(max_segments=16)
    tracks: Dict[str, PreviewTrack] = {}
    dur = float(ast.total_duration() or duration_hint or 0.0)

    audio_ast = None
    if audio_url:
        try:
            a_resp = client.fetch(audio_url, headers=headers, timeout=10)
        except FetchError:
            a_resp = None
        if a_resp is not None:
            try:
                if a_resp.status_code < 400:
                    a_txt = b"".join(a_resp.iter_content(65536)).decode("utf-8", "replace")
                    if re.search(r"#EXT-X-KEY:[^\n]*METHOD=SAMPLE-AES", a_txt, re.I):
                        raise PreviewPlanError(451, "drm", "This stream is DRM-protected (SAMPLE-AES) and can't be played.")
                    cand_a = ManifestAST.from_string(a_txt)
                    if cand_a.is_valid and cand_a.segments:
                        audio_ast = cand_a
            finally:
                a_resp.close()

    if ast.is_fmp4:
        mode = "mse_hls_fmp4"
        if audio_ast is not None:
            tracks["video"] = _build_hls_fmp4_track("video", video_url, ast, client, headers, key_cache, is_audio_only=False)
            if audio_ast.is_fmp4:
                tracks["audio"] = _build_hls_fmp4_track("audio", audio_url, audio_ast, client, headers, key_cache, is_audio_only=True)
            else:
                ff = _ffmpeg_bin()
                if not ff:
                    raise PreviewPlanError(502, "ffmpeg_required", "ffmpeg is required to play MPEG-TS audio track")
                tracks["audio"] = _build_hls_ts_track("audio", audio_url, audio_ast, client, headers, key_cache, seg_cache, ff, is_audio_only=True)
        else:
            tracks["av"] = _build_hls_fmp4_track("av", video_url, ast, client, headers, key_cache, is_audio_only=False)
    else:
        ff = _ffmpeg_bin()
        if not ff:
            raise PreviewPlanError(502, "ffmpeg_required", "ffmpeg is required to preview MPEG-TS HLS VOD")
        mode = "mse_hls_ts"
        if audio_ast is not None:
            tracks["video"] = _build_hls_ts_track("video", video_url, ast, client, headers, key_cache, seg_cache, ff, is_audio_only=False)
            if audio_ast.is_fmp4:
                tracks["audio"] = _build_hls_fmp4_track("audio", audio_url, audio_ast, client, headers, key_cache, is_audio_only=True)
            else:
                tracks["audio"] = _build_hls_ts_track("audio", audio_url, audio_ast, client, headers, key_cache, seg_cache, ff, is_audio_only=True)
        else:
            tracks["av"] = _build_hls_ts_track("av", video_url, ast, client, headers, key_cache, seg_cache, ff, is_audio_only=False)

    return _store_session(PreviewSession(
        sid=uuid.uuid4().hex[:12],
        mode=mode,
        timeline_kind="vod",
        duration=dur,
        yt_state=yt_state,
        title=title,
        quality=quality,
        headers=headers,
        client=client,
        segment_cache=seg_cache,
        key_cache=key_cache,
        tracks=tracks,
    ))


def _plan_mpd_source(
    mpd_url: str,
    mpd_text: str,
    headers: Dict[str, str],
    client: FetchClient,
    quality: str = "best",
    supported_codecs: Optional[List[str]] = None,
    title: str = "",
) -> PreviewSession:
    parsed = parse_mpd_manifest(mpd_text, mpd_url, quality=quality, supported_codecs=supported_codecs)
    if not parsed.get("ok"):
        if parsed.get("drm"):
            raise PreviewPlanError(451, "drm", "This stream is DRM-protected (Widevine/PlayReady) and can't be played.")
        raise PreviewPlanError(502, "upstream_rejected", parsed.get("error") or "Invalid DASH manifest")

    if parsed.get("is_live"):
        return _store_session(PreviewSession(
            sid=uuid.uuid4().hex[:12],
            mode="live",
            timeline_kind="live",
            duration=0.0,
            title=title,
            quality=quality,
            headers=headers,
            client=client,
            live_url=mpd_url,
            live_is_hls=False,
        ))

    tracks: Dict[str, PreviewTrack] = {}
    dur = float(parsed.get("duration") or 0.0)
    for tr in parsed["tracks"]:
        tid = tr["id"]
        spec = tr["spec"]
        skind = spec["kind"]
        if skind in ("base", "file"):
            media_u = spec["media_url"]
            if skind == "file" and media_u == mpd_url:
                raise PreviewPlanError(502, "upstream_rejected", "MPD representation has no BaseURL or segment template")
            probed = probe_isobmff_dash(media_u, headers, client=client)
            if probed:
                codecs = probed["codecs"].get(tid) or tr.get("codecs") or ("mp4a.40.2" if tid == "audio" else "avc1.640028")
                tracks[tid] = PreviewTrack(
                    track_id=tid,
                    kind="dash_sidx",
                    mime=f'{tr["mime"]}; codecs="{codecs}"',
                    source_url=media_u,
                    segments=[{**s, "init_id": "0"} for s in probed["sidx"]["segments"]],
                    init_bytes_by_id={"0": probed["init_bytes"]},
                    init_offsets_by_id={"0": 0.0},
                )
                if dur <= 0:
                    dur = float(probed["sidx"]["duration_s"] or 0.0)
            elif len(parsed["tracks"]) == 1:
                return _store_session(PreviewSession(
                    sid=uuid.uuid4().hex[:12],
                    mode="progressive",
                    timeline_kind="vod",
                    duration=dur,
                    title=title,
                    quality=quality,
                    headers=headers,
                    client=client,
                    media_url=media_u,
                    media_mime=tr["mime"] or "video/mp4",
                ))
            else:
                raise PreviewPlanError(502, "upstream_rejected", f"MPD {tid} track lacks sidx index")
        else:
            init_u = spec.get("init_url") or ""
            init_r = spec.get("init_range")
            init_bytes = b""
            codecs_map: Dict[str, str] = {}
            if init_u:
                rh = f"bytes={init_r[0]}-{init_r[1]}" if init_r else None
                try:
                    init_bytes = fetch_bytes_range(client, init_u, headers=headers, range_header=rh, timeout=10)
                except FetchError as exc:
                    raise PreviewPlanError(502, "upstream_rejected", f"Failed to fetch MPD init segment: {exc}") from exc
                codecs_map = extract_mp4_codecs(init_bytes)
            codecs = tr.get("codecs") or codecs_map.get(tid) or codecs_map.get("video") or ("mp4a.40.2" if tid == "audio" else "avc1.640028")
            tracks[tid] = PreviewTrack(
                track_id=tid,
                kind="dash_segments",
                mime=f'{tr["mime"]}; codecs="{codecs}"' if "codecs=" not in tr["mime"] else tr["mime"],
                source_url=mpd_url,
                segments=[{**s, "init_id": "0"} for s in spec["segments"]],
                init_bytes_by_id={"0": init_bytes} if init_bytes else {},
                init_urls_by_id={"0": (init_u, init_r)} if init_u else {},
                init_offsets_by_id={"0": float(spec.get("timestamp_offset") or 0.0)},
            )

    return _store_session(PreviewSession(
        sid=uuid.uuid4().hex[:12],
        mode="mse_dash",
        timeline_kind="vod",
        duration=dur,
        title=title,
        quality=quality,
        headers=headers,
        client=client,
        tracks=tracks,
    ))


def _plan_progressive_from_response(
    resp: Any,
    media_url: str,
    headers: Dict[str, str],
    client: FetchClient,
    quality: str = "",
    duration_hint: float = 0.0,
    yt_state: str = "",
    title: str = "",
) -> PreviewSession:
    ct = (resp.headers.get("Content-Type") or "video/mp4").split(";")[0].strip() or "video/mp4"
    cr = resp.headers.get("Content-Range") or ""
    cl = resp.headers.get("Content-Length") or ""
    total_bytes = 0
    m_cr = re.search(r"/(\d+)$", cr)
    if m_cr:
        total_bytes = int(m_cr.group(1))
    elif cl.isdigit() and resp.status_code == 200:
        total_bytes = int(cl)

    head = b""
    try:
        for chunk in resp.iter_content(8192):
            head += chunk
            if len(head) >= 8192:
                break
    finally:
        resp.close()

    wrapped_at = 0
    if head.startswith((b"\x89PNG", b"\xff\xd8\xff", b"GIF8")):
        kind, at = media_signature(head)
        if at > 0:
            wrapped_at = at
            ct = "video/mp2t" if kind == "ts" else "video/mp4"

    return _store_session(PreviewSession(
        sid=uuid.uuid4().hex[:12],
        mode="progressive",
        timeline_kind="vod",
        duration=float(duration_hint or 0.0),
        yt_state=yt_state,
        title=title,
        quality=quality,
        headers=headers,
        client=client,
        media_url=media_url,
        media_mime=ct,
        wrapped_at=wrapped_at,
        total_bytes=max(0, total_bytes - wrapped_at) if total_bytes else 0,
    ))


def _resolve_youtube_preview(
    resolve_target: str,
    quality: str,
    headers: Dict[str, str],
    supported_codecs: Optional[List[str]],
) -> Optional[PreviewSession]:
    from ..sites.youtube import inspect_youtube
    from ..core.engine import _resolve_hls_url

    insp = inspect_youtube(resolve_target)
    if not insp:
        return None
    yts = insp["yt_state"]
    if yts == "upcoming":
        raise PreviewPlanError(425, "upcoming", "This YouTube premiere/stream is scheduled and has not started yet.")
    if yts == "live":
        ck = (resolve_target.split("#", 1)[0], quality or "best")
        sl_url = ""
        now_t = time.monotonic()
        with _YT_LIVE_LOCK:
            hit = _YT_LIVE_CACHE.get(ck)
            if hit and (now_t - hit[0]) < _YT_LIVE_TTL_S:
                sl_url = hit[1]
        if not sl_url:
            sl_url = _resolve_hls_url(resolve_target, quality or "best", headers, None)
            if sl_url:
                with _YT_LIVE_LOCK:
                    _YT_LIVE_CACHE[ck] = (now_t, sl_url)
                    while len(_YT_LIVE_CACHE) > 24:
                        _YT_LIVE_CACHE.pop(next(iter(_YT_LIVE_CACHE)))
        cand_live = sl_url or insp.get("hls_master") or ""
        if not cand_live:
            raise PreviewPlanError(502, "upstream_rejected", "Could not resolve YouTube live playlist")
        client = FetchClient(pacer=NullPacer(max_bytes=0), default_headers=headers)
        return _store_session(PreviewSession(
            sid=uuid.uuid4().hex[:12],
            mode="live",
            timeline_kind="live",
            duration=0.0,
            yt_state="live",
            title=insp.get("title") or "",
            quality=quality,
            headers=headers,
            client=client,
            live_url=cand_live,
            live_is_hls=True,
            low_latency=True,
        ))
    if yts == "ended_live" and not insp["has_direct"]:
        hm = insp.get("hls_master") or ""
        if not hm:
            return None
        client = FetchClient(pacer=NullPacer(max_bytes=0), default_headers=headers)
        try:
            resp = client.fetch(hm, headers=headers, timeout=10)
        except FetchError as exc:
            raise PreviewPlanError(502, "upstream_rejected", f"Upstream HLS master fetch failed: {exc}") from exc
        try:
            if resp.status_code >= 400:
                raise PreviewPlanError(502, "upstream_rejected", f"Upstream HLS master returned HTTP {resp.status_code}")
            txt = b"".join(resp.iter_content(65536)).decode("utf-8", "replace")
        finally:
            resp.close()
        return _plan_hls_source(
            hm,
            txt,
            headers,
            client,
            quality=quality,
            supported_codecs=supported_codecs,
            yt_state="ended_live",
            duration_hint=float(insp.get("duration") or 0.0),
            title=insp.get("title") or "",
        )
    return _build_youtube_dash_session(resolve_target, quality, headers, supported_codecs, yts, insp)


def create_preview_plan(
    url: str,
    page_url: str = "",
    quality: str = "best",
    headers: Optional[Dict[str, str]] = None,
    candidates: Optional[List[str]] = None,
    supported_codecs: Optional[List[str]] = None,
    title: str = "",
) -> PreviewSession:
    """Resolve any URL/page into an explicit, source-type-native PreviewSession."""
    raw_url = normalize_media_url((url or "").strip())
    if not raw_url or not _is_http_url(raw_url):
        raise PreviewPlanError(400, "invalid_url", "Missing or invalid http(s) url parameter")

    clean_page = normalize_media_url((page_url or "").strip())
    hdrs = _default_headers(headers, clean_page, raw_url)
    client = FetchClient(pacer=NullPacer(max_bytes=0), default_headers=hdrs)

    cand_list: List[str] = [raw_url]
    for c in candidates or []:
        cn = normalize_media_url(c) if isinstance(c, str) else ""
        if cn and _is_http_url(cn) and cn not in cand_list:
            cand_list.append(cn)

    resolve_target = clean_page if _is_http_url(clean_page) else raw_url
    is_yt_target = ("youtube.com/" in resolve_target.lower() or "youtu.be/" in resolve_target.lower()) and not re.search(
        r"\.(?:mp4|m3u8|webm|mpd)(?:\?|$)", resolve_target, re.I
    )

    last_err = "No playable sources found"
    if is_yt_target:
        try:
            yt_sess = _resolve_youtube_preview(resolve_target, quality or "best", hdrs, supported_codecs)
            if yt_sess is not None:
                return yt_sess
        except PreviewPlanError:
            raise
        except Exception as exc:
            last_err = str(exc)
            log(f"preview: YouTube resolve failed for {resolve_target[:80]}: {exc}", logging.INFO)

    # Try direct media candidates (skipping YouTube watch URLs)
    for cand in cand_list:
        clow = cand.lower()
        if ("youtube.com/" in clow or "youtu.be/" in clow) and not re.search(r"\.(?:mp4|m3u8|webm|mpd)(?:\?|$)", cand, re.I):
            continue
        rng = None if (_is_hls_url(cand) or _is_dash_url(cand)) else "bytes=0-8191"
        try:
            resp = client.fetch(cand, headers=hdrs, timeout=12.0, range_header=rng)
        except Exception as exc:
            last_err = str(exc)
            continue

        ct = (resp.headers.get("Content-Type") or "").lower()
        if resp.status_code not in (200, 206) or ("text/html" in ct and not cand.split("?")[0].lower().endswith(".html")):
            last_err = f"HTTP {resp.status_code} {ct}".strip()
            resp.close()
            continue

        if _is_hls_url(cand, ct):
            try:
                txt = b"".join(resp.iter_content(65536)).decode("utf-8", "replace")
            finally:
                resp.close()
            return _plan_hls_source(cand, txt, hdrs, client, quality=quality, supported_codecs=supported_codecs, title=title)
        if _is_dash_url(cand, ct):
            try:
                mpd_txt = b"".join(resp.iter_content(65536)).decode("utf-8", "replace")
            finally:
                resp.close()
            return _plan_mpd_source(cand, mpd_txt, hdrs, client, quality=quality, supported_codecs=supported_codecs, title=title)

        return _plan_progressive_from_response(resp, cand, hdrs, client, quality=quality, title=title)

    # Resolve page URL through ResolverRegistry
    if _is_http_url(resolve_target) and not re.search(r"\.(?:mp4|m3u8|webm|mpd)(?:\?|$)", resolve_target, re.I):
        drm_seen = False
        upcoming_seen = False
        try:
            resolved_sources = ResolverRegistry.resolve(resolve_target, hmap=hdrs, quality=quality or "best")
        except Exception as exc:
            resolved_sources = []
            last_err = str(exc)

        for src in resolved_sources or []:
            if not getattr(src, "castable", True):
                if getattr(src, "reason", "") == "drm":
                    drm_seen = True
                elif getattr(src, "reason", "") == "upcoming":
                    upcoming_seen = True
                continue
            shdrs = dict(hdrs)
            for hk, hv in (getattr(getattr(src, "auth", None), "headers", None) or {}).items():
                if hk and hv and not any(ek.lower() == hk.lower() for ek in shdrs):
                    shdrs[hk] = hv
            sclient = FetchClient(pacer=NullPacer(max_bytes=0), default_headers=shdrs)
            rends = list(getattr(src, "renditions", None) or [])
            dur = float(getattr(getattr(src, "timeline", None), "duration", 0.0) or 0.0)
            yts = (getattr(src, "extras", None) or {}).get("yt_state", "")

            if getattr(src, "is_live", False):
                live_u = getattr(src, "playing_url", "") or getattr(src, "url", "")
                if _is_http_url(live_u):
                    return _store_session(PreviewSession(
                        sid=uuid.uuid4().hex[:12],
                        mode="live",
                        timeline_kind="live",
                        duration=0.0,
                        yt_state=yts,
                        title=getattr(src, "title", "") or title,
                        quality=quality,
                        headers=shdrs,
                        client=sclient,
                        live_url=live_u,
                        live_is_hls=(src.protocol == "hls"),
                        low_latency=bool(getattr(getattr(src, "timeline", None), "low_latency", False)),
                    ))

            prog = [
                rd for rd in rends
                if getattr(rd, "url", "")
                and getattr(rd, "audio", "muxed") != "separate"
                and not getattr(rd, "audio_url", "")
                and not _is_hls_url(rd.url)
                and not _is_dash_url(rd.url)
            ]
            if prog:
                prog.sort(key=lambda rd: int(getattr(rd, "height", 0) or 0), reverse=True)
                p_u = prog[0].url
                try:
                    pr = sclient.fetch(p_u, headers=shdrs, timeout=12.0, range_header="bytes=0-8191")
                    pct = (pr.headers.get("Content-Type") or "").lower()
                    if pr.status_code in (200, 206) and "text/html" not in pct:
                        return _plan_progressive_from_response(
                            pr, p_u, shdrs, sclient, quality=quality, duration_hint=dur, yt_state=yts,
                            title=getattr(src, "title", "") or title,
                        )
                    pr.close()
                except Exception as exc:
                    last_err = str(exc)

            sep = [rd for rd in rends if getattr(rd, "url", "") and getattr(rd, "audio_url", "")]
            if sep:
                sep.sort(key=lambda rd: int(getattr(rd, "height", 0) or 0), reverse=True)
                vp = probe_isobmff_dash(sep[0].url, shdrs, client=sclient)
                ap = probe_isobmff_dash(sep[0].audio_url, shdrs, client=sclient)
                if vp and ap:
                    vc = vp["codecs"].get("video") or "avc1.640028"
                    ac = ap["codecs"].get("audio") or "mp4a.40.2"
                    v_tr = PreviewTrack(
                        track_id="video",
                        kind="dash_sidx",
                        mime=f'video/mp4; codecs="{vc}"',
                        source_url=sep[0].url,
                        segments=[{**s, "init_id": "0"} for s in vp["sidx"]["segments"]],
                        init_bytes_by_id={"0": vp["init_bytes"]},
                        init_offsets_by_id={"0": 0.0},
                    )
                    a_tr = PreviewTrack(
                        track_id="audio",
                        kind="dash_sidx",
                        mime=f'audio/mp4; codecs="{ac}"',
                        source_url=sep[0].audio_url,
                        segments=[{**s, "init_id": "0"} for s in ap["sidx"]["segments"]],
                        init_bytes_by_id={"0": ap["init_bytes"]},
                        init_offsets_by_id={"0": 0.0},
                    )
                    return _store_session(PreviewSession(
                        sid=uuid.uuid4().hex[:12],
                        mode="mse_dash",
                        timeline_kind="vod",
                        duration=dur or float(vp["sidx"]["duration_s"] or 0.0),
                        yt_state=yts,
                        title=getattr(src, "title", "") or title,
                        quality=quality,
                        headers=shdrs,
                        client=sclient,
                        tracks={"video": v_tr, "audio": a_tr},
                    ))

            picked_u = getattr(src, "url", "") or ""
            if _is_http_url(picked_u):
                try:
                    rr = sclient.fetch(picked_u, headers=shdrs, timeout=12.0, range_header=None if (_is_hls_url(picked_u) or _is_dash_url(picked_u)) else "bytes=0-8191")
                    rct = (rr.headers.get("Content-Type") or "").lower()
                    if rr.status_code in (200, 206) and "text/html" not in rct:
                        if _is_hls_url(picked_u, rct) or src.protocol == "hls":
                            txt = b"".join(rr.iter_content(65536)).decode("utf-8", "replace")
                            rr.close()
                            return _plan_hls_source(
                                picked_u, txt, shdrs, sclient, quality=quality, supported_codecs=supported_codecs,
                                yt_state=yts, duration_hint=dur, title=getattr(src, "title", "") or title,
                            )
                        if _is_dash_url(picked_u, rct) or src.protocol == "dash":
                            txt = b"".join(rr.iter_content(65536)).decode("utf-8", "replace")
                            rr.close()
                            return _plan_mpd_source(
                                picked_u, txt, shdrs, sclient, quality=quality, supported_codecs=supported_codecs,
                                title=getattr(src, "title", "") or title,
                            )
                        return _plan_progressive_from_response(
                            rr, picked_u, shdrs, sclient, quality=quality, duration_hint=dur, yt_state=yts,
                            title=getattr(src, "title", "") or title,
                        )
                    rr.close()
                except PreviewPlanError:
                    raise
                except Exception as exc:
                    last_err = str(exc)

        if drm_seen:
            raise PreviewPlanError(451, "drm", "This stream is DRM-protected and can't be played.")
        if upcoming_seen:
            raise PreviewPlanError(425, "upcoming", "This YouTube premiere/stream is scheduled and has not started yet.")

        # Scrape page HTML media fallback
        try:
            from ..utils.network import extract_page_media_sources
            discovered = extract_page_media_sources(resolve_target, default_headers=hdrs)
            for d_u in discovered:
                if d_u in cand_list:
                    continue
                try:
                    dr = client.fetch(d_u, headers=hdrs, timeout=12.0, range_header=None if _is_hls_url(d_u) else "bytes=0-8191")
                    dct = (dr.headers.get("Content-Type") or "").lower()
                    if dr.status_code in (200, 206) and "text/html" not in dct:
                        if _is_hls_url(d_u, dct):
                            txt = b"".join(dr.iter_content(65536)).decode("utf-8", "replace")
                            dr.close()
                            return _plan_hls_source(d_u, txt, hdrs, client, quality=quality, supported_codecs=supported_codecs, title=title)
                        return _plan_progressive_from_response(dr, d_u, hdrs, client, quality=quality, title=title)
                    dr.close()
                except Exception:
                    pass
        except Exception:
            pass

    raise PreviewPlanError(502, "upstream_rejected", f"Upstream rejected media request: {last_err}")


def serve_preview_media(handler: Any, sid: str) -> None:
    """Serve progressive VOD byte ranges (200/206) for a PreviewSession."""
    sess = get_preview_session(sid)
    if sess is None or sess.mode != "progressive" or not sess.media_url:
        handler._send_stream_error(404, "Preview session not found", reason="not_found")
        return

    range_hdr = handler.headers.get("Range")
    wrapped_at = sess.wrapped_at
    if wrapped_at > 0 and range_hdr:
        # Translate client unwrapped range by +wrapped_at
        m_r = re.match(r"bytes=(\d*)-(\d*)$", range_hdr.strip())
        if m_r and m_r.group(1):
            a = int(m_r.group(1)) + wrapped_at
            b = (int(m_r.group(2)) + wrapped_at) if m_r.group(2) else ""
            upstream_range = f"bytes={a}-{b}"
        else:
            upstream_range = range_hdr
    elif not range_hdr:
        upstream_range = f"bytes={wrapped_at}-{wrapped_at}" if handler.command == "HEAD" else f"bytes={wrapped_at}-"
    elif handler.command == "HEAD" and range_hdr.endswith("-"):
        prefix = range_hdr.rstrip("-")
        upstream_range = f"{prefix}-{prefix.split('=')[-1]}"
    else:
        upstream_range = range_hdr

    try:
        resp = sess.client.fetch(sess.media_url, headers=sess.headers, timeout=15.0, range_header=upstream_range)
        if resp.status_code in (403, 410) and sess.url_refresher:
            fresh = sess.url_refresher(sess.media_url)
            if fresh and fresh != sess.media_url:
                resp.close()
                sess.media_url = fresh
                resp = sess.client.fetch(sess.media_url, headers=sess.headers, timeout=15.0, range_header=upstream_range)
    except Exception as exc:
        handler._send_stream_error(502, f"Upstream fetch failed: {exc}", reason="upstream_rejected")
        return

    try:
        if resp.status_code >= 400:
            handler._send_stream_error(502, f"Upstream returned HTTP {resp.status_code}", reason="upstream_rejected")
            return

        cr = resp.headers.get("Content-Range", "")
        cr_match = re.search(r"bytes\s+(\d+)-(\d+)/(\d+)$", cr)
        if cr_match:
            c_start = max(0, int(cr_match.group(1)) - wrapped_at)
            c_end = max(c_start, int(cr_match.group(2)) - wrapped_at)
            c_tot = max(0, int(cr_match.group(3)) - wrapped_at)
            range_len = c_end - c_start + 1
            out_cr = f"bytes {c_start}-{c_end}/{c_tot}"
            total_str = str(c_tot)
        else:
            out_cr = cr
            range_len = None
            cl_raw = resp.headers.get("Content-Length", "")
            total_str = str(max(0, int(cl_raw) - wrapped_at)) if cl_raw.isdigit() else ""

        send_partial = bool(range_hdr and (resp.status_code == 206 or cr))
        skip_bytes = wrapped_at if (wrapped_at > 0 and resp.status_code == 200) else 0
        if send_partial and resp.status_code == 206:
            handler.send_response(206)
            if out_cr:
                handler.send_header("Content-Range", out_cr)
            if range_len is not None:
                handler.send_header("Content-Length", str(range_len))
            elif "Content-Length" in resp.headers:
                handler.send_header("Content-Length", resp.headers["Content-Length"])
        else:
            handler.send_response(200)
            if total_str:
                handler.send_header("Content-Length", total_str)
            elif "Content-Length" in resp.headers:
                cl_v = resp.headers["Content-Length"]
                handler.send_header("Content-Length", str(max(0, int(cl_v) - skip_bytes)) if (skip_bytes and cl_v.isdigit()) else cl_v)

        ctype = sess.media_mime or resp.headers.get("Content-Type", "video/mp4")
        handler.send_header("Content-Type", ctype)
        handler.send_header("Accept-Ranges", "none" if wrapped_at else "bytes")
        if sess.duration > 0:
            handler.send_header("X-Slc-Duration", f"{sess.duration:.3f}")
        if sess.yt_state:
            handler.send_header("X-Slc-Yt-State", sess.yt_state)
        handler._send_stream_cors()
        handler.end_headers()
        if handler.command != "HEAD":
            rem_skip = skip_bytes
            for chunk in resp.iter_content(65536):
                if rem_skip > 0:
                    if len(chunk) <= rem_skip:
                        rem_skip -= len(chunk)
                        continue
                    chunk = chunk[rem_skip:]
                    rem_skip = 0
                handler.wfile.write(chunk)
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        resp.close()


def _ensure_ts_epoch_init(sess: PreviewSession, tr: PreviewTrack, epoch: int) -> bytes:
    iid = str(epoch)
    with tr.lock:
        if iid in tr.init_bytes_by_id:
            return tr.init_bytes_by_id[iid]
    seg0 = next((s for s in tr.segments if s.get("epoch") == epoch), None)
    if seg0 is None:
        return b""
    rh = f"bytes={seg0['range'][0]}-{seg0['range'][1]}" if seg0.get("range") else None
    raw0 = fetch_bytes_range(sess.client, seg0["url"], headers=sess.headers, range_header=rh, timeout=15)
    raw0 = _decrypt_hls_bytes(raw0, seg0, sess.key_cache, sess.client, sess.headers)
    raw0 = strip_picture(raw0)
    pts0 = ts_earliest_pts(raw0)
    ff = _ffmpeg_bin()
    init0, frag0 = transmux_ts_segment(raw0, float(seg0.get("epoch_start_s") or 0.0), ff)
    if not init0 or not frag0:
        return b""
    with tr.lock:
        tr.init_bytes_by_id[iid] = init0
        tr.init_tracks_by_id[iid] = read_init_tracks(init0)
        tr.epoch_base_pts[epoch] = pts0
    sess.segment_cache.put(f"{tr.track_id}:{seg0['index']}", frag0)
    return init0


def serve_preview_init(handler: Any, sid: str, track_id: str, init_id: str = "0") -> None:
    """Serve cached or fetched fMP4 initialization segment bytes for an MSE PreviewTrack."""
    sess = get_preview_session(sid)
    if sess is None or track_id not in sess.tracks:
        handler._send_stream_error(404, "Preview track not found", reason="not_found")
        return
    tr = sess.tracks[track_id]
    data = tr.init_bytes_by_id.get(init_id)
    if data is None and tr.kind == "hls_ts" and init_id.isdigit():
        data = _ensure_ts_epoch_init(sess, tr, int(init_id))
    elif data is None and init_id in tr.init_urls_by_id:
        u, br = tr.init_urls_by_id[init_id]
        if u:
            rh = f"bytes={br[0]}-{br[1]}" if br else None
            try:
                raw = fetch_bytes_range(sess.client, u, headers=sess.headers, range_header=rh, timeout=10)
            except FetchError as exc:
                handler._send_stream_error(502, f"Init segment fetch failed: {exc}", reason="upstream_rejected")
                return
            data = strip_picture(raw)
            with tr.lock:
                tr.init_bytes_by_id[init_id] = data

    if not data:
        handler._send_stream_error(404, "Init fragment unavailable", reason="not_found")
        return

    handler.send_response(200)
    handler.send_header("Content-Type", "video/mp4")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler._send_stream_cors()
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(data)


def serve_preview_segment(handler: Any, sid: str, track_id: str, seg_idx: int) -> None:
    """Serve one MSE segment (byte-range DASH slice, fMP4 HLS seg, or PTS-rebased TS->fMP4 seg)."""
    sess = get_preview_session(sid)
    if sess is None or track_id not in sess.tracks:
        handler._send_stream_error(404, "Preview track not found", reason="not_found")
        return
    tr = sess.tracks[track_id]
    if seg_idx < 0 or seg_idx >= len(tr.segments):
        handler._send_stream_error(404, "Segment index out of range", reason="not_found")
        return

    seg = tr.segments[seg_idx]
    cache_key = f"{track_id}:{seg_idx}"
    cached = sess.segment_cache.get(cache_key)
    data = cached

    if data is None:
        try:
            if tr.kind == "dash_sidx":
                rh = f"bytes={seg['offset']}-{seg['end']}"
                try:
                    data = fetch_bytes_range(sess.client, tr.source_url, headers=sess.headers, range_header=rh, timeout=15)
                except FetchError as fe:
                    if fe.code in (403, 410) and tr.url_refresher:
                        fresh = tr.url_refresher(tr.source_url)
                        if fresh:
                            tr.source_url = fresh
                            data = fetch_bytes_range(sess.client, tr.source_url, headers=sess.headers, range_header=rh, timeout=15)
                        else:
                            raise
                    else:
                        raise
            elif tr.kind == "dash_segments":
                rh = f"bytes={seg['range'][0]}-{seg['range'][1]}" if seg.get("range") else None
                data = fetch_bytes_range(sess.client, seg["url"], headers=sess.headers, range_header=rh, timeout=15)
            elif tr.kind == "hls_fmp4":
                rh = f"bytes={seg['range'][0]}-{seg['range'][1]}" if seg.get("range") else None
                raw = fetch_bytes_range(sess.client, seg["url"], headers=sess.headers, range_header=rh, timeout=15)
                raw = _decrypt_hls_bytes(raw, seg, sess.key_cache, sess.client, sess.headers)
                data = strip_picture(raw)
            elif tr.kind == "hls_ts":
                epoch = int(seg.get("epoch") or 0)
                iid = str(epoch)
                if iid not in tr.init_bytes_by_id:
                    _ensure_ts_epoch_init(sess, tr, epoch)
                data = sess.segment_cache.get(cache_key)
                if data is None:
                    rh = f"bytes={seg['range'][0]}-{seg['range'][1]}" if seg.get("range") else None
                    raw = fetch_bytes_range(sess.client, seg["url"], headers=sess.headers, range_header=rh, timeout=15)
                    raw = _decrypt_hls_bytes(raw, seg, sess.key_cache, sess.client, sess.headers)
                    raw = strip_picture(raw)
                    base_pts = tr.epoch_base_pts.get(epoch)
                    pts_k = ts_earliest_pts(raw)
                    if seg_idx == seg.get("epoch_first_idx", 0):
                        seg_start_s = float(seg.get("epoch_start_s") or 0.0)
                    elif base_pts is not None and pts_k is not None:
                        delta_s = pts_delta_seconds(pts_k, base_pts)
                        ext_rel = float(seg["start_s"]) - float(seg.get("epoch_start_s") or 0.0)
                        if -1.0 <= delta_s <= max(60.0, sess.duration + 60.0) and abs(delta_s - ext_rel) <= max(30.0, 0.15 * max(ext_rel, 1.0)):
                            seg_start_s = float(seg.get("epoch_start_s") or 0.0) + max(0.0, delta_s)
                        else:
                            seg_start_s = float(seg["start_s"])
                    else:
                        seg_start_s = float(seg["start_s"])

                    ff = _ffmpeg_bin()
                    if not ff:
                        handler._send_stream_error(502, "ffmpeg required for MPEG-TS preview", reason="ffmpeg_required")
                        return
                    exp_tracks = tr.init_tracks_by_id.get(iid)
                    _, data = transmux_ts_segment(raw, seg_start_s, ff, expected_tracks=exp_tracks)
                    if not data:
                        handler._send_stream_error(502, "Failed to transmux TS segment", reason="remux_failed")
                        return
        except Exception as exc:
            handler._send_stream_error(502, f"Segment fetch failed: {exc}", reason="upstream_rejected")
            return

        if data:
            sess.segment_cache.put(cache_key, data)

    if not data:
        handler._send_stream_error(502, "Empty segment data", reason="upstream_rejected")
        return

    handler.send_response(200)
    handler.send_header("Content-Type", "video/mp4")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    handler._send_stream_cors()
    handler.end_headers()
    if handler.command != "HEAD":
        try:
            handler.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


def serve_preview_live(handler: Any, sid: str) -> None:
    """Serve unbounded live stream preview (mode == 'live')."""
    sess = get_preview_session(sid)
    if sess is None or sess.mode != "live" or not sess.live_url:
        handler._send_stream_error(404, "Live preview session not found", reason="not_found")
        return
    send_live_preview(handler, sess)
