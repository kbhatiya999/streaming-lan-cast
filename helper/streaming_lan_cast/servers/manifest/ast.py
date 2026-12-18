"""Abstract Syntax Tree and typed parser for HLS M3U8 playlists."""

from dataclasses import dataclass, field
import re
from typing import Any, Dict, List, Optional


@dataclass(slots=True)
class HlsTag:
    """Represents a single HLS directive tag (#EXT...)."""
    name: str
    raw: str
    value: str = ""
    attrs: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def parse_line(cls, line: str) -> "HlsTag":
        clean = line.strip()
        if not clean.startswith("#EXT"):
            return cls(name="COMMENT", raw=clean, value=clean)

        tag_part = clean[1:].split(":", 1)
        name = tag_part[0]
        value = tag_part[1] if len(tag_part) > 1 else ""

        attrs = {}
        if ":" in clean:
            # Parse key=value or key="value" attributes
            for match in re.finditer(r'([A-Z0-9-]+)=(?:"([^"]*)"|([^,]*))', value):
                k = match.group(1)
                v = match.group(2) if match.group(2) is not None else match.group(3)
                attrs[k] = v.strip() if v else ""

        return cls(name=name, raw=clean, value=value, attrs=attrs)


@dataclass(slots=True)
class HlsSegment:
    """Represents a media segment in an HLS media playlist."""
    uri: str
    duration: float = 0.0
    title: str = ""
    byterange: Optional[str] = None
    key_tag: Optional[HlsTag] = None
    map_tag: Optional[HlsTag] = None
    discontinuity: bool = False
    sequence_number: int = 0


@dataclass(slots=True)
class HlsVariant:
    """Represents a stream rendition in an HLS master playlist."""
    uri: str
    bandwidth: int = 0
    height: int = 0
    fps: int = 0
    codecs: str = ""
    vcodec: str = ""
    quality: str = ""
    raw_inf: str = ""


class ManifestAST:
    """Object-oriented Abstract Syntax Tree of an HLS M3U8 manifest."""

    def __init__(
        self,
        raw_text: str = "",
        tags: Optional[List[HlsTag]] = None,
        segments: Optional[List[HlsSegment]] = None,
        variants: Optional[List[HlsVariant]] = None,
        is_master: bool = False,
        is_vod: bool = False,
        target_duration: float = 0.0,
        media_sequence: int = 0,
        is_valid: bool = True,
    ) -> None:
        self.raw_text = raw_text
        self.tags = tags or []
        self.segments = segments or []
        self.variants = variants or []
        self.is_master = is_master
        self.is_vod = is_vod
        self.target_duration = target_duration
        self.media_sequence = media_sequence
        self.is_valid = is_valid

    @property
    def is_fmp4(self) -> bool:
        """True if the manifest declares fragmented MP4 initialization fragment (#EXT-X-MAP)."""
        return any(t.name == "EXT-X-MAP" for t in self.tags)

    @property
    def init_map_uri(self) -> Optional[str]:
        """Returns the initialization segment URI from #EXT-X-MAP, or None."""
        for t in self.tags:
            if t.name == "EXT-X-MAP":
                return t.attrs.get("URI")
        return None

    @classmethod
    def from_string(cls, text: str) -> "ManifestAST":
        """Parse raw M3U8 text into a ManifestAST."""
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if not lines:
            return cls(raw_text=text, is_valid=False)

        # An HLS playlist must begin with the #EXTM3U magic line.
        # Guard against HTML responses (Cloudflare captcha, login redirects, error pages).
        is_valid = any(ln.startswith("#EXTM3U") for ln in lines[:3])
        if not is_valid:
            return cls(raw_text=text, is_valid=False)

        tags: List[HlsTag] = []
        segments: List[HlsSegment] = []
        variants: List[HlsVariant] = []

        is_master = False
        is_vod = "#EXT-X-ENDLIST" in text or "#EXT-X-PLAYLIST-TYPE:VOD" in text
        target_duration = 0.0
        media_sequence = 0

        cur_dur = 0.0
        cur_title = ""
        cur_byterange = None
        cur_key = None
        cur_map = None
        cur_discont = False
        seq_counter = 0

        i = 0
        n = len(lines)
        while i < n:
            ln = lines[i]
            if ln.startswith("#EXT"):
                tag = HlsTag.parse_line(ln)
                tags.append(tag)

                if tag.name == "EXT-X-TARGETDURATION":
                    try:
                        target_duration = float(tag.value)
                    except ValueError:
                        pass
                elif tag.name == "EXT-X-MEDIA-SEQUENCE":
                    try:
                        media_sequence = int(tag.value)
                        seq_counter = media_sequence
                    except ValueError:
                        pass
                elif tag.name == "EXT-X-KEY":
                    cur_key = tag
                elif tag.name == "EXT-X-MAP":
                    cur_map = tag
                elif tag.name == "EXT-X-BYTERANGE":
                    cur_byterange = tag.value
                elif tag.name == "EXT-X-DISCONTINUITY":
                    cur_discont = True
                elif tag.name == "EXTINF":
                    m = re.match(r"^([\d.]+)(?:,(.*))?$", tag.value)
                    if m:
                        try:
                            cur_dur = float(m.group(1))
                        except ValueError:
                            cur_dur = target_duration or 0.0
                        cur_title = m.group(2) or ""
                    else:
                        cur_dur = target_duration or 0.0
                elif tag.name == "EXT-X-STREAM-INF":
                    is_master = True
                    # Next non-# line is the variant URI
                    variant_uri = ""
                    j = i + 1
                    while j < n and lines[j].startswith("#"):
                        j += 1
                    if j < n:
                        variant_uri = lines[j]

                    bw = 0
                    try:
                        bw = int(tag.attrs.get("BANDWIDTH", 0) or 0)
                    except (ValueError, TypeError):
                        bw = 0
                    res = tag.attrs.get("RESOLUTION", "")
                    hgt = 0
                    if res and "x" in res:
                        try:
                            hgt = int(res.split("x")[1])
                        except (ValueError, TypeError):
                            hgt = 0
                    fps_val = tag.attrs.get("FRAME-RATE", "")
                    fps = 0
                    if fps_val:
                        try:
                            fps = int(round(float(fps_val)))
                        except (ValueError, TypeError):
                            fps = 0
                    codecs = tag.attrs.get("CODECS", "")

                    from .variants import codec_family
                    variants.append(
                        HlsVariant(
                            uri=variant_uri,
                            bandwidth=bw,
                            height=hgt,
                            fps=fps,
                            codecs=codecs,
                            vcodec=codec_family(codecs),
                            quality=f"{hgt}p" + (str(fps) if fps > 30 else ""),
                            raw_inf=ln,
                        )
                    )
            elif not ln.startswith("#"):
                # Media segment URI
                if not is_master:
                    segments.append(
                        HlsSegment(
                            uri=ln,
                            duration=cur_dur,
                            title=cur_title,
                            byterange=cur_byterange,
                            key_tag=cur_key,
                            map_tag=cur_map,
                            discontinuity=cur_discont,
                            sequence_number=seq_counter,
                        )
                    )
                    seq_counter += 1
                    cur_dur = 0.0
                    cur_title = ""
                    cur_byterange = None
                    cur_discont = False
            i += 1

        return cls(
            raw_text=text,
            tags=tags,
            segments=segments,
            variants=variants,
            is_master=is_master,
            is_vod=is_vod,
            target_duration=target_duration,
            media_sequence=media_sequence,
        )

    def total_duration(self) -> float:
        """Sum of segment durations for VOD manifests."""
        return sum(seg.duration for seg in self.segments)

    def serialize(self) -> str:
        """Render the AST back to standard M3U8 string."""
        if not self.is_valid:
            return self.raw_text
        if not self.tags and not self.segments and not self.variants:
            return self.raw_text

        out = []
        if self.is_master:
            var_map = {v.raw_inf: v.uri for v in self.variants}
            for tag in self.tags:
                out.append(tag.raw)
                if tag.name == "EXT-X-STREAM-INF" and tag.raw in var_map:
                    out.append(var_map[tag.raw])
        else:
            seg_idx = 0
            for tag in self.tags:
                out.append(tag.raw)
                if tag.name == "EXTINF" and seg_idx < len(self.segments):
                    out.append(self.segments[seg_idx].uri)
                    seg_idx += 1

        res = "\n".join(out)
        return res if res.endswith("\n") else res + "\n"
