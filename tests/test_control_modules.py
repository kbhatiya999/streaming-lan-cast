"""Unit tests for modular control package (launcher, state, qualities)."""

import json
import time
import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.control.launcher import build_cast_args
from helper.streaming_lan_cast.control.qualities import resolve_qualities
from helper.streaming_lan_cast.control.state import CastStateManager
from helper.streaming_lan_cast.core.enums import TransportProtocol
from helper.streaming_lan_cast.core.models import ActionResponse
from helper.streaming_lan_cast.core.profile import DeviceProfileRegistry
from helper.streaming_lan_cast.drivers.player import BaseRemotePlayer, NullPlayer


class TestControlModules(unittest.TestCase):
    @patch("helper.streaming_lan_cast.control.state.proxy_alive", return_value=False)
    def test_cast_state_manager_lifecycle(self, mock_alive):
        mgr = CastStateManager()
        self.assertFalse(mgr.is_alive())
        self.assertFalse(mgr.is_stopping())

        mgr.update_session(
            url="https://test.com/stream.m3u8",
            device="192.168.1.50",
            name="Living Room TV",
            title="My Live Stream",
            quality="720p",
            kind=TransportProtocol.CAST,
            cast_uuid="1234-abcd",
        )
        self.assertEqual(mgr.state.url, "https://test.com/stream.m3u8")
        self.assertEqual(mgr.state.kind, TransportProtocol.CAST)

        # Test epoch bumping
        e1 = mgr.bump_epoch()
        e2 = mgr.bump_epoch()
        self.assertEqual(e2, e1 + 1)

        # Test updating title with matching epoch
        ok = mgr.update_title("Updated Title", e2)
        self.assertTrue(ok)
        self.assertEqual(mgr.state.title, "Updated Title")

        # Test updating title with stale epoch
        stale_ok = mgr.update_title("Stale Title", e1)
        self.assertFalse(stale_ok)
        self.assertEqual(mgr.state.title, "Updated Title")

        # Test snapshot
        alive, snap = mgr.get_snap()
        self.assertEqual(snap["url"], "https://test.com/stream.m3u8")
        self.assertEqual(snap["device"], "192.168.1.50")
        self.assertEqual(snap["name"], "Living Room TV")
        self.assertEqual(snap["quality"], "720p")

        # Test stopping state
        mgr.start_stopping(duration=1.0)
        self.assertTrue(mgr.is_stopping())
        alive, snap_stopping = mgr.get_snap()
        self.assertFalse(alive)
        self.assertEqual(snap_stopping["url"], "")

        # Test player management
        self.assertIsInstance(mgr.get_player(), NullPlayer)
        mock_player = MagicMock(spec=BaseRemotePlayer)
        mgr.set_player(mock_player)
        self.assertIs(mgr.get_player(), mock_player)

        # Test error tracking
        err = ActionResponse(ok=False, reason="UNSUPPORTED_CAPABILITY", error_detail="Seeking not supported")
        mgr.set_last_error(err)
        self.assertEqual(mgr.get_last_error(), err)

        # Test reset
        mgr.reset()
        self.assertEqual(mgr.state.url, "")
        self.assertIsInstance(mgr.get_player(), NullPlayer)
        self.assertIsNone(mgr.get_last_error())

    def test_build_cast_args(self):
        # DLNA args
        dlna_args = build_cast_args(
            url="https://twitch.tv/example",
            device="192.168.1.100",
            quality="1080p60",
            kind="dlna",
            title="Twitch Stream",
        )
        self.assertIn("--managed", dlna_args)
        self.assertIn("--proxy", dlna_args)
        self.assertIn("--tv", dlna_args)
        self.assertIn("192.168.1.100", dlna_args)
        self.assertIn("--quality", dlna_args)
        self.assertIn("1080p60", dlna_args)
        self.assertIn("--title", dlna_args)
        self.assertIn("Twitch Stream", dlna_args)

        # Cast args
        cast_args = build_cast_args(
            url="https://youtube.com/watch?v=123",
            device="192.168.1.101",
            kind="cast",
            cast_info={"port": 8009, "uuid": "u-123", "name": "Cast TV", "model": "Chromecast"},
        )
        self.assertIn("--cast", cast_args)
        self.assertIn("--cast-port", cast_args)
        self.assertIn("8009", cast_args)
        self.assertIn("--cast-uuid", cast_args)
        self.assertIn("u-123", cast_args)

    def test_resolve_qualities_ladder(self):
        ladder = json.dumps({"1080": "https://stream/1080.m3u8", "720": "https://stream/720.m3u8"})
        res = resolve_qualities(raw_lad=ladder)
        self.assertTrue(res["ok"])
        self.assertEqual(res["qualities"], ["1080p", "720p"])

    def test_build_cast_args_with_src_flags(self):
        args = build_cast_args(
            url="https://example.com/stream.m3u8",
            device="192.168.1.50",
            src_kind="hls",
            src_vod=True,
            src_ll=False,
        )
        self.assertIn("--src-kind", args)
        self.assertIn("hls", args)
        self.assertIn("--src-vod", args)
        self.assertNotIn("--src-ll", args)

    def test_classify_stream_model_attributes(self):
        from helper.streaming_lan_cast.servers.hls_proxy import _classify_stream
        # Pass empty list or non-resolving url
        model = _classify_stream(["https://example.com/test.m3u8"], {}, probe_media=False)
        self.assertIn("kind", model)
        self.assertEqual(model["kind"], "hls")
        self.assertIn("vod", model)
        self.assertIn("ll", model)
        self.assertIn("role", model)
        self.assertIn("source", model)

    def test_device_profile_registry_list_and_get(self):
        profiles = DeviceProfileRegistry.list_profiles()
        self.assertIn("Oculus Quest (4XVR / VR Player)", profiles)
        self.assertIn("Sony Bravia TV", profiles)
        self.assertIn("VLC Media Player", profiles)
        self.assertIn("Generic Media Receiver", profiles)

        p_quest = DeviceProfileRegistry.get("Oculus Quest (4XVR / VR Player)")
        self.assertTrue(p_quest.can_dlna_hls_vod)
        self.assertTrue(p_quest.needs_clean_url)

        p_sony = DeviceProfileRegistry.get("sony bravia tv")
        self.assertEqual(p_sony.name, "Sony Bravia TV")
        self.assertTrue(p_sony.can_dlna_hls_vod)

        p_default = DeviceProfileRegistry.get("Unknown Device XYZ")
        self.assertEqual(p_default.name, "Generic Media Receiver")

    def test_build_cast_args_profile_and_force_hls(self):
        args = build_cast_args(
            url="https://example.com/video.m3u8",
            device="192.168.1.50",
            profile="Oculus Quest (4XVR / VR Player)",
            force_hls=True,
        )
        self.assertIn("--profile", args)
        self.assertIn("Oculus Quest (4XVR / VR Player)", args)
        self.assertIn("--force-hls", args)


if __name__ == "__main__":
    unittest.main()
