"""RemotePlayer: Unified playback interface and drivers for Cast and DLNA renderers."""

from abc import ABC, abstractmethod
import math
import time
from typing import Any, Dict, Optional, Set

from ..core.enums import TransportCapability, TransportProtocol, TransportState
from ..core.models import ActionResponse, PlaybackStatus
from ..core.session import DeviceCaps, MediaSession
from ..utils import log


class BaseRemotePlayer(ABC):
    """Abstract base class defining the unified playback contract for remote receivers."""

    @property
    @abstractmethod
    def capabilities(self) -> Set[TransportCapability]:
        """Set of playback capabilities supported by this driver and media session."""
        pass

    def has_capability(self, cap: TransportCapability) -> bool:
        """Check if a capability is supported."""
        return cap in self.capabilities

    @abstractmethod
    def play(self) -> ActionResponse:
        """Resume playback or begin playback."""
        pass

    @abstractmethod
    def pause(self) -> ActionResponse:
        """Pause playback if supported."""
        pass

    @abstractmethod
    def stop(self) -> ActionResponse:
        """Stop playback and disconnect receiver."""
        pass

    @abstractmethod
    def seek(self, position_seconds: float) -> ActionResponse:
        """Seek to target position in seconds."""
        pass

    @abstractmethod
    def set_volume(self, level: float) -> ActionResponse:
        """Set audio volume level (0.0 to 1.0)."""
        pass

    @abstractmethod
    def set_muted(self, muted: bool) -> ActionResponse:
        """Mute or unmute receiver audio."""
        pass

    def next_track(self) -> ActionResponse:
        """Skip to next track if supported."""
        return ActionResponse(ok=False, reason="UNSUPPORTED_CAPABILITY")

    def prev_track(self) -> ActionResponse:
        """Skip to previous track if supported."""
        return ActionResponse(ok=False, reason="UNSUPPORTED_CAPABILITY")

    def set_next(self, url: str, title: str, meta: Optional[str] = None) -> ActionResponse:
        """Stage next track URI on receiver."""
        return ActionResponse(ok=False, reason="UNSUPPORTED_CAPABILITY")

    @abstractmethod
    def get_status(self) -> PlaybackStatus:
        """Return current status and capability snapshot."""
        pass

    def close(self) -> None:
        """Release driver resources and stop background monitors."""
        pass


class NullPlayer(BaseRemotePlayer):
    """Null Object implementation for idle or unassigned player state.

    Eliminates defensive 'if player is not None:' checks.
    """

    @property
    def capabilities(self) -> Set[TransportCapability]:
        return set()

    def play(self) -> ActionResponse:
        return ActionResponse(ok=True)

    def pause(self) -> ActionResponse:
        return ActionResponse(ok=True)

    def stop(self) -> ActionResponse:
        return ActionResponse(ok=True)

    def seek(self, position_seconds: float) -> ActionResponse:
        return ActionResponse(
            ok=False,
            reason="UNSUPPORTED_CAPABILITY",
            error_detail="No active media playback session to seek",
        )

    def set_volume(self, level: float) -> ActionResponse:
        return ActionResponse(ok=True)

    def set_muted(self, muted: bool) -> ActionResponse:
        return ActionResponse(ok=True)

    def next_track(self) -> ActionResponse:
        return ActionResponse(ok=False, reason="NO_ACTIVE_SESSION")

    def prev_track(self) -> ActionResponse:
        return ActionResponse(ok=False, reason="NO_ACTIVE_SESSION")

    def set_next(self, url: str, title: str, meta: Optional[str] = None) -> ActionResponse:
        return ActionResponse(ok=False, reason="NO_ACTIVE_SESSION")

    def get_status(self) -> PlaybackStatus:
        return PlaybackStatus(
            state=TransportState.IDLE,
            current_time=0.0,
            duration=0.0,
            volume=1.0,
            is_muted=False,
            capabilities=set(),
        )


class DlnaPlayer(BaseRemotePlayer):
    """Unified player implementation for DLNA / UPnP AVTransport receivers."""

    def __init__(
        self,
        tv: str,
        control_url: str = "",
        session: Optional[MediaSession] = None,
        caps: Optional[DeviceCaps] = None,
    ) -> None:
        from .dlna import DlnaDriver
        self.tv = tv
        self.session = session
        self.caps = caps
        self.driver = DlnaDriver(tv, control_url=control_url)

    @property
    def capabilities(self) -> Set[TransportCapability]:
        caps = {
            TransportCapability.SET_VOLUME,
            TransportCapability.MUTE,
        }
        is_vod = (self.session.is_vod if self.session else False)
        can_hls_vod = (self.caps.hls_vod if self.caps else False)
        if not (is_vod or can_hls_vod) and self.session is None:
            # The control server makes this player without the worker's session; the running cast's
            # record says whether its timeline can be moved through ("seek": "vod" | "replay" | "none").
            try:
                from ..core.session_record import read_session
                is_vod = (read_session() or {}).get("seek", "none") in ("vod", "replay")
            except Exception:
                pass
        if is_vod or can_hls_vod:
            caps.add(TransportCapability.PLAY_PAUSE)
            caps.add(TransportCapability.SEEK)
        return caps

    def play(self) -> ActionResponse:
        from .dlna import soap
        try:
            soap(self.driver.control_url, "Play", "<InstanceID>0</InstanceID><Speed>1</Speed>")
            return ActionResponse(ok=True)
        except Exception as e:
            return ActionResponse(ok=False, reason="DLNA_ERROR", error_detail=str(e))

    def pause(self) -> ActionResponse:
        if not self.has_capability(TransportCapability.PLAY_PAUSE):
            return ActionResponse(
                ok=False,
                reason="UNSUPPORTED_CAPABILITY",
                error_detail="Pausing is not supported on live DLNA streams",
            )
        from .dlna import soap
        try:
            soap(self.driver.control_url, "Pause", "<InstanceID>0</InstanceID>")
            return ActionResponse(ok=True)
        except Exception as e:
            return ActionResponse(ok=False, reason="DLNA_ERROR", error_detail=str(e))

    def stop(self) -> ActionResponse:
        from .dlna import soap
        try:
            soap(self.driver.control_url, "Stop", "<InstanceID>0</InstanceID>")
            return ActionResponse(ok=True)
        except Exception as e:
            return ActionResponse(ok=False, reason="DLNA_ERROR", error_detail=str(e))

    def seek(self, position_seconds: float) -> ActionResponse:
        if not self.has_capability(TransportCapability.SEEK):
            return ActionResponse(
                ok=False,
                reason="UNSUPPORTED_CAPABILITY",
                error_detail="Seeking is not supported on live DLNA streams",
            )
        pos = max(0, int(round(position_seconds)))
        hours = pos // 3600
        mins = (pos % 3600) // 60
        secs = pos % 60
        rel_time = f"{hours:02d}:{mins:02d}:{secs:02d}"

        from .dlna import soap
        try:
            soap(
                self.driver.control_url,
                "Seek",
                f"<InstanceID>0</InstanceID><Unit>REL_TIME</Unit><Target>{rel_time}</Target>",
            )
            return ActionResponse(ok=True)
        except Exception as e:
            return ActionResponse(ok=False, reason="DLNA_ERROR", error_detail=str(e))

    def set_volume(self, level: float) -> ActionResponse:
        from .dlna import soap
        vol_100 = max(0, min(100, int(round(level * 100))))
        try:
            soap(
                self.driver.control_url,
                "SetVolume",
                f"<InstanceID>0</InstanceID><Channel>Master</Channel><DesiredVolume>{vol_100}</DesiredVolume>",
            )
            return ActionResponse(ok=True)
        except Exception as e:
            return ActionResponse(ok=False, reason="DLNA_ERROR", error_detail=str(e))

    def set_muted(self, muted: bool) -> ActionResponse:
        from .dlna import soap
        val = "1" if muted else "0"
        try:
            soap(
                self.driver.control_url,
                "SetMute",
                f"<InstanceID>0</InstanceID><Channel>Master</Channel><DesiredMute>{val}</DesiredMute>",
            )
            return ActionResponse(ok=True)
        except Exception as e:
            return ActionResponse(ok=False, reason="DLNA_ERROR", error_detail=str(e))

    def next_track(self) -> ActionResponse:
        from .dlna import next_track
        try:
            ok = next_track(self.driver.control_url)
            return ActionResponse(ok=ok)
        except Exception as e:
            return ActionResponse(ok=False, reason="DLNA_ERROR", error_detail=str(e))

    def prev_track(self) -> ActionResponse:
        from .dlna import prev_track
        try:
            ok = prev_track(self.driver.control_url)
            return ActionResponse(ok=ok)
        except Exception as e:
            return ActionResponse(ok=False, reason="DLNA_ERROR", error_detail=str(e))

    def set_next(self, url: str, title: str, meta: Optional[str] = None) -> ActionResponse:
        from .dlna import set_next
        try:
            ok = set_next(self.driver.control_url, url, title, meta=meta)
            return ActionResponse(ok=ok)
        except Exception as e:
            return ActionResponse(ok=False, reason="DLNA_ERROR", error_detail=str(e))

    def get_status(self) -> PlaybackStatus:
        from .dlna import transport_state, position_info
        raw_st = transport_state(self.driver.control_url)
        st_clean = raw_st.upper().strip()

        if st_clean == "PLAYING":
            state = TransportState.PLAYING
        elif st_clean in ("PAUSED_PLAYBACK", "PAUSED"):
            state = TransportState.PAUSED
        elif st_clean in ("TRANSITIONING", "BUFFERING"):
            state = TransportState.BUFFERING
        elif st_clean in ("STOPPED", "NO_MEDIA", "NO_MEDIA_PRESENT"):
            state = TransportState.STOPPED
        else:
            state = TransportState.IDLE

        cur_time = 0.0
        dur_time = self.session.duration if self.session else 0.0
        try:
            pi = position_info(self.driver.control_url)
            if pi:
                rel, dur = pi
                if rel and rel != "?":
                    parts = rel.split(":")
                    if len(parts) == 3:
                        cur_time = float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
                    elif len(parts) == 2:
                        cur_time = float(parts[0]) * 60 + float(parts[1])
                if dur and dur != "?":
                    dparts = dur.split(":")
                    if len(dparts) == 3:
                        dur_time = float(dparts[0]) * 3600 + float(dparts[1]) * 60 + float(dparts[2])
                    elif len(dparts) == 2:
                        dur_time = float(dparts[0]) * 60 + float(dparts[1])
        except Exception:
            pass

        return PlaybackStatus(
            state=state,
            current_time=cur_time,
            duration=dur_time,
            volume=1.0,
            is_muted=False,
            capabilities=self.capabilities,
        )

    def close(self) -> None:
        self.stop()


class CastPlayer(BaseRemotePlayer):
    """Unified player implementation for Google Cast / Chromecast receivers."""

    def __init__(
        self,
        tv: str,
        port: int = 8009,
        uuid: str = "",
        model: str = "",
        name: str = "",
        session: Optional[MediaSession] = None,
        caps: Optional[DeviceCaps] = None,
    ) -> None:
        from .cast import CastDriver
        self.tv = tv
        self.port = port
        self.uuid = uuid
        self.model = model
        self.name = name or tv
        self.session = session
        self.caps = caps
        self.driver = CastDriver(tv, port=port, uuid=uuid, model=model, name=name)

    @property
    def capabilities(self) -> Set[TransportCapability]:
        caps = {
            TransportCapability.PLAY_PAUSE,
            TransportCapability.SET_VOLUME,
            TransportCapability.MUTE,
        }
        if self.session and self.session.is_vod:
            caps.add(TransportCapability.SEEK)
        return caps

    def connect(self, timeout: float = 15.0) -> None:
        self.driver.connect(timeout=timeout)

    def _ensure_media_ready(self, timeout: float = 15.0) -> None:
        """Connect to Chromecast and foreground receiver app if needed before issuing control commands."""
        if self.driver.cc is None or self.driver.mc is None:
            self.driver.connect(timeout=timeout)
        self.driver.launch_app()

    def play_track(self, url: str, title: str, content_type: Optional[str] = None, stream_type: str = "BUFFERED") -> ActionResponse:
        """Load and play a specific track URL on Google Cast."""
        if not url:
            return ActionResponse(ok=False, reason="INVALID_URL", error_detail="No track URL available")
        ct = content_type or ("application/x-mpegurl" if ".m3u8" in url.lower() else ("video/webm" if ".webm" in url.lower() else "video/mp4"))
        try:
            self._ensure_media_ready()
            self.driver.mc.play_media(url, content_type=ct, title=title, stream_type=stream_type)
            try:
                self.driver.mc.block_until_active(timeout=8)
            except Exception:
                pass
            return ActionResponse(ok=True)
        except Exception as e:
            return ActionResponse(ok=False, reason="CAST_ERROR", error_detail=str(e))

    def play(self) -> ActionResponse:
        try:
            if self.driver.mc:
                self.driver.mc.play()
                return ActionResponse(ok=True)
            return ActionResponse(ok=False, reason="NOT_CONNECTED")
        except Exception as e:
            return ActionResponse(ok=False, reason="CAST_ERROR", error_detail=str(e))

    def pause(self) -> ActionResponse:
        try:
            if self.driver.mc:
                self.driver.mc.pause()
                return ActionResponse(ok=True)
            return ActionResponse(ok=False, reason="NOT_CONNECTED")
        except Exception as e:
            return ActionResponse(ok=False, reason="CAST_ERROR", error_detail=str(e))

    def stop(self) -> ActionResponse:
        try:
            if self.driver.mc:
                try:
                    self.driver.mc.stop()
                except Exception:
                    pass
            from .cast import cast_quit
            cast_quit(self.tv, self.port, self.uuid, self.model, self.name)
            return ActionResponse(ok=True)
        except Exception as e:
            return ActionResponse(ok=False, reason="CAST_ERROR", error_detail=str(e))

    def seek(self, position_seconds: float) -> ActionResponse:
        if not self.has_capability(TransportCapability.SEEK):
            return ActionResponse(
                ok=False,
                reason="UNSUPPORTED_CAPABILITY",
                error_detail="Seeking is not supported on live Cast streams",
            )
        try:
            if self.driver.mc:
                self.driver.mc.seek(max(0.0, position_seconds))
                return ActionResponse(ok=True)
            return ActionResponse(ok=False, reason="NOT_CONNECTED")
        except Exception as e:
            return ActionResponse(ok=False, reason="CAST_ERROR", error_detail=str(e))

    def set_volume(self, level: float) -> ActionResponse:
        try:
            if self.driver.cc:
                self.driver.cc.set_volume(max(0.0, min(1.0, level)))
                return ActionResponse(ok=True)
            return ActionResponse(ok=False, reason="NOT_CONNECTED")
        except Exception as e:
            return ActionResponse(ok=False, reason="CAST_ERROR", error_detail=str(e))

    def set_muted(self, muted: bool) -> ActionResponse:
        try:
            if self.driver.cc:
                self.driver.cc.set_volume_muted(bool(muted))
                return ActionResponse(ok=True)
            return ActionResponse(ok=False, reason="NOT_CONNECTED")
        except Exception as e:
            return ActionResponse(ok=False, reason="CAST_ERROR", error_detail=str(e))

    def get_status(self) -> PlaybackStatus:
        if not self.driver.mc or not self.driver.mc.status:
            return PlaybackStatus(
                state=TransportState.IDLE,
                current_time=0.0,
                duration=self.session.duration if self.session else 0.0,
                volume=1.0,
                is_muted=False,
                capabilities=self.capabilities,
            )
        mc_st = self.driver.mc.status
        player_state = getattr(mc_st, "player_state", "").upper()

        if player_state == "PLAYING":
            state = TransportState.PLAYING
        elif player_state == "PAUSED":
            state = TransportState.PAUSED
        elif player_state in ("BUFFERING", "LOADING"):
            state = TransportState.BUFFERING
        else:
            state = TransportState.IDLE

        vol = getattr(self.driver.cc, "status", None)
        vol_level = getattr(vol, "volume_level", 1.0) if vol else 1.0
        vol_muted = getattr(vol, "volume_muted", False) if vol else False

        return PlaybackStatus(
            state=state,
            current_time=float(getattr(mc_st, "current_time", 0.0) or 0.0),
            duration=float(getattr(mc_st, "duration", 0.0) or (self.session.duration if self.session else 0.0)),
            volume=float(vol_level),
            is_muted=bool(vol_muted),
            capabilities=self.capabilities,
        )

    def close(self) -> None:
        self.stop()


def create_player(
    kind: Any,
    target: str,
    control_url: str = "",
    port: int = 8009,
    uuid: str = "",
    model: str = "",
    name: str = "",
    session: Optional[MediaSession] = None,
    caps: Optional[DeviceCaps] = None,
) -> BaseRemotePlayer:
    """Strategy Factory: Instantiates the appropriate RemotePlayer implementation."""
    clean_kind = str(getattr(kind, "value", kind)).lower()
    if clean_kind in ("cast", "google_cast"):
        try:
            return CastPlayer(
                tv=target,
                port=port,
                uuid=uuid,
                model=model,
                name=name,
                session=session,
                caps=caps,
            )
        except Exception as e:
            log(f"player: failed to initialize CastPlayer for {target}: {e}")
            return NullPlayer()
    elif clean_kind == "dlna":
        try:
            return DlnaPlayer(
                tv=target,
                control_url=control_url,
                session=session,
                caps=caps,
            )
        except Exception as e:
            log(f"player: failed to initialize DlnaPlayer for {target}: {e}")
            return NullPlayer()
    return NullPlayer()
