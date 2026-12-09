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

    def test_stream_resolves_tab_page_and_remuxes_hls_preview(self):
        # 1. Tab page URL (e.g. YouTube/Kick/Twitch) resolved via ResolverRegistry, preferring progressive MP4 on preview=1
        resolved_src = Source(
            protocol="hls",
            url="https://cdn.example/master.m3u8",
            auth=Auth(headers={"Referer": "https://www.youtube.com/"}),
            renditions=[
                Rendition(url="https://cdn.example/dash_1080.mp4", height=1080, id="137", audio="separate", audio_url="https://cdn.example/audio.m4a"),
                Rendition(url="https://cdn.example/prog_720.mp4", height=720, id="22", audio="muxed"),
            ],
            castable=True,
        )

        def mock_fetch_resolved(url, *args, **kwargs):
            if "prog_720.mp4" in url:
                return FetchResponse(200, {"Content-Type": "video/mp4", "Content-Length": "9"}, b"MP4BYTES!")
            return FetchResponse(200, {"Content-Type": "text/html"}, b"<html>page</html>")

        with patch("helper.streaming_lan_cast.resolvers.registry.ResolverRegistry.resolve", return_value=[resolved_src]) as m_res, \
             patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch_resolved):
            code, hdrs, body = self._req(
                "/stream?preview=1&url=" + urllib.parse.quote("https://www.youtube.com/watch?v=abc123")
            )
            self.assertTrue(m_res.called)
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("Content-Type"), "video/mp4")
            self.assertEqual(body, b"MP4BYTES!")

        # 2. HLS-only stream with preview=1 remuxes via ffmpeg to video/mp4
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        fake_proc.stdout = io.BytesIO(b"ftypmp42moofmdat" * 10)
        fake_proc.stderr = io.BytesIO(b"")

        def mock_fetch_m3u8(url, *args, **kwargs):
            return FetchResponse(200, {"Content-Type": "application/vnd.apple.mpegurl"}, b"#EXTM3U\n#EXTINF:4,\nseg0.ts\n")

        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch_m3u8), \
             patch("helper.streaming_lan_cast.control.server._ffmpeg_bin", return_value="/usr/bin/ffmpeg"), \
             patch("subprocess.Popen", return_value=fake_proc) as m_popen:
            code, hdrs, body = self._req(
                "/stream?preview=1&url=" + urllib.parse.quote("https://cdn.example/stream/master.m3u8")
            )
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("Content-Type"), "video/mp4")
            self.assertTrue(body.startswith(b"ftypmp42"))
            self.assertTrue(m_popen.called)

        # 3. Without ffmpeg, HLS playlist rewrites relative URIs through /stream
        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=mock_fetch_m3u8), \
             patch("helper.streaming_lan_cast.control.server._ffmpeg_bin", return_value=""):
            code, hdrs, body = self._req(
                "/stream?preview=1&url=" + urllib.parse.quote("https://cdn.example/stream/master.m3u8")
            )
            self.assertEqual(code, 200)
            text = body.decode("utf-8")
            self.assertIn("/stream?", text)
            self.assertIn("seg0.ts", urllib.parse.unquote(text))

    def test_extension_tab_playback_guards_in_popup_js(self):
        popup_js_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "extension",
            "popup.js",
        )
        with open(popup_js_path, "r", encoding="utf-8") as f:
            src = f.read()
        self.assertIn("function pickPlayableExtensionUrl", src)
        self.assertIn("function resetDetectedState", src)
        self.assertIn('q.set("preview", "1")', src)
        self.assertIn("async function buildExtensionPreviewSrc", src)
        self.assertIn('q.set("page_url", pageUrl)', src)
        self.assertIn("buildExtensionPreviewSrc(mediaUrl, resolvedTabUrl", src)
        self.assertIn("/^https?:\\/\\//i.test(rawCurr)", src)
        self.assertIn("async function playQueueInExtension", src)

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
