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
    ) -> None:
        self.raw_text = raw_text
        self.tags = tags or []
        self.segments = segments or []
        self.variants = variants or []
        self.is_master = is_master
        self.is_vod = is_vod
        self.target_duration = target_duration
        self.media_sequence = media_sequence

    @classmethod
    def from_string(cls, text: str) -> "ManifestAST":
        """Parse raw M3U8 text into a ManifestAST."""
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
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
                            cur_dur = 0.0
                        cur_title = m.group(2) or ""
                elif tag.name == "EXT-X-STREAM-INF":
                    is_master = True
                    # Next non-# line is the variant URI
                    variant_uri = ""
                    j = i + 1
                    while j < n and lines[j].startswith("#"):
                        j += 1
                    if j < n:
                        variant_uri = lines[j]

                    bw = int(tag.attrs.get("BANDWIDTH", 0) or 0)
                    res = tag.attrs.get("RESOLUTION", "")
                    hgt = 0
                    if res and "x" in res:
                        try:
                            hgt = int(res.split("x")[1])
                        except ValueError:
                            pass
                    fps_val = tag.attrs.get("FRAME-RATE", "")
                    fps = int(round(float(fps_val))) if fps_val else 0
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
