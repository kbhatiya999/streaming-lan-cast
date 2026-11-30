"""Base HTTP server for streaming-lan-cast servers."""

import http.server
import logging
import socketserver
from typing import Tuple

logger = logging.getLogger("slc.server")


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Multi-threaded HTTP server allowing concurrent segment and metadata fetches."""
    daemon_threads = True
    allow_reuse_address = True

    @classmethod
    def bind_with_fallback(
        cls,
        server_address: Tuple[str, int],
        RequestHandlerClass,
        max_attempts: int = 20,
    ) -> Tuple["ThreadingHTTPServer", int]:
        """Bind server to preferred port or sequentially fallback to next available ports.

        server_address is (host, preferred_port).
        Returns (server_instance, bound_port).
        """
        host, start_port = server_address
        last_err = None
        for attempt in range(max_attempts):
            port = (start_port + attempt) if start_port > 0 else 0
            try:
                server = cls((host, port), RequestHandlerClass)
                actual_port = server.server_address[1]
                if attempt > 0:
                    logger.info(
                        f"Port {start_port} in use/TIME_WAIT; dynamic fallback bound to port {actual_port}"
                    )
                return server, actual_port
            except OSError as e:
                last_err = e
                continue
        raise OSError(
            f"Failed to bind HTTP server to {host} on ports {start_port}..{start_port + max_attempts - 1}: {last_err}"
        )


def bind_server_with_fallback(
    host: str,
    preferred_port: int,
    handler_cls,
    max_attempts: int = 20,
) -> Tuple[ThreadingHTTPServer, int]:
    """Helper function to bind ThreadingHTTPServer with sequential port fallback."""
    return ThreadingHTTPServer.bind_with_fallback((host, preferred_port), handler_cls, max_attempts=max_attempts)
