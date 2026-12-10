"""Unit tests for core enums and models in streaming-lan-cast."""

import unittest

from helper.streaming_lan_cast.core.enums import (
    QuirkFlag,
    SourceKind,
    TransportCapability,
    TransportProtocol,
    TransportState,
)
from helper.streaming_lan_cast.core.models import (
    ActionResponse,
    CastSessionState,
    PlaybackStatus,
)


class TestCoreEnumsAndModels(unittest.TestCase):
    def test_source_kind_enum(self):
        """Verifies case-insensitive parsing and fallback to UNKNOWN for unknown kinds."""
        self.assertEqual(SourceKind.from_str("LIVE"), SourceKind.LIVE)
        self.assertEqual(SourceKind.from_str("  vod  "), SourceKind.VOD)
        self.assertEqual(SourceKind.from_str("invalid_kind_xyz"), SourceKind.UNKNOWN)
        self.assertEqual(SourceKind.from_str(""), SourceKind.UNKNOWN)

    def test_transport_protocol_enum(self):
        """Verifies case-insensitive parsing and default fallback to DLNA."""
        self.assertEqual(TransportProtocol.from_str("cast"), TransportProtocol.CAST)
        self.assertEqual(TransportProtocol.from_str("DLNA"), TransportProtocol.DLNA)
        self.assertEqual(TransportProtocol.from_str("unknown_protocol"), TransportProtocol.DLNA)
        self.assertEqual(TransportProtocol.from_str(""), TransportProtocol.DLNA)

    def test_action_response(self):
        """Verifies payload dict merging and error serialization contract."""
        resp_ok = ActionResponse(ok=True)
        self.assertEqual(resp_ok.to_dict(), {"ok": True})

        resp_err = ActionResponse(ok=False, reason="UNSUPPORTED", data={"code": 400, "detail": "device refused"})
        d = resp_err.to_dict()
        self.assertFalse(d["ok"])
        self.assertEqual(d["reason"], "UNSUPPORTED")
        self.assertEqual(d["code"], 400)
        self.assertEqual(d["detail"], "device refused")

    def test_playback_status(self):
        """Verifies state serialization and capability set sorting for UI consumption."""
        status = PlaybackStatus(
            state=TransportState.PLAYING,
            current_time=12.5,
            duration=120.0,
            volume=0.8,
            capabilities={TransportCapability.SEEK.value, TransportCapability.PLAY_PAUSE.value},
        )
        d = status.to_dict()
        self.assertEqual(d["state"], "PLAYING")
        self.assertEqual(d["current_time"], 12.5)
        self.assertEqual(d["capabilities"], ["PLAY_PAUSE", "SEEK"])

    def test_cast_session_state(self):
        st = CastSessionState(
            url="https://youtube.com/watch?v=123",
            device="192.168.50.177",
            name="AirScreen",
            title="Cool Stream",
            quality="1080p",
            kind=TransportProtocol.CAST,
            cast_uuid="uuid-1234",
            cast_model="Chromecast",
            alive=True,
        )
        snap = st.to_snap()
        self.assertEqual(snap, {
            "url": "https://youtube.com/watch?v=123",
            "device": "192.168.50.177",
            "name": "AirScreen",
            "title": "Cool Stream",
            "quality": "1080p",
            "kind": "cast",
            "strategy": "",
            "queue_mode": "playlist",
        })

        full_d = st.to_dict()
        self.assertEqual(full_d["kind"], "cast")
        self.assertEqual(full_d["cast"]["uuid"], "uuid-1234")

        st.reset()
        self.assertEqual(st.url, "")
        self.assertFalse(st.alive)
        self.assertIsNone(st.cast_uuid)


if __name__ == "__main__":
    unittest.main()
