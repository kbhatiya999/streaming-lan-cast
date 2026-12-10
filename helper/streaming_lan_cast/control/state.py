"""Thread-safe active session and state manager for streaming-lan-cast control daemon."""

import json
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..config import (
    _CAST_SNAP_FIELDS,
    PIDFILE,
    PROXY_CTL_FILE,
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
        if not self.playlist.items or idx < 0 or idx >= len(self.playlist.items):
            return "", "", None
        cur_item = self.playlist.items[idx]
        title = cur_item.title or f"Track {idx + 1}"
        sess = read_session() or {}
        local_url = sess.get("local_url", "")
        strat = (sess.get("strategy", "") or self.state.strategy or "").lower()
        track_capable = strat in ("", "file-proxy", "proxied-hls", "stitched-mp4")
        is_mp4 = local_url.endswith(".mp4") or local_url.endswith(".webm") or strat in ("file-proxy", "seekable-file", "stitched-mp4")
        if local_url and track_capable:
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
            if url and (".mp4" in url or ".webm" in url or is_mp4):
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
                except Exception:
                    pass
            save_cast_state(self.state.to_dict())
            return idx

    def _switch_to_track(
        self,
        target_idx: int,
        direction: int = 0,
        relaunch_fn: Optional[Callable[[PlaylistItem, int], None]] = None,
    ) -> ActionResponse:
        """Switch active playback to playlist index `target_idx` uniformly across transports."""
        with self._lock:
            if not self.playlist.items:
                return ActionResponse(ok=False, reason="EMPTY_PLAYLIST", error_detail="No tracks in playlist")
            if target_idx < 0:
                return ActionResponse(ok=False, reason="AT_START_OF_PLAYLIST", error_detail="Already at the first track")
            if target_idx >= len(self.playlist.items):
                return ActionResponse(ok=False, reason="AT_END_OF_PLAYLIST", error_detail="Already at the last track")

            from ..core.session_record import read_session, write_session
            from ..drivers.player import CastPlayer, DlnaPlayer
            sess = read_session() or {}
            strat = (sess.get("strategy", "") or self.state.strategy or "").lower()
            track_capable = strat in ("", "file-proxy", "proxied-hls", "stitched-mp4")

            cur_item = self.playlist.items[target_idx]
            cur_url, cur_title, cur_meta = self._get_track_target(target_idx)
            self.state.current_track = target_idx
            self.state.duration = cur_item.duration
            self.state.current_track_title = cur_title
            if cur_item.url:
                self.state.url = cur_item.url
            if cur_item.media_url:
                self.state.media_url = cur_item.media_url
            self.state.title = cur_title

            player = self.active_player
            resp = ActionResponse(ok=False)

            if isinstance(player, DlnaPlayer):
                if sess.get("local_url") and not track_capable and relaunch_fn is not None:
                    try:
                        relaunch_fn(cur_item, target_idx)
                        resp = ActionResponse(ok=True)
                    except Exception as e:
                        resp = ActionResponse(ok=False, reason="RELAUNCH_ERROR", error_detail=str(e))
                else:
                    from ..drivers.dlna import set_and_play
                    try:
                        set_and_play(player.driver.control_url, cur_url, cur_title, meta=cur_meta)
                        resp = ActionResponse(ok=True)
                    except Exception as e:
                        resp = ActionResponse(ok=False, reason="DLNA_ERROR", error_detail=str(e))
            elif isinstance(player, CastPlayer):
                if proxy_alive() and track_capable and cur_url:
                    mime = "application/x-mpegurl" if ".m3u8" in cur_url.lower() else ("video/webm" if ".webm" in cur_url.lower() else "video/mp4")
                    try:
                        with open(PROXY_CTL_FILE, "w", encoding="utf-8") as cf:
                            json.dump({
                                "go": "track",
                                "index": target_idx,
                                "url": cur_url,
                                "title": cur_title,
                                "mime": mime,
                                "ts": time.time(),
                            }, cf)
                        resp = ActionResponse(ok=True)
                    except OSError as e:
                        resp = player.play_track(cur_url, cur_title, content_type=mime)
                elif relaunch_fn is not None:
                    try:
                        relaunch_fn(cur_item, target_idx)
                        resp = ActionResponse(ok=True)
                    except Exception as e:
                        resp = ActionResponse(ok=False, reason="RELAUNCH_ERROR", error_detail=str(e))
                else:
                    resp = player.play_track(cur_url, cur_title)
            elif player:
                if direction > 0:
                    resp = player.next_track()
                elif direction < 0:
                    resp = player.prev_track()
                else:
                    resp = ActionResponse(ok=True)
            else:
                resp = ActionResponse(ok=True)

            if player and target_idx + 1 < len(self.playlist.items):
                nxt_url, nxt_title, nxt_meta = self._get_track_target(target_idx + 1)
                try:
                    player.set_next(nxt_url, nxt_title, meta=nxt_meta)
                except Exception:
                    pass

            if sess or proxy_alive():
                try:
                    write_session(current_track=target_idx, current_title=cur_title, duration=cur_item.duration)
                except Exception:
                    pass
            save_cast_state(self.state.to_dict())
            return resp

    def next_track(self, relaunch_fn: Optional[Callable[[PlaylistItem, int], None]] = None) -> ActionResponse:
        """Advance to next track in playlist."""
        return self._switch_to_track(self.state.current_track + 1, direction=1, relaunch_fn=relaunch_fn)

    def prev_track(self, relaunch_fn: Optional[Callable[[PlaylistItem, int], None]] = None) -> ActionResponse:
        """Go back to previous track in playlist."""
        return self._switch_to_track(self.state.current_track - 1, direction=-1, relaunch_fn=relaunch_fn)

    def jump_track(self, target_idx: int, relaunch_fn: Optional[Callable[[PlaylistItem, int], None]] = None) -> ActionResponse:
        """Jump directly to `target_idx` in playlist."""
        return self._switch_to_track(target_idx, direction=0, relaunch_fn=relaunch_fn)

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
