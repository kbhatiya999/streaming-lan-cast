"""Comprehensive tests for source-type-native browser preview (ISOBMFF, MPD, TS->fMP4, AES fMP4, MSE JS)."""

import functools
import http.server
import io
import json
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from helper.streaming_lan_cast.core.orchestrator import cast_session
from helper.streaming_lan_cast.core.session import DeviceCaps
from helper.streaming_lan_cast.core.source import Source, Timeline
from helper.streaming_lan_cast.media.probe import classify_url, probe
from helper.streaming_lan_cast.preview.isobmff import (
    extract_mp4_codecs,
    parse_sidx,
    probe_isobmff_dash,
    read_init_tracks,
    rewrite_moof_tfdt,
)
from helper.streaming_lan_cast.preview.mpd import parse_mpd_manifest
from helper.streaming_lan_cast.preview.planner import (
    create_preview_plan,
    serve_preview_init,
    serve_preview_segment,
)
from helper.streaming_lan_cast.servers.fetch import FetchResponse
from helper.streaming_lan_cast.servers.manifest import ManifestAST
from helper.streaming_lan_cast.utils import _ffmpeg_bin


def _box(typ: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), typ) + payload


def _build_minimal_init(codec: str = "avc1", timescale: int = 90000, track_id: int = 1) -> bytes:
    if codec == "avc1":
        cfg = _box(b"avcC", bytes([1, 0x4D, 0x40, 0x1F]))
        entry = _box(b"avc1", bytes(78) + cfg)
        htype = b"vide"
    elif codec == "av01":
        cfg = _box(b"av1C", bytes([0x81, (0 << 5) | 8, 0x00, 0x00]))
        entry = _box(b"av01", bytes(78) + cfg)
        htype = b"vide"
    else:
        esds = _box(b"esds", bytes(4) + b"\x05\x02\x12\x10\x00")
        entry = _box(b"mp4a", bytes(28) + esds)
        htype = b"soun"
    stsd = _box(b"stsd", bytes(4) + struct.pack(">I", 1) + entry)
    stbl = _box(b"stbl", stsd)
    minf = _box(b"minf", stbl)
    hdlr = _box(b"hdlr", bytes(8) + htype + bytes(4))
    mdhd = _box(b"mdhd", bytes(12) + struct.pack(">I", timescale) + bytes(8))
    mdia = _box(b"mdia", mdhd + hdlr + minf)
    tkhd = _box(b"tkhd", bytes(12) + struct.pack(">I", track_id) + bytes(8))
    trak = _box(b"trak", tkhd + mdia)
    return _box(b"ftyp", b"iso6" + bytes(8)) + _box(b"moov", trak)


def _build_moof(track_id: int, tfdt_val: int, version: int = 1) -> bytes:
    tfhd = _box(b"tfhd", bytes(4) + struct.pack(">I", track_id))
    if version == 1:
        tfdt = _box(b"tfdt", bytes([1, 0, 0, 0]) + struct.pack(">Q", tfdt_val))
    else:
        tfdt = _box(b"tfdt", bytes(4) + struct.pack(">I", tfdt_val))
    traf = _box(b"traf", tfhd + tfdt)
    return _box(b"moof", traf)


def _read_first_tfdt(frag: bytes):
    off, n = 0, len(frag)
    while off + 8 <= n:
        sz = int.from_bytes(frag[off:off + 4], "big")
        typ = frag[off + 4:off + 8]
        if sz < 8 or off + sz > n:
            break
        if typ == b"moof":
            moof_end = off + sz
            c = off + 8
            while c + 8 <= moof_end:
                csz = int.from_bytes(frag[c:c + 4], "big")
                ctyp = frag[c + 4:c + 8]
                if ctyp == b"traf":
                    tend = c + csz
                    tc = c + 8
                    while tc + 8 <= tend:
                        tsz = int.from_bytes(frag[tc:tc + 4], "big")
                        ttyp = frag[tc + 4:tc + 8]
                        if ttyp == b"tfdt" and tc + 12 <= tend:
                            ver = frag[tc + 8]
                            if ver == 1:
                                return int.from_bytes(frag[tc + 12:tc + 20], "big")
                            return int.from_bytes(frag[tc + 12:tc + 16], "big")
                        tc += tsz
                c += csz
        off += sz
    return None


def _aes_encrypt_cbc(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """Encrypt with AES-128-CBC + PKCS7 via openssl or cryptography/Crypto."""
    try:
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        padder = padding.PKCS7(128).padder()
        padded = padder.update(plaintext) + padder.finalize()
        enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        return enc.update(padded) + enc.finalize()
    except ImportError:
        proc = subprocess.run(
            ["openssl", "enc", "-aes-128-cbc", "-K", key.hex(), "-iv", iv.hex()],
            input=plaintext,
            capture_output=True,
            check=True,
        )
        return proc.stdout


class TestPreviewIsobmff(unittest.TestCase):
    def test_parse_sidx_v0_and_v1_with_first_offset(self):
        # v0 with first_offset=100, two refs (size=500 dur=90000, size=700 dur=180000)
        refs = struct.pack(">III", 500, 90000, 0) + struct.pack(">III", 700, 180000, 0)
        sidx_v0 = _box(b"sidx", bytes(4) + struct.pack(">IIIIHH", 1, 90000, 0, 100, 0, 2) + refs)
        p0 = parse_sidx(sidx_v0, 0)
        self.assertIsNotNone(p0)
        self.assertEqual(p0["first_offset"], 100)
        self.assertAlmostEqual(p0["duration_s"], 3.0)
        self.assertEqual(p0["segments"][0]["offset"], len(sidx_v0) + 100)
        self.assertEqual(p0["segments"][0]["end"], len(sidx_v0) + 100 + 500 - 1)
        self.assertEqual(p0["segments"][1]["offset"], len(sidx_v0) + 100 + 500)
        self.assertAlmostEqual(p0["segments"][1]["start_s"], 1.0)

        # v1 with 64-bit earliest=90000 & first_offset=32
        sidx_v1 = _box(
            b"sidx",
            bytes([1, 0, 0, 0]) + struct.pack(">IIQQHH", 1, 90000, 90000, 32, 0, 1) + struct.pack(">III", 256, 45000, 0),
        )
        p1 = parse_sidx(sidx_v1, 0)
        self.assertIsNotNone(p1)
        self.assertEqual(p1["earliest_presentation_time"], 90000)
        self.assertEqual(p1["segments"][0]["offset"], len(sidx_v1) + 32)
        self.assertAlmostEqual(p1["segments"][0]["duration_s"], 0.5)

    def test_probe_isobmff_dash_beyond_512kb_and_codecs(self):
        init_av1 = _build_minimal_init("av01", 90000, 1)
        codecs_av1 = extract_mp4_codecs(init_av1)
        self.assertEqual(codecs_av1.get("video"), "av01.0.08M.08")

        init_mp4a = _build_minimal_init("mp4a", 48000, 2)
        self.assertEqual(extract_mp4_codecs(init_mp4a).get("audio"), "mp4a.40.2")

        # Put free padding forcing sidx past 600 KB (> 512 KB!)
        init = _build_minimal_init("avc1", 90000, 1)
        pad_sz = 620_000 - len(init)
        filler = _box(b"free", bytes(pad_sz - 8))
        sidx = _box(
            b"sidx",
            bytes(4) + struct.pack(">IIIIHH", 1, 90000, 0, 0, 0, 1) + struct.pack(">III", 1024, 90000, 0),
        )
        blob = init + filler + sidx + bytes(1024)

        ranges_seen = []

        def _fake_fetch(url, headers=None, range_header=None, **kw):
            rng = range_header or (headers or {}).get("Range") or ""
            ranges_seen.append(rng)
            s = rng.replace("bytes=", "").split("-")
            a, b = int(s[0]), int(s[1])
            return FetchResponse(206, {"Content-Range": f"bytes {a}-{min(b, len(blob)-1)}/{len(blob)}"}, blob[a:b + 1])

        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=_fake_fetch):
            probed = probe_isobmff_dash("https://cdn.example/long.mp4")

        self.assertIsNotNone(probed)
        self.assertEqual(probed["codecs"].get("video"), "avc1.4d401f")
        self.assertGreater(len(ranges_seen), 2)
        self.assertEqual(probed["sidx"]["segments"][0]["size"], 1024)

    def test_rewrite_moof_tfdt_v0_v1_and_track_id_remap(self):
        frag_v1 = _build_moof(track_id=1, tfdt_val=0, version=1) + _box(b"mdat", b"DATA")
        rebased = rewrite_moof_tfdt(frag_v1, {1: 180000}, remap_track_ids={1: 7})
        self.assertEqual(_read_first_tfdt(rebased), 180000)

        frag_v0 = _build_moof(track_id=2, tfdt_val=48000, version=0) + _box(b"mdat", b"A")
        rebased0 = rewrite_moof_tfdt(frag_v0, {2: 96000})
        self.assertEqual(_read_first_tfdt(rebased0), 144000)


class TestPreviewMpdParser(unittest.TestCase):
    def test_segment_template_timeline_and_codec_selection(self):
        mpd = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT20S">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4">
      <Representation id="av1" bandwidth="1500000" height="1080" codecs="av01.0.08M.08">
        <SegmentTemplate timescale="1000" initialization="v_av1_init.mp4" media="v_av1_$Time$.m4s">
          <SegmentTimeline><S t="0" d="5000" r="3"/></SegmentTimeline>
        </SegmentTemplate>
      </Representation>
      <Representation id="avc" bandwidth="2500000" height="1080" codecs="avc1.640028">
        <SegmentTemplate timescale="1000" initialization="v_avc_init.mp4" media="v_avc_$Time$.m4s">
          <SegmentTimeline><S t="0" d="5000" r="3"/></SegmentTimeline>
        </SegmentTemplate>
      </Representation>
    </AdaptationSet>
    <AdaptationSet contentType="audio" mimeType="audio/mp4">
      <Representation id="a1" bandwidth="128000" codecs="mp4a.40.2">
        <SegmentTemplate timescale="1000" duration="10000" initialization="a_init.mp4" media="a_$Number$.m4s" startNumber="1"/>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""
        # When browser lacks AV1 support, H.264 representation is chosen cleanly
        res_no_av1 = parse_mpd_manifest(mpd, "https://cdn.example/m.mpd", supported_codecs=['video/mp4; codecs="avc1.640028"'])
        self.assertTrue(res_no_av1["ok"])
        vtr = next(t for t in res_no_av1["tracks"] if t["id"] == "video")
        self.assertEqual(vtr["codecs"], "avc1.640028")
        self.assertEqual(len(vtr["spec"]["segments"]), 4)
        self.assertEqual(vtr["spec"]["segments"][2]["url"], "https://cdn.example/v_avc_10000.m4s")
        atr = next(t for t in res_no_av1["tracks"] if t["id"] == "audio")
        self.assertEqual(len(atr["spec"]["segments"]), 2)
        self.assertEqual(atr["spec"]["segments"][1]["url"], "https://cdn.example/a_2.m4s")

    def test_segment_list_and_base_and_drm_and_dynamic(self):
        mpd_list = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT6S">
  <Period>
    <AdaptationSet contentType="video" mimeType="video/mp4" codecs="avc1.4d401f">
      <Representation id="v1" bandwidth="800000">
        <BaseURL>video.mp4</BaseURL>
        <SegmentList timescale="1" duration="3">
          <Initialization sourceURL="video.mp4" range="0-499"/>
          <SegmentURL media="video.mp4" mediaRange="500-999"/>
          <SegmentURL media="video.mp4" mediaRange="1000-1499"/>
        </SegmentList>
      </Representation>
    </AdaptationSet>
  </Period>
</MPD>"""
        parsed = parse_mpd_manifest(mpd_list, "https://cdn.example/vod.mpd")
        self.assertTrue(parsed["ok"])
        spec = parsed["tracks"][0]["spec"]
        self.assertEqual(spec["kind"], "list")
        self.assertEqual(spec["init_range"], (0, 499))
        self.assertEqual(spec["segments"][1]["range"], (1000, 1499))

        mpd_base = """<?xml version="1.0"?>
<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" mediaPresentationDuration="PT10S">
  <Period><AdaptationSet contentType="video" mimeType="video/mp4">
    <Representation id="v1" bandwidth="800000"><BaseURL>track.mp4</BaseURL><SegmentBase indexRange="200-299"/></Representation>
  </AdaptationSet></Period>
</MPD>"""
        parsed_base = parse_mpd_manifest(mpd_base, "https://cdn.example/base.mpd")
        self.assertEqual(parsed_base["tracks"][0]["spec"]["kind"], "base")
        self.assertEqual(parsed_base["tracks"][0]["spec"]["media_url"], "https://cdn.example/track.mp4")

        mpd_drm = '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period><AdaptationSet><ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/></AdaptationSet></Period></MPD>'
        self.assertTrue(parse_mpd_manifest(mpd_drm, "https://x/drm.mpd")["drm"])

        mpd_dyn = '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="dynamic"><Period/></MPD>'
        self.assertTrue(parse_mpd_manifest(mpd_dyn, "https://x/live.mpd")["is_live"])


class TestManifestAstAndHlsFmp4Aes(unittest.TestCase):
    def test_manifest_ast_per_segment_map_tag_across_discontinuity(self):
        pl = (
            "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:6\n"
            '#EXT-X-MAP:URI="init0.mp4",BYTERANGE="100@0"\n'
            "#EXT-X-BYTERANGE:200@100\nseg0.m4s\n"
            "#EXT-X-DISCONTINUITY\n"
            '#EXT-X-MAP:URI="init1.mp4"\n'
            "#EXTINF:5.0,\nseg1.m4s\n#EXT-X-ENDLIST\n"
        )
        ast = ManifestAST.from_string(pl)
        self.assertEqual(len(ast.segments), 2)
        self.assertIsNotNone(ast.segments[0].map_tag)
        self.assertEqual(ast.segments[0].map_tag.attrs.get("URI"), "init0.mp4")
        self.assertIsNotNone(ast.segments[1].map_tag)
        self.assertEqual(ast.segments[1].map_tag.attrs.get("URI"), "init1.mp4")

    def test_hls_fmp4_aes128_decryption_and_ended_live_init_offset(self):
        key = b"\x01\x23\x45\x67\x89\xab\xcd\xef" * 2
        iv = (1).to_bytes(16, "big")
        init_bytes = _build_minimal_init("avc1", 90000, 1)
        # Ended-live starts with large tfdt (e.g. 100s = 9_000_000 ticks at 90 kHz)
        plain_seg0 = _build_moof(track_id=1, tfdt_val=9_000_000, version=1) + _box(b"mdat", b"ENC_TEST_MEDIA")
        enc_seg0 = _aes_encrypt_cbc(key, iv, plain_seg0)
        pl = (
            "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:1\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="https://cdn.example/key.bin"\n'
            '#EXT-X-MAP:URI="https://cdn.example/init.mp4"\n'
            "#EXTINF:6.0,\nhttps://cdn.example/seg0.m4s\n#EXT-X-ENDLIST\n"
        )

        def _fake_fetch(url, *a, **kw):
            if url.endswith("vod.m3u8"):
                return FetchResponse(200, {"Content-Type": "application/vnd.apple.mpegurl"}, pl.encode("utf-8"))
            if url.endswith("init.mp4"):
                return FetchResponse(200, {"Content-Type": "video/mp4"}, init_bytes)
            if url.endswith("key.bin"):
                return FetchResponse(200, {"Content-Type": "application/octet-stream"}, key)
            if url.endswith("seg0.m4s"):
                rng = kw.get("range_header") or (kw.get("headers") or {}).get("Range")
                if rng == "bytes=0-16383":
                    return FetchResponse(206, {"Content-Range": f"bytes 0-{len(enc_seg0)-1}/{len(enc_seg0)}"}, enc_seg0)
                return FetchResponse(200, {"Content-Type": "video/mp4"}, enc_seg0)
            return FetchResponse(404, {}, b"")

        class _FakeHandler:
            command = "GET"
            headers = {}
            def __init__(self):
                self.status = None
                self.hdrs = {}
                self.wfile = io.BytesIO()
            def send_response(self, code):
                self.status = code
            def send_header(self, k, v):
                self.hdrs[k.lower()] = v
            def _send_stream_cors(self):
                pass
            def end_headers(self):
                pass
            def _send_stream_error(self, code, msg, reason=""):
                self.status = code

        with patch("helper.streaming_lan_cast.servers.fetch.FetchClient.fetch", side_effect=_fake_fetch):
            sess = create_preview_plan("https://cdn.example/vod.m3u8")
            self.assertEqual(sess.mode, "mse_hls_fmp4")
            self.assertEqual(sess.timeline_kind, "vod")
            plan = sess.to_plan_dict()
            # Ended-live positive tfdt (100.0s) produces negative timestampOffset normalization (-100.0)
            self.assertAlmostEqual(plan["tracks"][0]["init_offsets"]["0"], -100.0, places=2)

            h = _FakeHandler()
            serve_preview_segment(h, sess.sid, "av", 0)
            self.assertEqual(h.status, 200)
            self.assertEqual(h.wfile.getvalue(), plain_seg0)
            sess.close()


class TestLiveTsTransmuxAndSeek(unittest.TestCase):
    def test_real_ffmpeg_hls_ts_vod_transmux_and_seek_tfdt(self):
        ff = _ffmpeg_bin()
        if not ff:
            self.skipTest("ffmpeg not installed on PATH")

        with tempfile.TemporaryDirectory() as td:
            m3u8_path = os.path.join(td, "vod.m3u8")
            cmd = [
                ff, "-nostdin", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=25:d=4",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=4",
                "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-g", "50",
                "-c:a", "aac", "-b:a", "64k",
                "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod",
                "-hls_segment_filename", os.path.join(td, "seg%d.ts"),
                m3u8_path,
            ]
            subprocess.run(cmd, check=True, timeout=30)

            handler_cls = functools.partial(http.server.SimpleHTTPRequestHandler, directory=td)
            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                sess = create_preview_plan(f"http://127.0.0.1:{port}/vod.m3u8")
                self.assertEqual(sess.mode, "mse_hls_ts")
                self.assertEqual(sess.timeline_kind, "vod")
                self.assertGreaterEqual(sess.duration, 3.0)
                segs = sess.tracks["av"].segments
                self.assertGreaterEqual(len(segs), 2)

                class _Cap:
                    command = "GET"
                    headers = {}
                    def __init__(self):
                        self.status = None
                        self.wfile = io.BytesIO()
                    def send_response(self, c):
                        self.status = c
                    def send_header(self, k, v):
                        pass
                    def _send_stream_cors(self):
                        pass
                    def end_headers(self):
                        pass
                    def _send_stream_error(self, c, m, reason=""):
                        self.status = c

                # Seek straight to seg 1 BEFORE fetching seg 0
                h_init = _Cap()
                serve_preview_init(h_init, sess.sid, "av", "0")
                self.assertEqual(h_init.status, 200)
                tracks = read_init_tracks(h_init.wfile.getvalue())
                self.assertTrue(tracks)
                v_tid = next(iter(tracks))
                v_ts = tracks[v_tid][1]

                h1 = _Cap()
                serve_preview_segment(h1, sess.sid, "av", 1)
                h0 = _Cap()
                serve_preview_segment(h0, sess.sid, "av", 0)
                self.assertEqual((h0.status, h1.status), (200, 200))

                tfdt0 = _read_first_tfdt(h0.wfile.getvalue())
                tfdt1 = _read_first_tfdt(h1.wfile.getvalue())
                self.assertIsNotNone(tfdt0)
                self.assertIsNotNone(tfdt1)
                self.assertGreater(tfdt1, tfdt0)
                delta_s = (tfdt1 - tfdt0) / v_ts
                self.assertGreater(delta_s, 1.5)
                self.assertLess(delta_s, 2.8)
                sess.close()
            finally:
                httpd.shutdown()
                httpd.server_close()


class TestCoreOntologyUnlive(unittest.TestCase):
    def test_classify_url_unreadable_manifests_are_unknown(self):
        with patch("helper.streaming_lan_cast.media.probe.fetch_playlist", return_value=None):
            proto_h, vod_h, ext_h, ll_h = classify_url("https://cdn.example/stream.m3u8", {}, probe_live=True)
            self.assertEqual(proto_h, "hls")
            self.assertIsNone(vod_h)
            self.assertFalse(ll_h)

            proto_d, vod_d, _, _ = classify_url("https://cdn.example/video.mpd", {}, probe_live=True)
            self.assertEqual(proto_d, "dash")
            self.assertIsNone(vod_d)

    def test_probe_dash_mpd_uses_duration_and_unknown_when_unreadable(self):
        mpd_vod = '<MPD mediaPresentationDuration="PT1M30S"><Period/></MPD>'
        with patch("helper.streaming_lan_cast.media.probe.fetch_playlist", return_value=mpd_vod):
            s = probe(["https://cdn.example/vod.mpd"], {}, probe_media=True, guess=False)
            self.assertIsNotNone(s)
            self.assertTrue(s.is_vod)
            self.assertAlmostEqual(s.timeline.duration, 90.0)

        with patch("helper.streaming_lan_cast.media.probe.fetch_playlist", return_value=None):
            s_unk = probe(["https://cdn.example/unk.mpd"], {}, probe_media=True, guess=False)
            self.assertIsNotNone(s_unk)
            self.assertEqual(s_unk.timeline.kind, "unknown")

    def test_orchestrator_fallback_pipe_does_not_force_live(self):
        vod_src = Source(protocol="file", url="https://cdn.example/movie.mp4", timeline=Timeline(kind="vod", duration=120.0))
        seen_ctx = []

        def fake_run(ctx, pin):
            seen_ctx.append(ctx)
            return None

        def _make_args(src_obj):
            a = MagicMock()
            a.url = "https://cdn.example/movie.mp4"
            a.media_url = "https://cdn.example/movie.mp4"
            a.strategy = ""
            a.quality = "best"
            a.title = "T"
            a.source = ""
            a.source_obj = src_obj
            a.handoff = {"rendition": "mp4", "target": "https://cdn.example/movie.mp4"}
            a.fallback_media = ""
            a.dvr_media = ""
            a.add_header = []
            a.params = ""
            a.port = 8080
            a.cast = False
            a.tv = "TV"
            return a

        with patch("helper.streaming_lan_cast.core.orchestrator.run_strategy", side_effect=fake_run):
            cast_session(_make_args(vod_src), "127.0.0.1", DeviceCaps(can_hls=True), tv="TV")
        self.assertGreaterEqual(len(seen_ctx), 2)
        self.assertEqual(seen_ctx[-1].src.protocol, "pipe")
        self.assertTrue(seen_ctx[-1].src.is_vod)

        unk_src = Source(protocol="hls", url="https://cdn.example/unk.m3u8", timeline=Timeline(kind="unknown"))
        seen_unk = []

        def fake_run2(ctx, pin):
            seen_unk.append(ctx)
            return None

        with patch("helper.streaming_lan_cast.core.orchestrator.run_strategy", side_effect=fake_run2):
            cast_session(_make_args(unk_src), "127.0.0.1", DeviceCaps(can_hls=True), tv="TV")
        self.assertGreaterEqual(len(seen_unk), 2)
        self.assertEqual(seen_unk[-1].src.protocol, "pipe")
        self.assertEqual(seen_unk[-1].src.timeline.kind, "unknown")


class TestExtensionMsePlayerNode(unittest.TestCase):
    def test_mse_player_js_seeking_eviction_and_lifecycle(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        js_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "extension", "mse-player.js")
        script = f"""
const assert = require("assert");
const Slc = require({json.dumps(js_path)});

// 1. Helpers
assert.strictEqual(Slc.findSegmentIndex([[0, 5, "0"], [5, 5, "0"], [10, 5, "0"]], 7.2), 1);
assert.strictEqual(Slc.findSegmentIndex([[0, 5, "0"], [5, 5, "0"]], 99), 1);
const fakeSbRanges = {{
  buffered: {{ length: 1, start: () => 10, end: () => 25 }}
}};
assert.strictEqual(Slc.isSegmentBuffered(fakeSbRanges, [10, 5, "0"]), true);
assert.strictEqual(Slc.isSegmentBuffered(fakeSbRanges, [30, 5, "0"]), false);

// 2. Full MSE playback + ended_live timestampOffset + seek + generation lock + QuotaRetry + destroy
class Emitter {{
  constructor() {{ this._l = new Map(); }}
  addEventListener(ev, fn, opt) {{
    if (!this._l.has(ev)) this._l.set(ev, []);
    this._l.get(ev).push({{ fn, once: !!(opt && opt.once) }});
  }}
  removeEventListener(ev, fn) {{
    if (!this._l.has(ev)) return;
    this._l.set(ev, this._l.get(ev).filter(x => x.fn !== fn));
  }}
  emit(ev, arg) {{
    const list = (this._l.get(ev) || []).slice();
    for (const item of list) {{
      if (item.once) this.removeEventListener(ev, item.fn);
      item.fn(arg);
    }}
  }}
}}

let quotaOnce = true;
const sbOps = [];
class FakeSourceBuffer extends Emitter {{
  constructor(mime) {{
    super();
    this.mime = mime;
    this.updating = false;
    this.timestampOffset = 0;
    this._ranges = [];
    this.buffered = {{
      get length() {{ return this._r.length; }}.bind({{ _r: this._ranges }}),
      start: (i) => this._ranges[i][0],
      end: (i) => this._ranges[i][1],
    }};
    Object.defineProperty(this.buffered, "length", {{ get: () => this._ranges.length }});
  }}
  appendBuffer(buf) {{
    const txt = Buffer.from(buf).toString();
    if (quotaOnce && txt.startsWith("SEG_")) {{
      quotaOnce = false;
      const err = new Error("quota");
      err.name = "QuotaExceededError";
      throw err;
    }}
    sbOps.push({{ op: "append", txt, offset: this.timestampOffset }});
    if (txt === "SEG_0") this._ranges = [[0, 6]];
    if (txt === "SEG_9") this._ranges = [[540, 546]];
    this.updating = true;
    setTimeout(() => {{ this.updating = false; this.emit("updateend"); }}, 0);
  }}
  remove(a, b) {{
    sbOps.push({{ op: "remove", a, b }});
    this._ranges = this._ranges.filter(([s, e]) => e > b);
    this.updating = true;
    setTimeout(() => {{ this.updating = false; this.emit("updateend"); }}, 0);
  }}
  abort() {{ sbOps.push({{ op: "abort" }}); this.updating = false; }}
}}

class FakeMediaSource extends Emitter {{
  constructor() {{ super(); this.readyState = "closed"; this.duration = NaN; this.sourceBuffers = []; }}
  addSourceBuffer(m) {{ const sb = new FakeSourceBuffer(m); this.sourceBuffers.push(sb); return sb; }}
  endOfStream() {{ this.readyState = "ended"; }}
}}

const revoked = [];
const closedUrls = [];
let holdSeg1Resolve = null;

globalThis.MediaSource = FakeMediaSource;
FakeMediaSource.isTypeSupported = () => true;
globalThis.URL = {{
  createObjectURL: (ms) => "blob:fake-ms-1",
  revokeObjectURL: (u) => revoked.push(u),
}};

const video = Object.assign(new Emitter(), {{ readyState: 1, currentTime: 0, src: "" }});
const fakeFetch = async (url, opts) => {{
  if (url.endsWith("/close")) {{ closedUrls.push(url); return {{ ok: true, status: 200 }}; }}
  if (url.includes("/init/")) return {{ ok: true, status: 200, arrayBuffer: async () => Buffer.from("INIT_0") }};
  if (url.includes("/seg/av/1")) {{
    return await new Promise((res, rej) => {{
      holdSeg1Resolve = () => res({{ ok: true, status: 200, arrayBuffer: async () => Buffer.from("STALE_SEG_1") }});
      if (opts && opts.signal) {{
        opts.signal.addEventListener("abort", () => {{
          const e = new Error("aborted"); e.name = "AbortError"; rej(e);
        }}, {{ once: true }});
      }}
    }});
  }}
  const m = url.match(/\\/seg\\/av\\/(\\d+)/);
  const idx = m ? m[1] : "0";
  return {{ ok: true, status: 200, arrayBuffer: async () => Buffer.from("SEG_" + idx) }};
}};

const segs = Array.from({{ length: 12 }}, (_, i) => [i * 60, 60, "0"]);
const plan = {{
  sid: "sid123",
  mode: "mse_hls_fmp4",
  timeline_kind: "vod",
  duration: 720,
  tracks: [{{
    id: "av",
    mime: 'video/mp4; codecs="avc1.640028"',
    init_urls: {{ "0": "/preview/sid123/init/av/0" }},
    init_offsets: {{ "0": -100.0 }},
    seg_url_template: "/preview/sid123/seg/av/{{index}}",
    segments: segs,
  }}],
}};

(async () => {{
  const ctrl = Slc.attachMsePreview(video, plan, "http://127.0.0.1:9988", "tok", fakeFetch);
  ctrl.mediaSource.readyState = "open";
  ctrl.mediaSource.emit("sourceopen");
  await new Promise(r => setTimeout(r, 40));

  // Verify init & seg 0 appended (after QuotaExceededError retry) with timestampOffset = -100
  assert(sbOps.some(x => x.op === "append" && x.txt === "INIT_0"));
  assert(sbOps.some(x => x.op === "append" && x.txt === "SEG_0" && x.offset === -100));

  // Seek while seg 1 is pending -> bumps generation, aborts pending fetch, fetches SEG_9 cleanly!
  video.currentTime = 545;
  video.emit("seeking");
  await new Promise(r => setTimeout(r, 40));
  if (holdSeg1Resolve) holdSeg1Resolve();
  await new Promise(r => setTimeout(r, 20));
  assert(!sbOps.some(x => x.txt === "STALE_SEG_1"), "stale segment after seek must be discarded");
  assert(sbOps.some(x => x.op === "append" && x.txt === "SEG_9"), "target segment 9 must be appended");

  // Trigger timeupdate far ahead so old buffer [0..6] would trigger removal if buffered < cut
  ctrl.mediaSource.sourceBuffers[0]._ranges.unshift([0, 6]);
  video.emit("timeupdate");
  await new Promise(r => setTimeout(r, 20));
  assert(sbOps.some(x => x.op === "remove" && x.b === 515), "back buffer eviction must run past BACK_KEEP_S");

  ctrl.destroy(true);
  assert(revoked.includes("blob:fake-ms-1"));
  assert(closedUrls.some(u => u.endsWith("/preview/sid123/close")));
}})().catch(e => {{ console.error(e); process.exit(1); }});
"""
        res = subprocess.run([node, "-e", script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)


if __name__ == "__main__":
    unittest.main()
