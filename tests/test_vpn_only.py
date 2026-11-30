"""VPN-only policy: internet traffic only through the tunnel; renderers never fetch the internet themselves."""

import os
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from helper.streaming_lan_cast.utils import vpn as V


class _PolicyOn(unittest.TestCase):
    def setUp(self):
        p = patch.dict(os.environ, {"SLC_VPN_ONLY": "1"})
        p.start()
        self.addCleanup(p.stop)
        V._cache["at"] = 0.0
        self.addCleanup(V._cache.update, at=0.0)



class TestStatus(_PolicyOn):
    def run_check(self, v4r, v6r):
        with patch.object(V, "_route_iface", side_effect=lambda d, v6=False: v6r if v6 else v4r):
            return V.vpn_status(fresh=True)

    def test_tunnel_is_up(self):
        self.assertTrue(self.run_check("utun4", "")[0])

    def test_physical_interface_is_down(self):
        ok, detail = self.run_check("en0", "")
        self.assertFalse(ok)
        self.assertIn("en0", detail)

    def test_ipv6_around_the_tunnel_is_a_leak(self):
        ok, detail = self.run_check("utun4", "en0")
        self.assertFalse(ok)
        self.assertIn("IPv6", detail)

    def test_no_route_is_down(self):
        self.assertFalse(self.run_check("", "")[0])

    def test_policy_off_always_ok(self):
        with patch.dict(os.environ, {"SLC_VPN_ONLY": "0"}):
            self.assertTrue(V.vpn_status(fresh=True)[0])


class TestRequireVpn(_PolicyOn):
    def test_lan_and_loopback_pass_while_down(self):
        with patch.object(V, "_route_iface", return_value="en0"):
            V.require_vpn("http://192.168.50.62:37903/x")
            V.require_vpn("http://127.0.0.1:8088/video.ts")
            V.require_vpn("http://tv.local/desc")

    def test_internet_refused_while_down(self):
        with patch.object(V, "_route_iface", return_value="en0"):
            with self.assertRaises(V.VpnDown):
                V.require_vpn("https://cdn.example.com/seg.ts")

    def test_urllib_opener_refuses_internet_while_down(self):
        from helper.streaming_lan_cast.utils.network import _install_safe_url_opener
        _install_safe_url_opener()
        with patch.object(V, "_route_iface", return_value="en0"), \
                patch("http.client.HTTPConnection.connect", side_effect=AssertionError("connected!")), \
                patch("http.client.HTTPSConnection.connect", side_effect=AssertionError("connected!")):
            with self.assertRaises(urllib.error.URLError) as cm:
                urllib.request.urlopen("https://cdn.example.com/x", timeout=1)
        self.assertIn("VPN", str(cm.exception.reason))

    def test_fetch_client_refuses_before_any_request(self):
        from helper.streaming_lan_cast.core.pacer import NullPacer
        from helper.streaming_lan_cast.servers.fetch import FetchClient
        c = FetchClient(NullPacer())
        with patch.object(V, "_route_iface", return_value="en0"):
            with self.assertRaises(V.VpnDown):
                c.fetch("https://cdn.example.com/x")


class TestRenderersNeverFetchTheInternet(_PolicyOn):
    def test_direct_url_declines_and_refuses_when_pinned(self):
        from helper.streaming_lan_cast.core.session import DeviceCaps
        from helper.streaming_lan_cast.strategies.direct_url import DirectUrl
        ok, why = DirectUrl().accepts(None, DeviceCaps(transport="dlna", direct_url=True))
        self.assertFalse(ok)
        self.assertIn("vpn_only", why)
        self.assertIsNone(DirectUrl().start(object()))       # a pin forces start(); it still refuses

    def test_cast_card_has_no_picture(self):
        from helper.streaming_lan_cast.drivers.cast import _cast_card
        card = _cast_card("https://example.org/page", "t", thumb="https://img.example.org/a.jpg")
        self.assertNotIn("images", card)


if __name__ == "__main__":
    unittest.main()


class TestRequireVpnIsSeparate(unittest.TestCase):
    """Owner, 2026-11-18: VPN down must not block casting; only the leak protection stays on."""

    def test_vpn_down_does_not_refuse_when_require_vpn_is_off(self):
        from unittest.mock import patch as _p
        import helper.streaming_lan_cast.utils.vpn as V2
        env = {k: v for k, v in os.environ.items() if k not in ("SLC_VPN_ONLY", "SLC_REQUIRE_VPN")}
        with _p.dict(os.environ, env, clear=True), \
                _p.object(V2, "_check", return_value=(False, "internet traffic goes out en0")):
            V2._cache["at"] = 0.0
            self.assertFalse(V2.vpn_required())
            V2.require_vpn("https://cdn.example.com/seg.ts")        # no VpnDown
            ok, detail = V2.vpn_status(fresh=True)
            self.assertTrue(ok)
            self.assertIn("not through the VPN", detail)
            self.assertTrue(V2.vpn_only())                          # the leak protection stays on

    def test_require_vpn_on_still_refuses(self):
        from unittest.mock import patch as _p
        import helper.streaming_lan_cast.utils.vpn as V2
        with _p.dict(os.environ, {"SLC_REQUIRE_VPN": "1"}), \
                _p.object(V2, "_check", return_value=(False, "internet traffic goes out en0")):
            V2._cache["at"] = 0.0
            with self.assertRaises(V2.VpnDown):
                V2.require_vpn("https://cdn.example.com/seg.ts")

    def test_direct_url_still_refused_with_vpn_down(self):
        from unittest.mock import patch as _p
        from helper.streaming_lan_cast.strategies.direct_url import DirectUrl
        from helper.streaming_lan_cast.core.session import DeviceCaps
        env = {k: v for k, v in os.environ.items() if k not in ("SLC_VPN_ONLY", "SLC_REQUIRE_VPN")}
        with _p.dict(os.environ, env, clear=True):
            ok, why = DirectUrl().accepts(None, DeviceCaps())
            self.assertFalse(ok)
            self.assertIn("vpn_only", why)
