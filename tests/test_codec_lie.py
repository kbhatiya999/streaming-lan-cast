"""A master whose CODECS lie (flixcdn: avc1 declared, av01 in the init) must be described by the init."""
import os
import unittest
from unittest import mock

os.environ.setdefault("SLC_VPN_ONLY", "0")

from helper.streaming_lan_cast.core.source import Rendition
from helper.streaming_lan_cast.media import probe

MEDIA = "#EXTM3U\n#EXT-X-MAP:URI=\"init-v1-a1.mp4\"\n#EXTINF:4,\nseg-1-v1-a1.m4s\n#EXT-X-ENDLIST\n"
AV1_INIT = b"\x00\x00\x00\x18ftypiso6\x00\x00\x00\x00iso6av01" + b"moov....av01....av1C" + b"\x00" * 64
AVC_INIT = b"\x00\x00\x00\x18ftypiso6\x00\x00\x00\x00iso6avc1" + b"moov....avc1....avcC" + b"\x00" * 64


def _rends():
    return [Rendition(url=f"https://cdn.example/{h}.av1.mp4.m3u8", height=h, vcodec="avc") for h in (1080, 720)]


class TestCodecLie(unittest.TestCase):
    def test_init_overrides_a_lying_master(self):
        r = _rends()
        with mock.patch.object(probe, "fetch_head", return_value=(206, AV1_INIT)):
            probe._check_declared_codecs(r, r[0].url, MEDIA, {})
        self.assertEqual([x.vcodec for x in r], ["av1", "av1"])

    def test_honest_master_is_left_alone(self):
        r = _rends()
        with mock.patch.object(probe, "fetch_head", return_value=(206, AVC_INIT)):
            probe._check_declared_codecs(r, r[0].url, MEDIA, {})
        self.assertEqual([x.vcodec for x in r], ["avc", "avc"])

    def test_unreadable_init_changes_nothing(self):
        r = _rends()
        with mock.patch.object(probe, "fetch_head", side_effect=OSError("down")):
            probe._check_declared_codecs(r, r[0].url, MEDIA, {})
        self.assertEqual([x.vcodec for x in r], ["avc", "avc"])

    def test_hls_ts_refuses_the_corrected_source(self):
        from helper.streaming_lan_cast.core.source import Source, Timeline
        from helper.streaming_lan_cast.strategies.hls_ts import HlsTs
        from helper.streaming_lan_cast.core.session import DeviceCaps
        r = _rends()
        with mock.patch.object(probe, "fetch_head", return_value=(206, AV1_INIT)):
            probe._check_declared_codecs(r, r[0].url, MEDIA, {})
        src = Source(protocol="hls", url="https://cdn.example/m.m3u8", renditions=r, timeline=Timeline(kind="vod"))
        caps = DeviceCaps(transport="dlna"); caps.hls_prefer_ts = True
        ok, why = HlsTs().accepts(src, caps)
        self.assertFalse(ok)
        self.assertIn("AV1", why)


if __name__ == "__main__":
    unittest.main()
