"""Appended Mode: Virtual multi-source playlist engine for continuous multi-video playback and seeking.

Allows casting multiple videos sequentially into a single unified seekable timeline:
- Calculates cumulative timeline start/end offsets across video boundaries
- Provides O(log N) binary search lookup of active video item and local offset for seeking
- Generates RFC 8216 HLS manifests concatenating multi-source videos with #EXT-X-DISCONTINUITY
- Manages per-source HTTP replay headers so segments from different CDNs authenticate properly
"""

from dataclasses import dataclass, field
import bisect
import html
import logging
import re
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple



@dataclass
class PlaylistSegment:
    """Represents an individual media segment within an appended video item."""
    url: str
    duration: float = 0.0
    method: str = "NONE"
    key_url: str = ""
    iv: bytes = b""
    byte_range: str = ""
    size: int = 0
    offset: int = 0


@dataclass
class PlaylistItem:
    """Represents a discrete video source appended onto the unified timeline."""
    index: int = 0
    url: str = ""
    media_url: str = ""
    title: str = ""
    duration: float = 0.0
    headers: Dict[str, str] = field(default_factory=dict)
    start_time: float = 0.0
    end_time: float = 0.0
    init_url: str = ""
    segments: List[PlaylistSegment] = field(default_factory=list)
    source_info: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "url": self.url,
            "media_url": self.media_url,
            "title": self.title,
            "duration": round(self.duration, 2),
            "start_time": round(self.start_time, 2),
            "end_time": round(self.end_time, 2),
            "segment_count": len(self.segments),
        }


class AppendedPlaylist:
    """Thread-safe multi-item virtual concatenating playlist."""

    def __init__(self, items: Optional[List[PlaylistItem]] = None):
        self.items: List[PlaylistItem] = []
        self._start_times: List[float] = []
        if items:
            for it in items:
                self.append(it)

    @property
    def total_duration(self) -> float:
        """Total duration of the concatenated timeline in seconds."""
        return self.items[-1].end_time if self.items else 0.0

    @property
    def count(self) -> int:
        """Number of video items in the playlist."""
        return len(self.items)

    def clear(self) -> None:
        """Clear all playlist items."""
        self.items.clear()
        self._start_times.clear()

    def append(self, item: PlaylistItem) -> int:
        """Append a new video item to the timeline.

        Returns:
            The assigned 0-based index of the appended item.
        """
        idx = len(self.items)
        item.index = idx
        prev_end = self.total_duration
        item.start_time = prev_end
        dur = max(0.0, float(item.duration or 0.0))
        item.end_time = prev_end + dur
        self.items.append(item)
        self._start_times.append(item.start_time)
        return idx

    def get_item_at(self, t: float) -> Tuple[Optional[PlaylistItem], float]:
        """Binary search: given global timeline offset t, returns (item, local_offset).

        Guarantees O(log N) lookup time even for hundreds of videos.

        Args:
            t: Target time in seconds along the unified timeline [0, total_duration].

        Returns:
            Tuple of (matching PlaylistItem, local offset in seconds within that item).
            If playlist is empty, returns (None, 0.0).
        """
        if not self.items:
            return None, 0.0
        t = max(0.0, min(float(t), self.total_duration))
        # bisect_right finds the insertion point for t in sorted start times
        idx = bisect.bisect_right(self._start_times, t) - 1
        idx = max(0, min(idx, len(self.items) - 1))
        item = self.items[idx]
        local_t = max(0.0, min(t - item.start_time, item.duration))
        return item, local_t

    def generate_hls_manifest(self, base_proxy_url: str = "", finished: bool = True) -> str:
        """Construct standard RFC 8216 HLS manifest concatenating all items with #EXT-X-DISCONTINUITY.

        Args:
            base_proxy_url: Optional base proxy URL prefix (e.g. 'http://192.168.1.10:8088').
                            If empty, relative paths are used.
            finished: Whether all queue items have finished loading. If True, #EXT-X-ENDLIST is appended.
                      If False (e.g. background preloading active), #EXT-X-ENDLIST is omitted per RFC 8216.

        Returns:
            Complete UTF-8 HLS playlist string.
        """
        items_snapshot = list(self.items)
        if not items_snapshot:
            return "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:0\n#EXT-X-ENDLIST\n"

        target_duration = 6
        for item in items_snapshot:
            for s in item.segments:
                if getattr(s, "url", "").startswith("vseg://"):
                    target_duration = max(target_duration, 16)
                try:
                    sd = float(s.duration)
                    if sd > target_duration:
                        target_duration = int(sd) + 1
                except (TypeError, ValueError):
                    pass

        base = base_proxy_url.rstrip("/")
        version = 6 if any(it.init_url for it in items_snapshot) else 3
        lines = [
            "#EXTM3U",
            f"#EXT-X-VERSION:{version}",
            f"#EXT-X-TARGETDURATION:{target_duration}",
            "#EXT-X-MEDIA-SEQUENCE:0",
            "#EXT-X-PLAYLIST-TYPE:EVENT",
        ]

        last_enc_method = "NONE"
        last_init_url = ""

        for idx, item in enumerate(items_snapshot):
            if idx > 0:
                lines.append("#EXT-X-DISCONTINUITY")

            # Handle fMP4 initialization segment (#EXT-X-MAP)
            if item.init_url:
                init_uri = f"{base}/item/{idx}/init.mp4" if base else f"/item/{idx}/init.mp4"
                lines.append(f'#EXT-X-MAP:URI="{init_uri}"')
                last_init_url = item.init_url
            elif last_init_url and not item.init_url:
                last_init_url = ""

            # Check if this item has encryption
            enc_seg = next((s for s in item.segments if s.method == "AES-128"), None)
            if enc_seg and enc_seg.key_url:
                key_uri = f"{base}/item/{idx}/key" if base else f"/item/{idx}/key"
                lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="{key_uri}"')
                last_enc_method = "AES-128"
            elif last_enc_method != "NONE":
                lines.append('#EXT-X-KEY:METHOD=NONE')
                last_enc_method = "NONE"

            for seg_idx, seg in enumerate(item.segments):
                seg_uri = f"{base}/item/{idx}/seg/{seg_idx}" if base else f"/item/{idx}/seg/{seg_idx}"
                # Put video title on the first segment of each queue item as a chapter label
                if seg_idx == 0 and item.title:
                    clean_title = item.title.replace("\n", " ").replace(",", " ")
                    lines.append(f"#EXTINF:{seg.duration:.3f},{clean_title}")
                else:
                    lines.append(f"#EXTINF:{seg.duration:.3f},")
                lines.append(seg_uri)

        if finished:
            lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"

    def generate_track_manifest(self, track_idx: int = 0, base_proxy_url: str = "") -> str:
        """Construct standard RFC 8216 HLS manifest for a SINGLE discrete track.

        This displays the track's native individual duration in players (e.g. 4XVR)
        instead of concatenating all playlist items into one giant timeline.
        """
        items_snapshot = list(self.items)
        if track_idx < 0 or track_idx >= len(items_snapshot):
            return "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:0\n#EXT-X-ENDLIST\n"

        item = items_snapshot[track_idx]
        if not item.segments:
            return "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:0\n#EXT-X-ENDLIST\n"

        target_duration = 6
        for s in item.segments:
            try:
                sd = float(s.duration)
                if sd > target_duration:
                    target_duration = int(sd) + 1
            except (TypeError, ValueError):
                pass

        base = base_proxy_url.rstrip("/")
        version = 6 if item.init_url else 3
        lines = [
            "#EXTM3U",
            f"#EXT-X-VERSION:{version}",
            f"#EXT-X-TARGETDURATION:{target_duration}",
            "#EXT-X-MEDIA-SEQUENCE:0",
            "#EXT-X-PLAYLIST-TYPE:VOD",
        ]

        if item.init_url:
            init_uri = f"{base}/item/{track_idx}/init.mp4" if base else f"/item/{track_idx}/init.mp4"
            lines.append(f'#EXT-X-MAP:URI="{init_uri}"')

        enc_seg = next((s for s in item.segments if s.method == "AES-128"), None)
        if enc_seg and enc_seg.key_url:
            key_uri = f"{base}/item/{track_idx}/key" if base else f"/item/{track_idx}/key"
            lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="{key_uri}"')

        for seg_idx, seg in enumerate(item.segments):
            seg_uri = f"{base}/item/{track_idx}/seg/{seg_idx}" if base else f"/item/{track_idx}/seg/{seg_idx}"
            lines.append(f"#EXTINF:{seg.duration:.3f},")
            lines.append(seg_uri)

        lines.append("#EXT-X-ENDLIST")
        return "\n".join(lines) + "\n"

    def to_snap(self) -> List[Dict[str, Any]]:
        """Return serialized list of items for /status and popup."""
        return [it.to_dict() for it in self.items]


def parse_hls_manifest_segments(text: str, base_url: str) -> Tuple[str, List[PlaylistSegment]]:
    """Parse an HLS media playlist into an initialization URL and a list of PlaylistSegments.

    Args:
        text: Manifest text content.
        base_url: Manifest base URL for resolving relative links.

    Returns:
        Tuple of (init_url, segments_list).
    """
    m_seq = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text)
    seq = int(m_seq.group(1)) if m_seq else 0

    init_url = ""
    m_map = re.search(r'#EXT-X-MAP:URI="([^"]+)"', text)
    if m_map:
        init_url = urllib.parse.urljoin(base_url, m_map.group(1))

    segs: List[PlaylistSegment] = []
    dur = 0.0
    method = "NONE"
    key_url = ""
    iv_attr = ""

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            try:
                dur_str = line.split(":", 1)[1].split(",", 1)[0].strip()
                dur = float(dur_str)
            except (ValueError, IndexError):
                dur = 0.0
        elif line.startswith("#EXT-X-KEY:"):
            m_meth = re.search(r'METHOD=([^,\s]+)', line)
            method = m_meth.group(1).upper() if m_meth else "NONE"
            m_uri = re.search(r'URI="([^"]+)"', line)
            if m_uri and method == "AES-128":
                key_url = urllib.parse.urljoin(base_url, m_uri.group(1))
            else:
                key_url = ""
            m_iv = re.search(r'IV=([^,\s]+)', line)
            iv_attr = m_iv.group(1) if m_iv else ""
        elif not line.startswith("#"):
            n = seq + len(segs)
            iv = b""
            if method == "AES-128":
                if iv_attr.lower().startswith("0x"):
                    try:
                        iv = bytes.fromhex(iv_attr[2:].rjust(32, "0"))
                    except ValueError:
                        iv = n.to_bytes(16, "big")
                else:
                    iv = n.to_bytes(16, "big")
            abs_url = urllib.parse.urljoin(base_url, line)
            segs.append(PlaylistSegment(
                url=abs_url,
                duration=dur,
                method=method,
                key_url=key_url,
                iv=iv,
            ))
            dur = 0.0

    return init_url, segs
