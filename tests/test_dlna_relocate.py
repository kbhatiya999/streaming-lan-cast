"""A DLNA renderer app that restarted (4XVR picks a new port per launch) is found again at its new port,
and the push is retried there once."""

import unittest
import urllib.error
from unittest import mock

from helper.streaming_lan_cast.drivers import dlna

OLD = "http://192.168.50.62:43393/upnp/dev/c3e2/svc/upnp-org/AVTransport/action"
NEW_LOC = "http://192.168.50.62:43827/upnp/dev/c3e2/desc"


class TestRelocate(unittest.TestCase):
    def test_moves_the_control_path_to_the_announced_port(self):
        with mock.patch("helper.streaming_lan_cast.control.discovery._candidate_source_ips", return_value=["10.0.0.2"]), \
             mock.patch("helper.streaming_lan_cast.control.discovery._ssdp_search",
                        return_value={NEW_LOC, "http://192.168.50.52:49152/desc.xml"}):
            new = dlna._relocated_control_url("192.168.50.62", OLD)
        self.assertEqual(new, "http://192.168.50.62:43827/upnp/dev/c3e2/svc/upnp-org/AVTransport/action")

    def test_same_port_or_no_answer_is_no_relocation(self):
        with mock.patch("helper.streaming_lan_cast.control.discovery._candidate_source_ips", return_value=["10.0.0.2"]), \
             mock.patch("helper.streaming_lan_cast.control.discovery._ssdp_search",
                        return_value={"http://192.168.50.62:43393/upnp/dev/c3e2/desc"}):
            self.assertEqual(dlna._relocated_control_url("192.168.50.62", OLD), "")

    def test_play_retries_once_at_the_new_port(self):
        drv = dlna.DlnaDriver.__new__(dlna.DlnaDriver)
        drv.tv, drv.control_url = "192.168.50.62", OLD
        sess = mock.Mock(local_url="http://h/v.ts", title="t", meta="<d/>", is_vod=True)
        calls = []

        def fake_set_and_play(ctrl, *a, **k):
            calls.append(ctrl)
            if ctrl == OLD:
                raise urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
        with mock.patch.object(dlna, "set_and_play", side_effect=fake_set_and_play), \
             mock.patch.object(dlna, "_relocated_control_url", return_value=OLD.replace("43393", "43827")):
            drv.play(sess, args=None)
        self.assertEqual(calls, [OLD, OLD.replace("43393", "43827")])
        self.assertIn("43827", drv.control_url)


if __name__ == "__main__":
    unittest.main()
