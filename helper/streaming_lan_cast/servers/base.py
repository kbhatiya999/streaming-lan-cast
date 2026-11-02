"""Base HTTP server for streaming-lan-cast servers."""

import http.server
import socketserver


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Multi-threaded HTTP server allowing concurrent segment and metadata fetches."""
    daemon_threads = True
    allow_reuse_address = True
