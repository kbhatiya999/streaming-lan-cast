"""Unit and integration tests for the DLNA MediaServer ContentDirectoryService."""

import html
import json
import os
import tempfile
import unittest
import urllib.request

from streaming_lan_cast.config import QUEUE_CACHE_FILE
from streaming_lan_cast.servers.media_server import (
    DlnaMediaServer,
    get_queue_items,
    save_queue_items,
    start_media_server,
    stop_media_server,
)


class TestMediaServer(unittest.TestCase):
    """Test MediaServer description, SOAP Browse, and queue caching."""

    @classmethod
    def setUpClass(cls):
        cls.orig_queue_content = None
        if os.path.exists(QUEUE_CACHE_FILE):
            try:
                with open(QUEUE_CACHE_FILE, "r", encoding="utf-8") as f:
                    cls.orig_queue_content = f.read()
            except Exception:
                pass

        cls.test_items = [
            {"title": "Video Alpha", "duration": 600.0, "url": "http://test.com/a.mp4", "media": "http://test.com/a.mp4"},
            {"title": "Video Beta", "duration": 1200.0, "url": "http://test.com/b.mp4", "media": "http://test.com/b.mp4"},
        ]
        save_queue_items(cls.test_items)
        cls.port = 43919
        cls.server = start_media_server(host_ip="127.0.0.1", port=cls.port)

    @classmethod
    def tearDownClass(cls):
        stop_media_server()
        if cls.orig_queue_content is not None:
            try:
                with open(QUEUE_CACHE_FILE, "w", encoding="utf-8") as f:
                    f.write(cls.orig_queue_content)
            except Exception:
                pass
        elif os.path.exists(QUEUE_CACHE_FILE):
            try:
                os.remove(QUEUE_CACHE_FILE)
            except OSError:
                pass

    def test_device_description(self):
        url = f"http://127.0.0.1:{self.port}/desc.xml"
        resp = urllib.request.urlopen(url, timeout=3).read().decode("utf-8")
        self.assertIn("Streaming LAN Cast (Queue)", resp)
        self.assertIn("urn:schemas-upnp-org:service:ContentDirectory:1", resp)
        self.assertIn("urn:schemas-upnp-org:service:ConnectionManager:1", resp)

    def test_cds_scpd(self):
        url = f"http://127.0.0.1:{self.port}/cds.xml"
        resp = urllib.request.urlopen(url, timeout=3).read().decode("utf-8")
        self.assertIn("<name>Browse</name>", resp)
        self.assertIn("<name>GetSystemUpdateID</name>", resp)

    def test_soap_browse_root_children(self):
        soap_req = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
<s:Body>
<u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">
<ObjectID>0</ObjectID>
<BrowseFlag>BrowseDirectChildren</BrowseFlag>
<Filter>*</Filter>
<StartingIndex>0</StartingIndex>
<RequestedCount>0</RequestedCount>
<SortCriteria></SortCriteria>
</u:Browse>
</s:Body>
</s:Envelope>"""
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/cds/action",
            data=soap_req.encode("utf-8"),
            headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'},
        )
        resp = urllib.request.urlopen(req, timeout=3).read().decode("utf-8")
        self.assertIn("BrowseResponse", resp)
        self.assertIn("Active Video Queue", resp)
        self.assertIn("Video Alpha", resp)
        self.assertIn("Video Beta", resp)
        self.assertIn(f"http://127.0.0.1:{self.port}/media/0/stream.mp4", resp)

    def test_soap_browse_queue_container(self):
        soap_req = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
<s:Body>
<u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">
<ObjectID>queue</ObjectID>
<BrowseFlag>BrowseDirectChildren</BrowseFlag>
<Filter>*</Filter>
<StartingIndex>0</StartingIndex>
<RequestedCount>0</RequestedCount>
<SortCriteria></SortCriteria>
</u:Browse>
</s:Body>
</s:Envelope>"""
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/cds/action",
            data=soap_req.encode("utf-8"),
            headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'},
        )
        resp = urllib.request.urlopen(req, timeout=3).read().decode("utf-8")
        self.assertIn("BrowseResponse", resp)
        self.assertIn("Video Alpha", resp)
        self.assertIn("Video Beta", resp)


if __name__ == "__main__":
    unittest.main()
