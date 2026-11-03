"""Unit tests for dynamic port discovery and fallback HTTP binding."""

import http.server
import socket
import unittest

from helper.streaming_lan_cast.servers.base import (
    ThreadingHTTPServer,
    bind_server_with_fallback,
)
from helper.streaming_lan_cast.utils.network import find_available_port


class DummyHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass


class TestNetworkPorts(unittest.TestCase):
    """Test suite for port discovery and fallback binding."""

    def test_find_available_port_free(self):
        port = find_available_port(host="127.0.0.1", start_port=18080, max_attempts=5)
        self.assertGreaterEqual(port, 18080)
        self.assertLess(port, 18085)

    def test_find_available_port_occupied_fallback(self):
        # Occupy port 18090 with a listening socket
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 18090))
        sock.listen(1)
        try:
            # find_available_port starting at 18090 should skip it and return 18091
            port = find_available_port(host="127.0.0.1", start_port=18090, max_attempts=5)
            self.assertEqual(port, 18091)
        finally:
            sock.close()

    def test_bind_server_with_fallback_success(self):
        server, bound_port = bind_server_with_fallback("127.0.0.1", 18100, DummyHandler, max_attempts=5)
        try:
            self.assertEqual(bound_port, 18100)
            self.assertEqual(server.server_port, 18100)
        finally:
            server.server_close()

    def test_bind_server_with_fallback_when_preferred_busy(self):
        # Hold port 18110 with a socket
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", 18110))
        blocker.listen(1)
        try:
            # Server should detect 18110 in use and bind to 18111
            server, bound_port = bind_server_with_fallback("127.0.0.1", 18110, DummyHandler, max_attempts=5)
            try:
                self.assertEqual(bound_port, 18111)
                self.assertEqual(server.server_port, 18111)
            finally:
                server.server_close()
        finally:
            blocker.close()


if __name__ == "__main__":
    unittest.main()
