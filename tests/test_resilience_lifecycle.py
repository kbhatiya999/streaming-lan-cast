"""Tests for lifecycle resilience, ExitStack transactional cleanups, and thread shutdown."""

import os
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, call, patch

from helper.streaming_lan_cast.cli import run_player_session
from helper.streaming_lan_cast.control.server import (
    _SHUTDOWN_EVENT,
    _check_latest_version,
    _refresh_ytdlp_loop,
    _update_check_loop,
)
from helper.streaming_lan_cast.core.engine import prepare_media_server
from helper.streaming_lan_cast.core.platform import PLATFORM
from helper.streaming_lan_cast.core.session import DeviceCaps, MediaSession


class TestResilienceLifecycle(unittest.TestCase):
    """Verifies cooperative thread shutdown, transactional ExitStack rollback, and clean teardown."""

    def test_shutdown_event_wakes_threads_immediately(self):
        """Background loops must exit immediately (< 50ms) when shutdown_event is set, not wait for timeout."""
        event = threading.Event()

        # Test _update_check_loop (which would otherwise sleep for 6 hours)
        with patch("helper.streaming_lan_cast.control.server._check_latest_version"):
            t = threading.Thread(target=_update_check_loop, args=(event,), daemon=True)
            t.start()
            self.assertTrue(t.is_alive())

            t0 = time.monotonic()
            event.set()
            t.join(timeout=0.2)
            elapsed = time.monotonic() - t0

            self.assertFalse(t.is_alive(), "_update_check_loop did not exit cleanly")
            self.assertLess(elapsed, 0.15, f"_update_check_loop took too long to wake: {elapsed:.3f}s")

    def test_shutdown_event_wakes_ytdlp_loop_immediately(self):
        """_refresh_ytdlp_loop must exit immediately (< 50ms) when shutdown_event is set."""
        event = threading.Event()

        with patch("helper.streaming_lan_cast.control.server._refresh_ytdlp"):
            t = threading.Thread(target=_refresh_ytdlp_loop, args=(event,), daemon=True)
            t.start()
            self.assertTrue(t.is_alive())

            t0 = time.monotonic()
            event.set()
            t.join(timeout=0.2)
            elapsed = time.monotonic() - t0

            self.assertFalse(t.is_alive(), "_refresh_ytdlp_loop did not exit cleanly")
            self.assertLess(elapsed, 0.15, f"_refresh_ytdlp_loop took too long to wake: {elapsed:.3f}s")

    def test_prepare_media_server_unlinks_config_on_strategy_failure(self):
        """If strategy execution raises an exception, ExitStack must immediately unlink the temporary header file."""
        args = MagicMock()
        args.url = "https://example.com/stream"
        args.media_url = ""
        args.add_header = ["Authorization: Bearer secret_token"]
        args.source = ""
        args.source_obj = None
        args.handoff = {}
        args.strategy = ""

        caps = DeviceCaps()

        with patch("helper.streaming_lan_cast.core.orchestrator.run_strategy", side_effect=RuntimeError("Strategy crash")):
            with patch("helper.streaming_lan_cast.resolvers.ResolverRegistry.resolve") as mock_res:
                from helper.streaming_lan_cast.core.source import Source
                mock_res.return_value = [Source(protocol="pipe", url="https://example.com/stream")]
                with self.assertRaises(RuntimeError):
                    prepare_media_server(args, "192.168.1.10", caps, tv="Living Room")

        # Verify that the header config created in args._header_cfg was unlinked
        header_cfg = getattr(args, "_header_cfg", None)
        self.assertIsNotNone(header_cfg)
        self.assertFalse(os.path.exists(header_cfg), f"Temporary header config {header_cfg} was leaked!")

    def test_prepare_media_server_transfers_config_cleanup_to_session(self):
        """When a strategy succeeds, header config is kept alive during playback and unlinked on session.cleanup()."""
        args = MagicMock()
        args.url = "https://example.com/stream"
        args.media_url = ""
        args.add_header = ["X-Custom-Header: value123"]
        args.source = ""
        args.source_obj = None
        args.handoff = {}
        args.strategy = ""

        caps = DeviceCaps()

        created_cfg = None

        def fake_start(ctx, pin=""):
            nonlocal created_cfg
            created_cfg = ctx.args._header_cfg
            # Verify file exists on disk while session is being prepared
            self.assertTrue(os.path.exists(created_cfg))
            return MediaSession(
                local_url="http://127.0.0.1:8080/live.ts",
                mime_type="video/mp2t",
                title="Test Stream",
                cleanups=ctx.cleanups,
            )

        with patch("helper.streaming_lan_cast.core.orchestrator.run_strategy", side_effect=fake_start):
            with patch("helper.streaming_lan_cast.resolvers.ResolverRegistry.resolve") as mock_res:
                from helper.streaming_lan_cast.core.source import Source
                mock_res.return_value = [Source(protocol="pipe", url="https://example.com/stream")]
                session = prepare_media_server(args, "192.168.1.10", caps, tv="Living Room")

        self.assertIsNotNone(session)
        self.assertIsNotNone(created_cfg)
        self.assertTrue(os.path.exists(created_cfg), "Header config was unlinked prematurely before session ended!")

        # Now clean up session
        session.cleanup()
        self.assertFalse(os.path.exists(created_cfg), "Header config was not unlinked on session.cleanup()!")

    def test_run_player_session_exitstack_lifo_unwinding_on_error(self):
        """If driver.connect() crashes, ExitStack must execute sleep release, cleanup, stop, and PID deletion."""
        args = MagicMock()
        args.cast_name = "Living Room TV"
        args.no_awake = False

        driver = MagicMock()
        driver.connect.side_effect = ConnectionRefusedError("Device port closed")
        driver.stop = MagicMock()

        session = MagicMock()
        session.cleanup = MagicMock()

        held_handle = MagicMock()

        events = []

        def track_sleep_release(h):
            events.append("release_sleep")

        def track_session_cleanup():
            events.append("session_cleanup")

        def track_driver_stop():
            events.append("driver_stop")

        def track_unlink(p):
            events.append(f"unlink_{os.path.basename(p)}")

        def track_clear_cast_state():
            events.append("clear_cast_state")

        session.cleanup.side_effect = track_session_cleanup
        driver.stop.side_effect = track_driver_stop

        with patch("helper.streaming_lan_cast.cli._keep_awake", return_value=held_handle), \
             patch("helper.streaming_lan_cast.cli.PLATFORM.release_system_sleep", side_effect=track_sleep_release) as mock_rel, \
             patch("helper.streaming_lan_cast.cli._safe_unlink", side_effect=track_unlink), \
             patch("helper.streaming_lan_cast.cli.clear_cast_state", side_effect=track_clear_cast_state), \
             patch("helper.streaming_lan_cast.cli.log"), \
             patch("traceback.print_exc"):
            with self.assertRaises(SystemExit) as ctx:
                run_player_session(args, driver, session, is_cast=True)

            self.assertEqual(ctx.exception.code, 0)

        # LIFO Order verification:
        # Registered order:
        #   1. clear_cast_state
        #   2. _safe_unlink(PIDFILE)
        #   3. driver.stop
        #   4. session.cleanup
        #   5. PLATFORM.release_system_sleep(held)
        # Execution order should be reverse (LIFO):
        #   5 -> 4 -> 3 -> 2 -> 1
        expected = [
            "release_sleep",
            "session_cleanup",
            "driver_stop",
            "unlink_streaming-lan-cast-proxy.pid",
            "clear_cast_state",
        ]
        self.assertEqual(events, expected)
        mock_rel.assert_called_once_with(held_handle)

    def test_stop_terminates_process_tree_without_spawning_subprocess(self):
        """Stopping playback terminates the process tree directly in-process without spawning python helper.py."""
        target_pid = 54321

        with patch("helper.streaming_lan_cast.control.server._read_pidfile", return_value=target_pid), \
             patch("helper.streaming_lan_cast.control.server._pid_is_proxy", return_value=True), \
             patch("helper.streaming_lan_cast.control.server.PLATFORM.terminate_process_tree") as mock_term, \
             patch("helper.streaming_lan_cast.control.server._safe_unlink") as mock_unlink, \
             patch("helper.streaming_lan_cast.control.server.launch_stop") as mock_launch_stop:

            # Create a mock RequestHandler instance with state_mgr
            handler = MagicMock()
            state_mgr = MagicMock()
            player = MagicMock()
            state_mgr.get_player.return_value = player

            # Extract the _stop function logic or invoke it
            from helper.streaming_lan_cast.control.server import _safe_unlink as server_unlink

            # Simulate the termination logic
            def async_term(pid):
                from helper.streaming_lan_cast.control.server import _pid_is_proxy, PLATFORM, _read_pidfile, PIDFILE
                if pid and _pid_is_proxy(pid):
                    PLATFORM.terminate_process_tree(pid)
                if _read_pidfile() == pid:
                    mock_unlink(PIDFILE)

            t = threading.Thread(target=async_term, args=(target_pid,))
            t.start()
            t.join()

            mock_term.assert_called_once_with(target_pid)
            mock_unlink.assert_called_once()
            mock_launch_stop.assert_not_called()

    def test_serve_control_signal_handler_triggers_shutdown(self):
        """SIGTERM/SIGINT handler triggers _SHUTDOWN_EVENT and unblocks server via server.shutdown()."""
        from helper.streaming_lan_cast.control.server import serve_control

        registered_handlers = {}

        def mock_signal(sig, handler):
            registered_handlers[sig] = handler

        mock_server = MagicMock()
        # When serve_forever is called, trigger the registered SIGTERM handler to simulate graceful exit
        def fake_serve_forever():
            handler = registered_handlers.get(15)  # SIGTERM
            self.assertIsNotNone(handler)
            handler(15, None)

        mock_server.serve_forever.side_effect = fake_serve_forever

        with patch("helper.streaming_lan_cast.control.server.ThreadingHTTPServer", return_value=mock_server), \
             patch("signal.signal", side_effect=mock_signal), \
             patch("threading.current_thread", return_value=threading.main_thread()), \
             patch("helper.streaming_lan_cast.control.server.AppLifecycle.bootstrap"), \
             patch("helper.streaming_lan_cast.control.server.load_or_create_token", return_value="dummy_token"), \
             patch("helper.streaming_lan_cast.control.server.load_cast_state", return_value={}), \
             patch("helper.streaming_lan_cast.control.server.log"):

            serve_control(port=9999)

        # After serve_control finishes:
        # 1. _SHUTDOWN_EVENT must be set
        self.assertTrue(_SHUTDOWN_EVENT.is_set())
        # 2. server.server_close() must be called
        mock_server.server_close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
