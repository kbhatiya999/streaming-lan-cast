import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.core.enums import TransportCapability, TransportProtocol, TransportState
from helper.streaming_lan_cast.core.models import ActionResponse, PlaybackStatus
from helper.streaming_lan_cast.core.session import DeviceCaps, MediaSession
from helper.streaming_lan_cast.drivers.player import (
    BaseRemotePlayer,
    CastPlayer,
    DlnaPlayer,
    NullPlayer,
    create_player,
)


class TestRemotePlayer(unittest.TestCase):
    def test_null_player_defaults(self):
        player = NullPlayer()
        self.assertEqual(player.capabilities, set())
        self.assertFalse(player.has_capability(TransportCapability.PLAY_PAUSE))
        self.assertFalse(player.has_capability(TransportCapability.SEEK))

        # Safe no-ops
        self.assertTrue(player.play().ok)
        self.assertTrue(player.pause().ok)
        self.assertTrue(player.stop().ok)
        self.assertTrue(player.set_volume(0.5).ok)
        self.assertTrue(player.set_muted(True).ok)

        # Seek degrades gracefully
        seek_res = player.seek(120.0)
        self.assertFalse(seek_res.ok)
        self.assertEqual(seek_res.reason, "UNSUPPORTED_CAPABILITY")

        status = player.get_status()
        self.assertEqual(status.state, TransportState.IDLE)
        self.assertEqual(status.capabilities, set())

    @patch("helper.streaming_lan_cast.drivers.dlna.soap")
    def test_dlna_player_live_capabilities(self, mock_soap):
        live_session = MediaSession(
            local_url="http://127.0.0.1:8088/live.m3u8",
            mime_type="application/vnd.apple.mpegurl",
            title="Live Stream",
            is_vod=False,
        )
        player = DlnaPlayer(tv="192.168.1.50", control_url="http://192.168.1.50:1234/ctrl", session=live_session)

        self.assertIn(TransportCapability.SET_VOLUME, player.capabilities)
        self.assertIn(TransportCapability.MUTE, player.capabilities)
        self.assertNotIn(TransportCapability.PLAY_PAUSE, player.capabilities)
        self.assertNotIn(TransportCapability.SEEK, player.capabilities)

        # Pause and seek should be rejected safely
        pause_res = player.pause()
        self.assertFalse(pause_res.ok)
        self.assertEqual(pause_res.reason, "UNSUPPORTED_CAPABILITY")
        mock_soap.assert_not_called()

        seek_res = player.seek(10.0)
        self.assertFalse(seek_res.ok)
        self.assertEqual(seek_res.reason, "UNSUPPORTED_CAPABILITY")
        mock_soap.assert_not_called()

    @patch("helper.streaming_lan_cast.drivers.dlna.soap")
    def test_dlna_player_vod_seek(self, mock_soap):
        vod_session = MediaSession(
            local_url="http://127.0.0.1:8088/vod.m3u8",
            mime_type="application/vnd.apple.mpegurl",
            title="VOD Movie",
            is_vod=True,
            duration=3665.0,
        )
        player = DlnaPlayer(tv="192.168.1.50", control_url="http://192.168.1.50:1234/ctrl", session=vod_session)

        self.assertIn(TransportCapability.PLAY_PAUSE, player.capabilities)
        self.assertIn(TransportCapability.SEEK, player.capabilities)

        # Seek 3725s -> 01:02:05
        res = player.seek(3725.0)
        self.assertTrue(res.ok)
        mock_soap.assert_called_with(
            "http://192.168.1.50:1234/ctrl",
            "Seek",
            "<InstanceID>0</InstanceID><Unit>REL_TIME</Unit><Target>01:02:05</Target>",
        )

        # Play
        mock_soap.reset_mock()
        play_res = player.play()
        self.assertTrue(play_res.ok)
        mock_soap.assert_called_with(
            "http://192.168.1.50:1234/ctrl",
            "Play",
            "<InstanceID>0</InstanceID><Speed>1</Speed>",
        )

    @patch("helper.streaming_lan_cast.drivers.dlna.soap", side_effect=RuntimeError("Connection refused"))
    def test_dlna_player_soap_error(self, mock_soap):
        player = DlnaPlayer(tv="192.168.1.50", control_url="http://192.168.1.50:1234/ctrl")
        res = player.play()
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "DLNA_ERROR")
        self.assertIn("Connection refused", res.error_detail)

    @patch("helper.streaming_lan_cast.drivers.dlna.transport_state", return_value="PAUSED_PLAYBACK")
    def test_dlna_player_status(self, mock_state):
        player = DlnaPlayer(tv="192.168.1.50", control_url="http://192.168.1.50:1234/ctrl")
        status = player.get_status()
        self.assertEqual(status.state, TransportState.PAUSED)

    def test_cast_player_not_connected(self):
        player = CastPlayer(tv="192.168.1.100")
        # Without connecting driver.mc is None
        res = player.play()
        self.assertFalse(res.ok)
        self.assertEqual(res.reason, "NOT_CONNECTED")

    def test_cast_player_connected_mc(self):
        player = CastPlayer(tv="192.168.1.100")
        player.driver.mc = MagicMock()
        player.driver.cc = MagicMock()

        # Play / Pause
        self.assertTrue(player.play().ok)
        player.driver.mc.play.assert_called_once()

        self.assertTrue(player.pause().ok)
        player.driver.mc.pause.assert_called_once()

        # Volume / Mute
        self.assertTrue(player.set_volume(0.8).ok)
        player.driver.cc.set_volume.assert_called_with(0.8)

        self.assertTrue(player.set_muted(True).ok)
        player.driver.cc.set_volume_muted.assert_called_with(True)

    def test_create_player_factory(self):
        cast_p = create_player("cast", "192.168.1.10")
        self.assertIsInstance(cast_p, CastPlayer)

        dlna_p = create_player("dlna", "192.168.1.20", control_url="http://192.168.1.20:1234/ctrl")
        self.assertIsInstance(dlna_p, DlnaPlayer)

        null_p = create_player("unknown", "192.168.1.30")
        self.assertIsInstance(null_p, NullPlayer)


if __name__ == "__main__":
    unittest.main()
