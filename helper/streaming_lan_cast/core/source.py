"""Media source model for streaming-lan-cast.

One flat Source describes a presentation, whatever its protocol: how it is addressed (protocol + url),
its timeline (VOD, or live with how far back it can seek), what is needed to fetch it (auth), and its
renditions (the quality ladder; a plain file is one rendition). Properties that cut across protocols
(container, codecs, audio layout) live on each Rendition, so a strategy or the quality choice can ask
"is there an fMP4 rendition this device decodes" without caring whether it came from HLS, DASH or a file.

Sites produce Sources (resolvers/), media/probe.py builds them from URLs, and strategies consume them.
Codec names are the families device profiles use: video avc/hevc/av1/vp9, audio aac/opus/eac3/mp3.
"""

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from .codecs import codec_label

PROTOCOLS = ("hls", "dash", "file", "pipe", "screen")


@dataclass
class Rendition:
    """One playable quality of a Source: a media playlist, a DASH representation pair, or a file."""
    url: str = ""
    height: int = 0
    fps: float = 0.0
    bandwidth: int = 0
    vcodec: str = ""                 # "avc" | "hevc" | "av1" | "vp9" | "" (unknown)
    acodec: str = ""                 # "aac" | "opus" | "eac3" | "mp3" | "" (unknown)
    container: str = ""              # "ts" | "fmp4" | "mp4" | "webm" | "" (unknown)
    audio: str = "muxed"             # "muxed" | "separate" (audio in its own rendition/file: audio_url)
    audio_url: str = ""
    index_ranges: Dict[str, str] = field(default_factory=dict)   # DASH byte ranges, e.g. {"video": "0-740"}
    faststart: bool = True           # file: moov before mdat (a moov-at-end mp4 can't start on Cast)
    hdr: bool = False                # HDR video (heavier to render; picked after SDR at the same quality)
    id: str = ""                     # stable pick key: "720p", "720p60", "itag:136"

    @property
    def quality(self) -> str:
        """The label quality pickers use: '720p', with the frame rate when above 30 ('1080p60')."""
        if not self.height:
            return self.id or "?"
        return f"{self.height}p" + (str(int(round(self.fps))) if self.fps > 30 else "")

    @property
    def label(self) -> str:
        """Human label for the popup: '720p60 AV1 fMP4'."""
        parts = [self.quality]
        if self.vcodec:
            parts.append(codec_label(self.vcodec))
        if self.container:
            parts.append({"fmp4": "fMP4"}.get(self.container, self.container.upper()))
        return " ".join(parts)


@dataclass
class Timeline:
    """Where a Source sits in time, which is what decides seeking."""
    kind: str = "vod"                # "vod" | "live" | "event" | "unknown" (couldn't read the media playlist)
    duration: float = 0.0            # seconds, VOD only (0 = unknown)
    window_s: float = 0.0            # live/event: how far back from the edge it can seek (0 = edge only)
    low_latency: bool = False        # LL-HLS parts, or a source suited to riding close to the edge

    @property
    def is_live(self) -> bool:
        return self.kind in ("live", "event")


@dataclass
class Auth:
    """What fetching a Source needs from us."""
    headers: Dict[str, str] = field(default_factory=dict)   # Referer, Origin, Cookie, User-Agent to replay
    ip_bound: bool = False           # the URL is signed for this machine's IP (ip= in a signed query)
    expires_at: Optional[float] = None
    encryption: str = ""             # "" | "aes-128" | "drm"


_UNSERIALIZABLE = object()


def _json_safe(val: Any) -> Any:
    """Recursively keep only JSON-serializable primitives/containers, dropping callables/objects."""
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, dict):
        out: Dict[str, Any] = {}
        for k, v in val.items():
            if callable(v):
                continue
            sv = _json_safe(v)
            if sv is not _UNSERIALIZABLE:
                out[str(k)] = sv
        return out
    if isinstance(val, (list, tuple)):
        out_l: List[Any] = []
        for x in val:
            if callable(x):
                continue
            sx = _json_safe(x)
            if sx is not _UNSERIALIZABLE:
                out_l.append(sx)
        return out_l
    return _UNSERIALIZABLE


@dataclass
class Source:
    """One presentation of the media, as found by a resolver or the probe."""
    protocol: str = "hls"            # "hls" | "dash" | "file" | "pipe"
    url: str = ""                    # master playlist / MPD / file / page (pipe)
    renditions: List[Rendition] = field(default_factory=list)   # highest first
    timeline: Timeline = field(default_factory=Timeline)
    auth: Auth = field(default_factory=Auth)
    resolver: str = "generic"
    title: str = ""
    alternates: List["Source"] = field(default_factory=list)    # other ways to the same media, best first
    dvr_urls: List[str] = field(default_factory=list)           # recordings covering a live stream's past
    pipe_cmd: List[str] = field(default_factory=list)           # protocol == "pipe": the producing command
    castable: bool = True
    reason: str = ""                 # why not castable: "drm" | "obfuscated" | "unplayable"
    # media URL the page's own player was riding (a live chunklist): cast this one when it differs from
    # the master's variant URL, which can lack params the host requires
    playing_url: str = ""
    # site hooks, rebuilt by the worker from `resolver` (not serialised)
    refresh: Optional[Callable[[], Optional["Source"]]] = field(default=None, repr=False, compare=False)
    downloader: Optional[Callable[[str], Any]] = field(default=None, repr=False, compare=False)
    extras: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def is_live(self) -> bool:
        return self.timeline.is_live

    @property
    def is_vod(self) -> bool:
        # an unknown timeline (media playlist unreadable) is neither: never offered as seekable
        return self.timeline.kind == "vod"

    @property
    def is_master(self) -> bool:
        """True when the Source lists more than one rendition to choose from."""
        return len(self.renditions) > 1

    @property
    def container(self) -> str:
        """The renditions' common container, or '' when unknown or mixed."""
        kinds = {r.container for r in self.renditions if r.container}
        return kinds.pop() if len(kinds) == 1 else ""

    @property
    def vcodecs(self) -> set:
        """Every video codec family the renditions offer (empty = unknown)."""
        return {r.vcodec for r in self.renditions if r.vcodec}

    @property
    def separate_audio(self) -> bool:
        return any(r.audio == "separate" for r in self.renditions)

    def to_dict(self) -> Dict[str, Any]:
        """JSON-safe form (hooks dropped), for the daemon -> worker handoff and the log."""
        d: Dict[str, Any] = {
            "protocol": self.protocol, "url": self.url, "resolver": self.resolver, "title": self.title,
            "renditions": [r.__dict__.copy() for r in self.renditions],
            "timeline": self.timeline.__dict__.copy(), "auth": self.auth.__dict__.copy(),
            "alternates": [a.to_dict() for a in self.alternates], "dvr_urls": list(self.dvr_urls),
            "pipe_cmd": list(self.pipe_cmd), "castable": self.castable, "reason": self.reason,
            "playing_url": self.playing_url,
        }
        if self.extras:
            safe_ex = _json_safe(self.extras)
            if isinstance(safe_ex, dict) and safe_ex:
                d["extras"] = safe_ex
        return d

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Source":
        raw_ex = d.get("extras")
        return cls(
            protocol=d.get("protocol", "hls"), url=d.get("url", ""), resolver=d.get("resolver", "generic"),
            title=d.get("title", ""),
            renditions=[Rendition(**r) for r in d.get("renditions", [])],
            timeline=Timeline(**d.get("timeline", {})), auth=Auth(**d.get("auth", {})),
            alternates=[cls.from_dict(a) for a in d.get("alternates", [])],
            dvr_urls=list(d.get("dvr_urls", [])), pipe_cmd=list(d.get("pipe_cmd", [])),
            castable=d.get("castable", True), reason=d.get("reason", ""),
            playing_url=d.get("playing_url", ""),
            extras=dict(raw_ex) if isinstance(raw_ex, dict) else {},
        )

    def describe(self) -> str:
        """One log line: 'hls vod master 7 renditions [av1] fMP4 auth=headers'."""
        bits = [self.protocol, self.timeline.kind]
        if self.timeline.low_latency:
            bits.append("LL")
        if self.timeline.window_s:
            bits.append(f"window={int(self.timeline.window_s)}s")
        bits.append(f"{len(self.renditions)} rendition{'s' if len(self.renditions) != 1 else ''}")
        if self.renditions:
            bits.append("(" + ", ".join(r.quality for r in self.renditions[:8]) + ")")
        if self.vcodecs:
            bits.append("[" + "/".join(sorted(self.vcodecs)) + "]")
        if self.container:
            bits.append(self.container)
        if self.separate_audio:
            bits.append("separate-audio")
        if self.auth.headers:
            bits.append("auth=" + ",".join(sorted(self.auth.headers)))
        if self.auth.ip_bound:
            bits.append("ip-bound")
        if self.auth.encryption:
            bits.append("enc=" + self.auth.encryption)
        if not self.castable:
            bits.append("NOT CASTABLE:" + self.reason)
        return " ".join(bits)
