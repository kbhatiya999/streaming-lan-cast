"""The delivery strategy contract.

A strategy serves one kind of Source to the receiver. It declares, next to its own serving code:
- accepts(src, caps): whether it can serve this Source on this device, and why not;
- provides(src): what the session gets from it (seek: vod | window | none);
- params: the parameters it actually reads (the popup's controls come from these, nothing else).

The selector (strategies/__init__.py) and the popup's options (/options) both call accepts(), so what
the popup says applies is what the cast does.
"""

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from ..core.session import MediaSession
from ..core.source import Rendition, Source


@dataclass
class ParamSpec:
    id: str
    type: str                        # "enum" | "bool"
    default: Any
    label: str
    values: List[Any] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = {"id": self.id, "type": self.type, "default": self.default, "label": self.label}
        if self.values:
            d["values"] = list(self.values)
        return d


@dataclass
class Provides:
    seek: str = "none"               # "vod" (its own timeline) | "window" (a live window) | "none"
    quality_switch: str = "recast"   # how a quality change happens: a re-cast from the same Source


@dataclass
class StrategyContext:
    """Everything a strategy needs to start: the request (args, device, LAN address), the Source and the
    target URL chosen from it, and the strategy's parameters."""
    args: Any
    ip: str
    caps: Any
    tv: str
    hmap: Dict[str, str]
    cleanups: list
    src: Source
    target: str
    title: str
    quality: str = "best"
    rendition: Optional[Rendition] = None
    params: Dict[str, Any] = field(default_factory=dict)
    extras: Dict[str, Any] = field(default_factory=dict)   # site data a strategy may use (dvr urls, yt formats)
    clock: Any = None
    pacer: Any = None

    def __post_init__(self):
        if self.pacer is None:
            from ..core.pacer import NullPacer, Pacer, PlaybackClock
            if self.is_cast:
                # A real cast must be paced, and the null pacer's 1 MB cap would cut it off mid-stream.
                # The orchestrator always passes one; reaching here is a wiring bug, so say so loudly.
                from ..utils import log
                log("strategies: a cast context arrived without a pacer; pacing it with its own clock "
                    "(wiring bug: pass the session's pacer)", logging.ERROR)
                if self.clock is None:
                    self.clock = PlaybackClock()
                self.pacer = Pacer(self.clock)
            else:
                self.pacer = NullPacer()

    @property
    def is_cast(self) -> bool:
        return bool(getattr(self.args, "cast", False))


class Strategy:
    id: str = ""
    label: str = ""
    observability: str = "FULL"      # FULL: we see every request | BLIND: the renderer fetches the CDN itself
    requests: str = "player"         # "player" | "reads-ahead" | "measures" | "downloads" | "outside-vpn"
    auto: bool = True                # False: only when pinned (never picked automatically)
    params: List[ParamSpec] = []

    def requests_for(self, src: Optional[Source]) -> str:
        return self.requests

    def accepts(self, src: Optional[Source], caps) -> Tuple[bool, str]:
        raise NotImplementedError

    def provides(self, src: Optional[Source]) -> Provides:
        return Provides(seek="vod" if (src is not None and src.is_vod) else "none")

    def start(self, ctx: StrategyContext) -> Optional[MediaSession]:
        raise NotImplementedError

    def param(self, ctx: StrategyContext, pid: str):
        """A parameter's value: what the user tuned (when it's one of the declared values), else the default."""
        spec = next((p for p in self.params if p.id == pid), None)
        if spec is None:
            raise KeyError(pid)
        pdict = ctx.params
        if isinstance(pdict, str):
            try:
                import json
                pdict = json.loads(pdict)
            except Exception:
                pdict = {}
        if not isinstance(pdict, dict):
            pdict = {}
        v = pdict.get(pid, spec.default)
        if spec.type == "bool":
            return v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
        if spec.values:
            v_str = str(v)
            for val in spec.values:
                if str(val) == v_str:
                    return val
            return spec.default
        return v
