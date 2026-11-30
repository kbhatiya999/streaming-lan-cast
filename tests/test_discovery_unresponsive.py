"""A renderer that answers SSDP but not its description (4XVR wedged) stays in the picker as not responding."""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from helper.streaming_lan_cast.control import discovery as D

LOC = "http://192.0.2.62:32979/upnp/dev/c3e2/desc"
DESC = ("<root><device><friendlyName>Oculus Quest2_4XVR</friendlyName><UDN>uuid:c3e2</UDN>"
        "<modelName>4XVR</modelName><serviceList><service>"
        "<serviceType>urn:schemas-upnp-org:service:AVTransport:1</serviceType>"
        "<controlURL>/svc/AVTransport/action</controlURL></service></serviceList></device></root>")


class _Resp:
    def __init__(self, body):
        self.body = body.encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestUnresponsiveRenderer(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        for p in (patch.object(D, "DLNA_KNOWN_FILE", os.path.join(self.td.name, "dlna-renderers.json")),
                  patch.object(D, "_known_dlna", None),
                  patch.object(D, "_candidate_source_ips", return_value=["192.0.2.1"]),
                  patch.object(D, "_ssdp_search", return_value={LOC})):
            p.start()
            self.addCleanup(p.stop)

    def test_seen_once_then_wedged_is_listed_unresponsive(self):
        with patch("urllib.request.urlopen", return_value=_Resp(DESC)):
            devs = D.discover_dlna_renderers(include_unresponsive=True)
        self.assertEqual([d["name"] for d in devs], ["Oculus Quest2_4XVR"])
        self.assertFalse(devs[0].get("unresponsive"))
        with open(D.DLNA_KNOWN_FILE) as f:
            self.assertIn("192.0.2.62", json.load(f))

        D._known_dlna = None                     # as after a daemon restart: read back from the file
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            listed = D.discover_dlna_renderers(include_unresponsive=True)
            plain = D.discover_dlna_renderers()
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0]["unresponsive"])
        self.assertEqual(listed[0]["control_url"], "")
        self.assertEqual(listed[0]["id"], "uuid:c3e2")       # same id: the popup keeps it selected
        self.assertEqual(plain, [])                          # the cast path's lookup never gets it

    def test_never_seen_and_wedged_is_not_invented(self):
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            self.assertEqual(D.discover_dlna_renderers(include_unresponsive=True), [])


if __name__ == "__main__":
    unittest.main()
