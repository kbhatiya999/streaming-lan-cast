"""Thread-safe active session and state manager for streaming-lan-cast control daemon."""

import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..config import (
    _CAST_SNAP_FIELDS,
    PIDFILE,
)
from ..core.enums import SourceKind, TransportProtocol, TransportState
from ..core.models import ActionResponse, CastSessionState
from ..core.playlist import AppendedPlaylist, PlaylistItem
from ..drivers.player import BaseRemotePlayer, NullPlayer
from ..utils import (
    clear_cast_state,
    kill_previous_proxy,
    load_cast_state,
    proxy_alive,
    save_cast_state,
)


class CastStateManager:
    """Thread-safe active session coordinator for the control daemon."""

    def __init__(self):
        self._lock = threading.Lock()
        self.state = CastSessionState()
        self.playlist = AppendedPlaylist()
        self.active_player: BaseRemotePlayer = NullPlayer()
        self.last_error: Optional[ActionResponse] = None
        self.grace_until: float = 0.0
        self.stopping_until: float = 0.0
        self.epoch: int = 0
        self.rec_cache: Dict[str, Tuple[str, float]] = {}
        self.rec_by_page: Dict[str, str] = {}
        self.dvr_urls: List[str] = []
        self.dvr_told: bool = False

    def is_stopping(self) -> bool:
        """Returns True if a clean Stop operation is currently in flight."""
        return time.time() < self.stopping_until

    def is_alive(self) -> bool:
        """Returns True if the proxy process is running or within grace period."""
        return proxy_alive() or time.time() < self.grace_until

    def start_stopping(self, duration: float = 4.0) -> None:
        """Mark that a clean stop is in progress to prevent transient error reports."""
        with self._lock:
            self.stopping_until = time.time() + duration

    def set_grace(self, duration: float = 15.0) -> None:
        """Extend grace period so transient proxy restarts do not drop active state."""
        with self._lock:
            self.grace_until = time.time() + duration

    def bump_epoch(self) -> int:
        """Increment session epoch so stale background title workers know they are outdated."""
        with self._lock:
            self.epoch += 1
            return self.epoch

    def get_epoch(self) -> int:
        with self._lock:
            return self.epoch

    def get_snap(self) -> Tuple[bool, Dict[str, Any]]:
        """Returns (alive, snapshot_dict) adhering to _CAST_SNAP_FIELDS contract."""
        with self._lock:
            now = time.time()
            if now < self.stopping_until:
                # A clean Stop is in progress: report idle
                return False, {k: "" for k in _CAST_SNAP_FIELDS}

            alive = self.is_alive()
            # Orphan reconcile: a live proxy with no recorded target
            if alive and not self.state.url and now >= self.grace_until:
                kill_previous_proxy()
                try:
                    os.remove(PIDFILE)
                except OSError:
                    pass
                alive = False

            if not alive:
                self.state.reset()
                clear_cast_state()

            self.state.alive = alive
            return alive, self.state.to_snap()

    def update_session(
        self,
        url: str,
        device: str = "",
        name: str = "",
        title: str = "",
        quality: str = "best",
        kind: TransportProtocol = TransportProtocol.DLNA,
        media_url: str = "",
        cast_uuid: Optional[str] = None,
        cast_port: int = 8009,
        cast_model: str = "",
        cast_name: str = "",
        headers: Optional[Dict[str, str]] = None,
        strategy: str = "",
        duration: float = 0.0,
        grace: float = 15.0,
    ) -> None:
        """Update active session attributes and persist."""
        with self._lock:
            self.state.url = url
            self.state.device = device
            self.state.name = name
            self.state.title = title or url
            self.state.quality = quality
            self.state.kind = kind
            self.state.media_url = media_url
            self.state.cast_uuid = cast_uuid
            self.state.cast_port = cast_port
            self.state.cast_model = cast_model
            self.state.cast_name = cast_name
            self.state.headers = dict(headers or {})
            self.state.strategy = strategy
            self.state.alive = True
            self.state.start_time = time.time()
            if grace > 0:
                self.grace_until = time.time() + grace

            self.playlist = AppendedPlaylist()
            item0 = PlaylistItem(
                index=0,
                url=url,
                media_url=media_url or url,
                title=title or url,
                duration=max(0.0, float(duration or 0.0)),
                headers=dict(headers or {}),
            )
            self.playlist.append(item0)
            self.state.duration = self.playlist.total_duration
            self.state.playlist_count = self.playlist.count
            self.state.playlist = self.playlist.to_snap()
            save_cast_state(self.state.to_dict())

    def _get_track_target(self, idx: int) -> Tuple[str, str, Optional[str]]:
        import urllib.parse
        from ..core.session_record import read_session
        from ..drivers.dlna import didl, didl_hls, didl_vod
        if not self.playlist.items or idx >= len(self.playlist.items):
            return "", "", None
        cur_item = self.playlist.items[idx]
        title = cur_item.title or f"Track {idx + 1}"
        sess = read_session() or {}
        local_url = sess.get("local_url", "")
        strat = sess.get("strategy", "")
        is_mp4 = local_url.endswith(".mp4") or strat in ("seekable-file", "stitched-mp4")
        if local_url:
            p_split = urllib.parse.urlsplit(local_url)
            base_proxy = f"{p_split.scheme}://{p_split.netloc}"
            if is_mp4:
                url = f"{base_proxy}/track/{idx}/video.mp4"
                meta = didl_vod(url, title, "video/mp4")
            else:
                url = f"{base_proxy}/track/{idx}/live.m3u8"
                meta = didl_hls(url, title)
        else:
            url = cur_item.media_url or cur_item.url
            if url and (".mp4" in url or is_mp4):
                meta = didl_vod(url, title, "video/mp4")
            elif url and ".m3u8" in url:
                meta = didl_hls(url, title)
            else:
                meta = didl(url, title)
        return url, title, meta

    def append_item(self, item: PlaylistItem) -> int:
        """Append an item to the active session playlist."""
        with self._lock:
            idx = self.playlist.append(item)
            self.state.duration = self.playlist.total_duration
            self.state.playlist_count = self.playlist.count
            self.state.playlist = self.playlist.to_snap()
            if idx > 0:
                first_title = self.playlist.items[0].title or "Video"
                self.state.title = f"{first_title} (+{idx} more)"
            # If this newly appended item is immediately next after the active track, stage it (playlist mode only)!
            if self.state.queue_mode != "append" and idx == self.state.current_track + 1 and self.active_player:
                try:
                    u, t, m = self._get_track_target(idx)
                    self.active_player.set_next(u, t, meta=m)
                except Exception as e:
                    pass
            save_cast_state(self.state.to_dict())
            return idx

    def next_track(self) -> ActionResponse:
        """Advance to next track in playlist."""
        with self._lock:
            if not self.playlist.items or self.state.current_track >= len(self.playlist.items) - 1:
                return ActionResponse(ok=False, reason="AT_END_OF_PLAYLIST", error_detail="Already at the last track")
            self.state.current_track += 1
            self.state.duration = self.playlist.items[self.state.current_track].duration
            cur_url, cur_title, cur_meta = self._get_track_target(self.state.current_track)
            self.state.current_track_title = cur_title

            resp = ActionResponse(ok=False)
            if self.active_player:
                from ..drivers.player import DlnaPlayer, CastPlayer
                if isinstance(self.active_player, DlnaPlayer):
                    from ..drivers.dlna import set_and_play
                    try:
                        set_and_play(self.active_player.driver.control_url, cur_url, cur_title, meta=cur_meta)
                        resp = ActionResponse(ok=True)
                    except Exception as e:
                        resp = ActionResponse(ok=False, error_detail=str(e))
                elif isinstance(self.active_player, CastPlayer):
                    try:
                        content_type = "video/mp4" if ".mp4" in cur_url else "application/vnd.apple.mpegurl"
                        self.active_player.driver.mc.play_media(cur_url, content_type=content_type, title=cur_title)
                        resp = ActionResponse(ok=True)
                    except Exception as e:
                        resp = ActionResponse(ok=False, error_detail=str(e))
                else:
                    resp = self.active_player.next_track()
            else:
                resp = ActionResponse(ok=True)

            # Stage the track after this one if available
            if self.active_player and self.state.current_track + 1 < len(self.playlist.items):
                nxt_url, nxt_title, nxt_meta = self._get_track_target(self.state.current_track + 1)
                try:
                    self.active_player.set_next(nxt_url, nxt_title, meta=nxt_meta)
                except Exception:
                    pass
            save_cast_state(self.state.to_dict())
            return resp

    def prev_track(self) -> ActionResponse:
        """Go back to previous track in playlist."""
        with self._lock:
            if not self.playlist.items or self.state.current_track <= 0:
                return ActionResponse(ok=False, reason="AT_START_OF_PLAYLIST", error_detail="Already at the first track")
            self.state.current_track -= 1
            self.state.duration = self.playlist.items[self.state.current_track].duration
            cur_url, cur_title, cur_meta = self._get_track_target(self.state.current_track)
            self.state.current_track_title = cur_title

            resp = ActionResponse(ok=False)
            if self.active_player:
                from ..drivers.player import DlnaPlayer, CastPlayer
                if isinstance(self.active_player, DlnaPlayer):
                    from ..drivers.dlna import set_and_play
                    try:
                        set_and_play(self.active_player.driver.control_url, cur_url, cur_title, meta=cur_meta)
                        resp = ActionResponse(ok=True)
                    except Exception as e:
                        resp = ActionResponse(ok=False, error_detail=str(e))
                elif isinstance(self.active_player, CastPlayer):
                    try:
                        content_type = "video/mp4" if ".mp4" in cur_url else "application/vnd.apple.mpegurl"
                        self.active_player.driver.mc.play_media(cur_url, content_type=content_type, title=cur_title)
                        resp = ActionResponse(ok=True)
                    except Exception as e:
                        resp = ActionResponse(ok=False, error_detail=str(e))
                else:
                    resp = self.active_player.prev_track()
            else:
                resp = ActionResponse(ok=True)

            # Stage the track after this one if available
            if self.active_player and self.state.current_track + 1 < len(self.playlist.items):
                nxt_url, nxt_title, nxt_meta = self._get_track_target(self.state.current_track + 1)
                try:
                    self.active_player.set_next(nxt_url, nxt_title, meta=nxt_meta)
                except Exception:
                    pass
            save_cast_state(self.state.to_dict())
            return resp

    def update_title(self, title: str, epoch: int) -> bool:
        """Update session title if epoch matches current session."""
        with self._lock:
            if epoch == self.epoch and self.state.url:
                self.state.title = title
                save_cast_state(self.state.to_dict())
                return True
            return False

    def set_player(self, player: BaseRemotePlayer) -> None:
        """Assign active remote player driver."""
        with self._lock:
            self.active_player = player

    def get_player(self) -> BaseRemotePlayer:
        """Retrieve active remote player driver (NullPlayer if none)."""
        with self._lock:
            return self.active_player

    def set_last_error(self, err: Optional[ActionResponse]) -> None:
        """Record the most recent transport error."""
        with self._lock:
            self.last_error = err

    def get_last_error(self) -> Optional[ActionResponse]:
        """Return the most recent transport error."""
        with self._lock:
            return self.last_error

    def reset(self) -> None:
        """Reset state back to empty idle state."""
        with self._lock:
            self.state.reset()
            self.playlist.clear()
            self.active_player = NullPlayer()
            self.last_error = None
            self.dvr_urls.clear()
            self.dvr_told = False
            clear_cast_state()
