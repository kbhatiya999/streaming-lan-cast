"""Tests for Saved Playlists & Multiple Playlist Management, Import/Export, and Extension Tab Playback (/stream)."""

import http.server
import io
import json
import os
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.core.playlists import PlaylistStore
from helper.streaming_lan_cast.core.source import Auth, Rendition, Source
from helper.streaming_lan_cast.servers.fetch import FetchResponse
from helper.streaming_lan_cast.servers.media_server import (
    get_queue_items,
    save_queue_items,
    start_media_server,
    stop_media_server,
)


class TestSavedPlaylistsStore(unittest.TestCase):
    """Unit tests for PlaylistStore CRUD, validation, atomic writes, and JSON/M3U8 import/export."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.playlists_file = os.path.join(self.tmpdir.name, "playlists.json")
        self.store = PlaylistStore(path=self.playlists_file)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_dynamic_slc_home_resolution(self):
        with tempfile.TemporaryDirectory() as alt_home:
            with patch.dict(os.environ, {"SLC_HOME": alt_home}):
                dyn_store = PlaylistStore()
                self.assertEqual(dyn_store.path, os.path.join(alt_home, "playlists.json"))
                pl = dyn_store.create_playlist(
                    "Sandbox Playlist",
                    items=[{"url": "https://example.com/v1.mp4", "title": "V1", "duration": 90}],
                )
                self.assertEqual(pl["name"], "Sandbox Playlist")
                self.assertTrue(os.path.exists(os.path.join(alt_home, "playlists.json")))

    def test_crud_and_permissions(self):
        pl1 = self.store.create_playlist(
            "  VR Favorites  ",
            mode="append",
            items=[
                {
                    "url": "https://site.example/watch/1",
                    "media": "https://cdn.example/video1.mp4?token=1790000000-abc&amp;x=1",
                    "title": "Scene One",
                    "duration": 120.5,
                    "headers": {"Referer": "https://site.example/\r\nX-Injected: bad", "X-Custom": "ok"},
                },
                {
                    "url": "https://site.example/watch/2",
                    "media": "https://cdn.example/video2.mp4",
                    "title": "Scene Two",
                    "duration": 240,
                },
            ],
        )
        self.assertEqual(pl1["id"], "vr-favorites")
        self.assertEqual(pl1["name"], "VR Favorites")
        self.assertEqual(pl1["mode"], "append")
        self.assertEqual(pl1["item_count"], 2)
        self.assertEqual(pl1["total_duration"], 360.5)
        self.assertIn("&x=1", pl1["items"][0]["media"])
        self.assertNotIn("\r", pl1["items"][0]["headers"]["Referer"])
        self.assertNotIn("\n", pl1["items"][0]["headers"]["Referer"])

        # Verify 0600 permissions on playlists.json
        if os.name != "nt":
            mode = stat.S_IMODE(os.stat(self.playlists_file).st_mode)
            self.assertEqual(mode, 0o600)

        # Duplicate slug creates unique id
        pl2 = self.store.create_playlist("VR Favorites", mode="playlist", items=[])
        self.assertEqual(pl2["id"], "vr-favorites-2")
        self.assertEqual(pl2["mode"], "playlist")
        self.assertEqual(len(self.store.list_playlists()), 2)

        # Rename & update mode
        renamed = self.store.rename_playlist("vr-favorites", "Renamed VR")
        self.assertEqual(renamed["name"], "Renamed VR")
        updated = self.store.update_playlist("vr-favorites", mode="playlist")
        self.assertEqual(updated["mode"], "playlist")

        # Add, reorder, and remove items
        added = self.store.add_items("vr-favorites", [{"url": "https://cdn.example/video3.mp4", "title": "Scene Three"}])
        self.assertEqual(added["item_count"], 3)
        reordered = self.store.reorder_items("vr-favorites", [2, 0, 1])
        self.assertEqual([it["title"] for it in reordered["items"]], ["Scene Three", "Scene One", "Scene Two"])
        removed = self.store.remove_item("vr-favorites", 1)
        self.assertEqual([it["title"] for it in removed["items"]], ["Scene Three", "Scene Two"])

        # Duplicate playlist
        dup = self.store.duplicate_playlist("vr-favorites")
        self.assertEqual(dup["name"], "Renamed VR (Copy)")
        self.assertEqual(dup["item_count"], 2)

        # Delete
        self.assertTrue(self.store.delete_playlist("vr-favorites-2"))
        self.assertFalse(self.store.delete_playlist("nonexistent-id"))
        self.assertIsNone(self.store.get_playlist("vr-favorites-2"))

    def test_validation_rejects_bad_inputs(self):
        with self.assertRaises(ValueError):
            self.store.create_playlist("   ")
        with self.assertRaises(ValueError):
            self.store.create_playlist("Bad Mode", mode="shuffle")
        with self.assertRaises(ValueError):
            self.store.create_playlist("XSS", items=[{"url": "javascript:alert(1)"}])
        with self.assertRaises(ValueError):
            self.store.create_playlist("LocalFile", items=[{"media": "file:///etc/passwd"}])

    def test_json_export_and_import_collisions(self):
        self.store.create_playlist(
            "Bundle One",
            mode="playlist",
            items=[
                {
                    "url": "https://site.test/v1",
                    "media": "https://cdn.test/v1.mp4",
                    "title": "Clip 1",
                    "duration": 65.0,
                    "headers": {"Origin": "https://site.test", "Cookie": "sid=xyz"},
                }
            ],
        )
        bundle = self.store.export_json("bundle-one")
        self.assertEqual(bundle["version"], 1)
        self.assertEqual(len(bundle["playlists"]), 1)
        self.assertEqual(bundle["playlists"][0]["headers"] if "headers" in bundle["playlists"][0] else bundle["playlists"][0]["items"][0]["headers"]["Cookie"], "sid=xyz")

        # Import with collision=rename keeps both
        res_rename = self.store.import_data(json.dumps(bundle), fmt="json", collision="rename")
        self.assertEqual(res_rename["count"], 1)
        self.assertEqual(res_rename["imported"][0]["name"], "Bundle One (2)")
        self.assertEqual(len(self.store.list_playlists()), 2)

        # Import with collision=overwrite updates existing
        bundle["playlists"][0]["items"].append({"url": "https://cdn.test/v2.mp4", "title": "Clip 2", "duration": 30})
        res_over = self.store.import_data(bundle, fmt="json", collision="overwrite")
        self.assertEqual(res_over["count"], 1)
        self.assertEqual(self.store.get_playlist("bundle-one")["item_count"], 2)

        # Import with collision=skip skips existing
        res_skip = self.store.import_data(bundle, fmt="json", collision="skip")
        self.assertEqual(res_skip["count"], 0)
        self.assertEqual(res_skip["skipped"], ["Bundle One"])

        # Raw single playlist dict & malformed inputs
        raw_single = {"name": "Raw Single", "mode": "append", "items": [{"url": "https://cdn.test/raw.mp4"}]}
        res_single = self.store.import_data(json.dumps(raw_single), fmt="auto")
        self.assertEqual(res_single["imported"][0]["name"], "Raw Single")

        with self.assertRaises(ValueError):
            self.store.import_data("{not valid json", fmt="json")
        with self.assertRaises(ValueError):
            self.store.import_data({"version": 99, "playlists": []}, fmt="json")

    def test_m3u_export_and_import(self):
        self.store.create_playlist(
            "M3U Export",
            mode="append",
            items=[
                {"url": "https://cdn.test/one.mp4", "title": "First, Video", "duration": 120},
                {"url": "https://cdn.test/two.m3u8", "title": "Second Video", "duration": 45.5},
            ],
        )
        m3u_text = self.store.export_m3u("m3u-export")
        self.assertIn("#EXTM3U", m3u_text)
        self.assertIn("#PLAYLIST:M3U Export", m3u_text)
        self.assertIn("#EXTINF:120,First  Video", m3u_text)
        self.assertIn("https://cdn.test/one.mp4", m3u_text)
        self.assertIn("#EXTINF:45.5,Second Video", m3u_text)

        # Import an IPTV/extended M3U with attributes & BOM
        sample_m3u = (
            "\ufeff#EXTM3U\n"
            "#PLAYLIST:Night Mix\n"
            '#EXTINF:-1 tvg-id="ch1" group-title="VR",Live Channel\n'
            "https://stream.test/live.m3u8\n"
            "#EXTINF:300,Movie Clip\n"
            "https://stream.test/clip.mp4\n"
        )
        res = self.store.import_data(sample_m3u, fmt="auto")
        self.assertEqual(res["count"], 1)
        pl = res["imported"][0]
        self.assertEqual(pl["name"], "Night Mix")
        self.assertEqual(pl["item_count"], 2)
        self.assertEqual(pl["items"][0]["title"], "Live Channel")
        self.assertEqual(pl["items"][0]["duration"], 0.0)
        self.assertEqual(pl["items"][1]["title"], "Movie Clip")
        self.assertEqual(pl["items"][1]["duration"], 300.0)

        # Invalid M3U rejected
        with self.assertRaises(ValueError):
            self.store.import_data("#EXTM3U\n#EXTINF:10,NoURL\n", fmt="m3u")
        with self.assertRaises(ValueError):
            self.store.import_data("#EXTM3U\n#EXTINF:10,Bad\njavascript:alert(1)\n", fmt="m3u")


class TestControlServerPlaylistsAndStream(unittest.TestCase):
    """Integration tests against real HTTP RequestHandler for /playlists* and /stream."""

    @classmethod
    def setUpClass(cls):
        from helper.streaming_lan_cast.control.server import serve_control

        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.token = "test-playlist-token-123"
        cls.playlists_file = os.path.join(cls.tmpdir.name, "playlists.json")
        cls.queue_file = os.path.join(cls.tmpdir.name, "queue.json")
        cls.httpd = None
        cls.server_thread = None

        real_http_server = http.server.ThreadingHTTPServer

        def capture_server(addr, handler_cls):
            cls.httpd = real_http_server(("127.0.0.1", 0), handler_cls)
            cls.port = cls.httpd.server_address[1]
            return cls.httpd

        cls.patches = [
            patch("helper.streaming_lan_cast.core.playlists.PLAYLISTS_FILE", cls.playlists_file),
            patch("helper.streaming_lan_cast.servers.media_server.QUEUE_CACHE_FILE", cls.queue_file),
            patch("helper.streaming_lan_cast.control.server.ThreadingHTTPServer", side_effect=capture_server),
            patch("helper.streaming_lan_cast.control.server.AppLifecycle.bootstrap"),
            patch("helper.streaming_lan_cast.control.server.load_or_create_token", return_value=cls.token),
            patch("helper.streaming_lan_cast.control.server.load_cast_state", return_value={}),
            patch("helper.streaming_lan_cast.control.server.note_update_outcome"),
            patch("helper.streaming_lan_cast.servers.media_server.start_media_server"),
            patch("helper.streaming_lan_cast.servers.media_server.stop_media_server"),
            patch("helper.streaming_lan_cast.control.server.update_check_loop"),
            patch("helper.streaming_lan_cast.control.server._refresh_ytdlp_loop"),
            patch("helper.streaming_lan_cast.control.server._refresh_devices"),
            patch("helper.streaming_lan_cast.control.server.log"),
        ]
        started = []
        try:
            for p in cls.patches:
                p.start()
                started.append(p)
        except Exception:
            for p in reversed(started):
                p.stop()
            cls.tmpdir.cleanup()
            raise

        # Run serve_control on a background thread until cls.httpd is shut down in tearDownClass
        cls.ready = threading.Event()

        def _run():
            serve_control(port=0)

        # Wait until cls.httpd is created by hooking server.serve_forever
        orig_serve_forever = real_http_server.serve_forever

        def wrapped_serve_forever(self, *a, **kw):
            cls.ready.set()
            return orig_serve_forever(self, *a, **kw)

        cls.serve_patch = patch.object(real_http_server, "serve_forever", wrapped_serve_forever)
        cls.serve_patch.start()

        cls.server_thread = threading.Thread(target=_run, daemon=True)
        cls.server_thread.start()
        assert cls.ready.wait(timeout=5.0), "Control server failed to start"

    @classmethod
    def tearDownClass(cls):
        if cls.httpd is not None:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        if cls.server_thread is not None:
            cls.server_thread.join(timeout=3.0)
        cls.serve_patch.stop()
        for p in reversed(cls.patches):
            p.stop()
        cls.tmpdir.cleanup()

    def setUp(self):
        if os.path.exists(self.playlists_file):
            os.remove(self.playlists_file)
        if os.path.exists(self.queue_file):
            os.remove(self.queue_file)

    def _req(self, path, method="GET", json_body=None, raw_body=None, headers=None):
        hdrs = {"X-LanCast-Token": self.token}
        if headers:
            hdrs.update(headers)
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        elif raw_body is not None:
            data = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_playlists_http_lifecycle(self):
        # 1. Empty list initially
        code, _, raw = self._req("/playlists")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["playlists"], [])

        # 2. Save current queue via from_queue=1
        save_queue_items([
            {"url": "https://ex.com/a", "media": "https://cdn.ex/a.mp4", "title": "Alpha", "duration": 100},
            {"url": "https://ex.com/b", "media": "https://cdn.ex/b.mp4", "title": "Beta", "duration": 200},
        ], mode="append")
        code, _, raw = self._req("/playlists", method="POST", json_body={"name": "Queue Snap", "from_queue": True, "mode": "append"})
        self.assertEqual(code, 200)
        created = json.loads(raw)["playlist"]
        self.assertEqual(created["id"], "queue-snap")
        self.assertEqual(created["item_count"], 2)

        # 3. Get single playlist & rename
        code, _, raw = self._req("/playlists?id=queue-snap")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["playlist"]["name"], "Queue Snap")

        code, _, raw = self._req("/playlists/rename", method="POST", json_body={"id": "queue-snap", "name": "Renamed Snap"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["playlist"]["name"], "Renamed Snap")

        # 4. Export JSON and M3U8
        code, hdrs, raw = self._req("/playlists/export?id=queue-snap&format=json")
        self.assertEqual(code, 200)
        bundle = json.loads(raw)
        self.assertEqual(bundle["version"], 1)
        self.assertEqual(bundle["playlists"][0]["name"], "Renamed Snap")

        code, hdrs, raw = self._req("/playlists/export?id=queue-snap&format=m3u")
        self.assertEqual(code, 200)
        m3u_text = raw.decode("utf-8")
        self.assertIn("#EXTM3U", m3u_text)
        self.assertIn("https://cdn.ex/a.mp4", m3u_text)

        # 5. Import M3U8 & load into active queue
        code, _, raw = self._req(
            "/playlists/import",
            method="POST",
            json_body={
                "format": "m3u",
                "name": "Imported M3U",
                "mode": "playlist",
                "data": "#EXTM3U\n#EXTINF:55,Track X\nhttps://cdn.ex/x.mp4\n",
            },
        )
        self.assertEqual(code, 200)
        imp = json.loads(raw)
        self.assertEqual(imp["count"], 1)
        imp_id = imp["imported"][0]["id"]

        code, _, raw = self._req("/playlists/load", method="POST", json_body={"id": imp_id})
        self.assertEqual(code, 200)
        loaded = json.loads(raw)
        self.assertEqual(loaded["mode"], "playlist")
        self.assertEqual(loaded["count"], 1)
        q_items = get_queue_items()
        self.assertEqual(len(q_items), 1)
        self.assertEqual(q_items[0]["media"], "https://cdn.ex/x.mp4")

        # 6. Delete via DELETE /playlists and POST /playlists/delete
        code, _, raw = self._req(f"/playlists?id={imp_id}", method="DELETE")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["deleted"])

        code, _, raw = self._req("/playlists/delete", method="POST", json_body={"id": "queue-snap"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["playlists"], [])

    def test_dlna_media_server_exposes_saved_playlists_safely(self):
        save_queue_items([{"title": "Active One", "duration": 60, "url": "http://ex/q1.mp4", "media": "http://ex/q1.mp4"}])
        store = PlaylistStore(path=self.playlists_file)
        store.create_playlist(
            "Saved VR",
            mode="append",
            items=[{"title": "Saved Clip", "duration": 120, "url": "http://ex/s1.mp4", "media": "http://ex/s1.mp4"}],
        )
        ms = start_media_server(host_ip="127.0.0.1", port=43921)
        try:
            def _browse(obj_id):
                soap = (
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
                    "<s:Body><u:Browse xmlns:u=\"urn:schemas-upnp-org:service:ContentDirectory:1\">"
                    f"<ObjectID>{obj_id}</ObjectID><BrowseFlag>BrowseDirectChildren</BrowseFlag>"
                    "<Filter>*</Filter><StartingIndex>0</StartingIndex><RequestedCount>0</RequestedCount><SortCriteria></SortCriteria>"
                    "</u:Browse></s:Body></s:Envelope>"
                )
                req = urllib.request.Request(
                    f"http://127.0.0.1:{ms.port}/cds/action",
                    data=soap.encode("utf-8"),
                    headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPACTION": '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'},
                )
                return urllib.request.urlopen(req, timeout=3).read().decode("utf-8")

            root_xml = _browse("0")
            self.assertIn("Active Video Queue", root_xml)
            self.assertIn("Saved Playlists", root_xml)

            pls_xml = _browse("playlists")
            self.assertIn("Saved VR", pls_xml)

            pl_xml = _browse("pl_saved-vr")
            self.assertIn("Saved Clip", pl_xml)
            self.assertIn(f"http://127.0.0.1:{ms.port}/playlist/saved-vr/0/stream.mp4", pl_xml)
        finally:
            stop_media_server()

    def test_stream_head_200_and_206_range_handling(self):
        # Reject invalid/blob URLs cleanly
        code, _, _ = self._req("/stream?url=" + urllib.parse.quote("blob:https://youtube.com/123"))
        self.assertEqual(code, 400)

        # Upstream returning 200 OK without Content-Range even when browser sent Range: bytes=0-
        def mock_fetch_200(url, *args, **kwargs):
            return FetchResponse(200, {"Content-Type": "video/mp4", "Content-Length": "11"}, b"hello world")

        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch_200):
            code, hdrs, body = self._req(
                "/stream?url=" + urllib.parse.quote("https://cdn.example/video.mp4"),
                method="HEAD",
                headers={"Range": "bytes=0-"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("Content-Type"), "video/mp4")
            self.assertEqual(body, b"")

            code, hdrs, body = self._req(
                "/stream?url=" + urllib.parse.quote("https://cdn.example/video.mp4"),
                method="GET",
                headers={"Range": "bytes=0-"},
            )
            self.assertEqual(code, 200)
            self.assertEqual(body, b"hello world")

        # Upstream returning 206 Partial Content with Content-Range forwards 206
        def mock_fetch_206(url, *args, **kwargs):
            return FetchResponse(
                206,
                {"Content-Type": "video/mp4", "Content-Range": "bytes 0-4/11", "Content-Length": "5"},
                b"hello",
            )

        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch_206):
            code, hdrs, body = self._req(
                "/stream?url=" + urllib.parse.quote("https://cdn.example/video.mp4"),
                method="GET",
                headers={"Range": "bytes=0-4"},
            )
            self.assertEqual(code, 206)
            self.assertEqual(hdrs.get("Content-Range"), "bytes 0-4/11")
            self.assertEqual(body, b"hello")

    def test_stream_strips_the_picture_in_front_of_a_segment(self):
        png = (b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR" + bytes(17)
               + bytes(4) + b"IEND" + bytes(4))
        ts = (b"\x47" + bytes(187)) * 8

        def mock_fetch(url, *args, **kwargs):
            n = len(png) + len(ts)
            return FetchResponse(206, {"Content-Type": "image/png", "Content-Range": f"bytes 0-{n - 1}/{n}"},
                                 png + ts)

        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch):
            code, hdrs, body = self._req("/stream?url=" + urllib.parse.quote("https://cdn.example/seg0.image"))
        self.assertEqual(code, 200)
        self.assertEqual(body, ts)
        self.assertEqual(hdrs.get("Content-Type"), "video/mp2t")
        self.assertEqual(hdrs.get("Content-Length"), str(len(ts)))

    def test_preview_plan_resolves_progressive_and_hls_vod_without_empty_moov(self):
        # 1. Tab page URL resolved via ResolverRegistry -> progressive MP4 plan serves /preview/{sid}/media
        resolved_src = Source(
            protocol="hls",
            url="https://cdn.example/master.m3u8",
            auth=Auth(headers={"Referer": "https://www.youtube.com/"}),
            renditions=[
                Rendition(url="https://cdn.example/prog_720.mp4", height=720, id="22", audio="muxed"),
            ],
            castable=True,
        )

        def mock_fetch_resolved(url, *args, **kwargs):
            if "prog_720.mp4" in url:
                return FetchResponse(200, {"Content-Type": "video/mp4", "Content-Length": "9"}, b"MP4BYTES!")
            return FetchResponse(200, {"Content-Type": "text/html"}, b"<html>page</html>")

        with patch("helper.streaming_lan_cast.sites.youtube.inspect_youtube", return_value=None), \
             patch("helper.streaming_lan_cast.resolvers.registry.ResolverRegistry.resolve", return_value=[resolved_src]) as m_res, \
             patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch_resolved):
            code, hdrs, body = self._req(
                "/preview/plan",
                method="POST",
                json_body={"url": "https://www.youtube.com/watch?v=abc123", "page_url": "https://www.youtube.com/watch?v=abc123"},
            )
            self.assertTrue(m_res.called)
            self.assertEqual(code, 200)
            plan = json.loads(body.decode("utf-8"))
            self.assertEqual(plan["mode"], "progressive")
            self.assertEqual(plan["timeline_kind"], "vod")
            self.assertTrue(plan["media_url"].startswith(f"/preview/{plan['sid']}/media"))

            m_code, m_hdrs, m_body = self._req(plan["media_url"])
            self.assertEqual(m_code, 200)
            self.assertEqual(m_hdrs.get("Content-Type"), "video/mp4")
            self.assertEqual(m_body, b"MP4BYTES!")

            # Closing preview session releases it
            c_code, _, _ = self._req(f"/preview/{plan['sid']}/close", method="POST", json_body={})
            self.assertEqual(c_code, 200)
            g_code, _, _ = self._req(plan["media_url"])
            self.assertEqual(g_code, 404)

        # 2. HLS fMP4 VOD playlist plans as mse_hls_fmp4 with init_url + per-segment list (no ffmpeg empty_moov)
        fmp4_m3u8 = (
            b"#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:6\n"
            b"#EXT-X-MAP:URI=\"init.mp4\"\n"
            b"#EXTINF:6.0,\nseg0.m4s\n#EXTINF:6.0,\nseg1.m4s\n#EXT-X-ENDLIST\n"
        )
        # Minimal valid init box containing moov -> trak -> tkhd/mdhd/hdlr/stsd (avc1)
        avcc = b"\x00\x00\x00\x0c" + b"avcC" + bytes([1, 0x4D, 0x40, 0x1F])
        avc1 = (8 + 78 + len(avcc)).to_bytes(4, "big") + b"avc1" + bytes(78) + avcc
        stsd = (16 + len(avc1)).to_bytes(4, "big") + b"stsd" + bytes(4) + (1).to_bytes(4, "big") + avc1
        stbl = (8 + len(stsd)).to_bytes(4, "big") + b"stbl" + stsd
        minf = (8 + len(stbl)).to_bytes(4, "big") + b"minf" + stbl
        hdlr = (8 + 16).to_bytes(4, "big") + b"hdlr" + bytes(8) + b"vide" + bytes(4)
        mdhd = (8 + 24).to_bytes(4, "big") + b"mdhd" + bytes(12) + (90000).to_bytes(4, "big") + bytes(8)
        mdia = (8 + len(mdhd) + len(hdlr) + len(minf)).to_bytes(4, "big") + b"mdia" + mdhd + hdlr + minf
        tkhd = (8 + 24).to_bytes(4, "big") + b"tkhd" + bytes(12) + (1).to_bytes(4, "big") + bytes(8)
        trak = (8 + len(tkhd) + len(mdia)).to_bytes(4, "big") + b"trak" + tkhd + mdia
        init_fmp4 = (20).to_bytes(4, "big") + b"ftypmp42" + bytes(8) + (8 + len(trak)).to_bytes(4, "big") + b"moov" + trak

        def mock_fetch_fmp4_hls(url, *args, **kwargs):
            if url.endswith("master.m3u8"):
                return FetchResponse(200, {"Content-Type": "application/vnd.apple.mpegurl"}, fmp4_m3u8)
            if url.endswith("init.mp4"):
                return FetchResponse(200, {"Content-Type": "video/mp4"}, init_fmp4)
            return FetchResponse(200, {"Content-Type": "video/mp4"}, b"\x00\x00\x00\x10moof\x00\x00\x00\x08mdat")

        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch_fmp4_hls):
            code, _, body = self._req(
                "/preview/plan",
                method="POST",
                json_body={"url": "https://cdn.example/stream/master.m3u8"},
            )
            self.assertEqual(code, 200)
            plan = json.loads(body.decode("utf-8"))
            self.assertEqual(plan["mode"], "mse_hls_fmp4")
            self.assertEqual(plan["timeline_kind"], "vod")
            self.assertEqual(plan["duration"], 12.0)
            self.assertEqual(len(plan["tracks"]), 1)
            self.assertEqual(plan["tracks"][0]["id"], "av")
            self.assertTrue(plan["tracks"][0]["init_urls"]["0"].startswith(f"/preview/{plan['sid']}/init/av/0"))
            self.assertIn("{index}", plan["tracks"][0]["seg_url_template"])
            self.assertEqual(len(plan["tracks"][0]["segments"]), 2)
            self.assertIn("avc1.4d401f", plan["tracks"][0]["mime"])

            # /stream?preview=1 must refuse to stream bounded MSE VOD through an unseekable pipe
            s_code, s_hdrs, _ = self._req(
                "/stream?preview=1&url=" + urllib.parse.quote("https://cdn.example/stream/master.m3u8")
            )
            self.assertEqual(s_code, 409)
            self.assertEqual(s_hdrs.get("X-Slc-Reason"), "mse_required")

    def test_extension_tab_playback_guards_in_popup_js(self):
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root_dir, "extension", "popup.js"), "r", encoding="utf-8") as f:
            src = f.read()
        with open(os.path.join(root_dir, "extension", "mse-player.js"), "r", encoding="utf-8") as mf:
            mse_src = mf.read()
        self.assertIn("function pickPlayableExtensionUrl", src)
        self.assertIn("function resetDetectedState", src)
        self.assertIn("planPreviewStream", src)
        self.assertIn("attachMsePreview", src)
        self.assertIn("closePreviewOnServer", src)
        self.assertNotIn("enableVodBar", src)
        self.assertNotIn("VOD Timeline", src)
        self.assertIn("/^https?:\\/\\//i.test(rawCurr)", src)
        self.assertIn("async function playQueueInExtension", src)
        self.assertIn("X-Slc-Reason", mse_src)
        self.assertIn("v.mediaKeys", src)
        self.assertIn("tb.url.startsWith(selfUrl)", src)
        self.assertIn("grantTabBtn", src)
        self.assertIn("MediaSourceCtor.isTypeSupported", mse_src)

        bg_js_path = os.path.join(root_dir, "extension", "background.js")
        with open(bg_js_path, "r", encoding="utf-8") as bf:
            bg_src = bf.read()
        self.assertIn("const isManifest = /\\.(?:m3u8|mpd)(?:\\?|$)/i.test(nm);", bg_src)
        self.assertIn("push(null, nm, false, isManifest, false);", bg_src)

    def test_stream_drm_manifest_returns_451_and_non_drm_dash_plans_mse(self):
        drm_mpd = (
            b'<?xml version="1.0"?>'
            b'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011">'
            b'<Period><AdaptationSet contentType="video" height="720">'
            b'<ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" value="cenc"/>'
            b'</AdaptationSet></Period></MPD>'
        )
        drm_hls = b"#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI=\"skd://key\"\n#EXTINF:4,\nseg0.ts\n"
        clear_mpd = (
            b'<?xml version="1.0"?>'
            b'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT12S">'
            b'<Period><AdaptationSet contentType="video" mimeType="video/mp4" codecs="avc1.640028" height="720">'
            b'<Representation id="v1" bandwidth="1000000" height="720" width="1280">'
            b'<SegmentTemplate timescale="1" duration="6" initialization="v_init.mp4" media="v_$Number$.m4s" startNumber="1"/>'
            b'</Representation></AdaptationSet></Period></MPD>'
        )
        dynamic_mpd = (
            b'<?xml version="1.0"?>'
            b'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic">'
            b'<Period><AdaptationSet contentType="video"><Representation id="v1" bandwidth="1000000">'
            b'<SegmentTemplate media="seg_$Number$.m4s"/></Representation></AdaptationSet></Period></MPD>'
        )

        # 1. DRM DASH (.mpd with ContentProtection) -> 451 with CORS + X-Slc-Reason: drm on POST /preview/plan & /stream?preview=1
        def mock_fetch_drm_mpd(url, *args, **kwargs):
            return FetchResponse(200, {"Content-Type": "application/dash+xml"}, drm_mpd)

        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch_drm_mpd):
            code, hdrs, body = self._req("/preview/plan", method="POST", json_body={"url": "https://cdn.example/master.mpd"})
            low = {k.lower(): v for k, v in hdrs.items()}
            self.assertEqual(code, 451)
            self.assertEqual(low.get("x-slc-reason"), "drm")
            self.assertEqual(low.get("access-control-allow-origin"), "*")
            self.assertIn("DRM-protected", body.decode("utf-8"))

            code_s, hdrs_s, body_s = self._req(
                "/stream?preview=1&url=" + urllib.parse.quote("https://cdn.example/master.mpd"),
                method="HEAD",
            )
            low_s = {k.lower(): v for k, v in hdrs_s.items()}
            self.assertEqual(code_s, 451)
            self.assertEqual(low_s.get("x-slc-reason"), "drm")
            self.assertEqual(body_s, b"")

        # 2. DRM HLS (SAMPLE-AES) -> 451
        def mock_fetch_drm_hls(url, *args, **kwargs):
            return FetchResponse(200, {"Content-Type": "application/vnd.apple.mpegurl"}, drm_hls)

        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch_drm_hls):
            code, hdrs, _ = self._req("/preview/plan", method="POST", json_body={"url": "https://cdn.example/drm.m3u8"})
            self.assertEqual(code, 451)
            self.assertEqual({k.lower(): v for k, v in hdrs.items()}.get("x-slc-reason"), "drm")

        # 3. Unencrypted static DASH (.mpd) -> plans as mse_dash (VOD) with real init & segments
        def mock_fetch_clear_mpd(url, *args, **kwargs):
            if url.endswith("clear.mpd"):
                return FetchResponse(200, {"Content-Type": "application/dash+xml"}, clear_mpd)
            if url.endswith("v_init.mp4"):
                return FetchResponse(200, {"Content-Type": "video/mp4"}, b"\x00\x00\x00\x14ftypmp42\x00\x00\x00\x00mp42\x00\x00\x00\x08moov")
            return FetchResponse(200, {"Content-Type": "video/mp4"}, b"\x00\x00\x00\x08moof")

        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch_clear_mpd):
            code, _, body = self._req("/preview/plan", method="POST", json_body={"url": "https://cdn.example/clear.mpd"})
            self.assertEqual(code, 200)
            plan = json.loads(body.decode("utf-8"))
            self.assertEqual(plan["mode"], "mse_dash")
            self.assertEqual(plan["timeline_kind"], "vod")
            self.assertEqual(plan["duration"], 12.0)
            self.assertEqual(len(plan["tracks"][0]["segments"]), 2)

        # 4. Dynamic DASH (<MPD type="dynamic">) -> plans as live
        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch",
                   return_value=FetchResponse(200, {"Content-Type": "application/dash+xml"}, dynamic_mpd)):
            code_d, _, body_d = self._req("/preview/plan", method="POST", json_body={"url": "https://cdn.example/live.mpd"})
            self.assertEqual(code_d, 200)
            plan_d = json.loads(body_d.decode("utf-8"))
            self.assertEqual(plan_d["mode"], "live")
            self.assertEqual(plan_d["timeline_kind"], "live")
            self.assertEqual(plan_d["duration"], 0.0)

    def test_stream_dummy_and_fallback_dummy_return_white_mp4(self):
        dummy_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom\x00\x00\x00\x08free"
        with patch("helper.streaming_lan_cast.servers.mp4_hls_slicer.generate_white_mp4_bytes", return_value=dummy_mp4) as m_gen:
            code, hdrs, body = self._req("/stream?dummy=1&dur=2")
            self.assertEqual(code, 200)
            low = {k.lower(): v for k, v in hdrs.items()}
            self.assertEqual(low.get("content-type"), "video/mp4")
            self.assertEqual(low.get("x-slc-dummy"), "1")
            self.assertEqual(body, dummy_mp4)
            self.assertTrue(m_gen.called)

        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=RuntimeError("dead")), \
             patch("helper.streaming_lan_cast.servers.mp4_hls_slicer.generate_white_mp4_bytes", return_value=dummy_mp4) as m_gen2:
            code, hdrs, body = self._req(
                "/stream?fallback_dummy=1&url=" + urllib.parse.quote("http://127.0.0.1:9/dead.mp4")
            )
            self.assertEqual(code, 200)
            low = {k.lower(): v for k, v in hdrs.items()}
            self.assertEqual(low.get("content-type"), "video/mp4")
            self.assertEqual(low.get("x-slc-dummy"), "1")
            self.assertEqual(body, dummy_mp4)
            self.assertTrue(m_gen2.called)


if __name__ == "__main__":
    unittest.main()
