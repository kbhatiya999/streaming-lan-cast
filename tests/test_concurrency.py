"""Unit tests for thread safety, session concurrency, and state coordinator race resilience."""

import concurrent.futures
import threading
import time
import unittest

from helper.streaming_lan_cast.control.state import CastStateManager
from helper.streaming_lan_cast.core.enums import TransportProtocol
from helper.streaming_lan_cast.drivers.player import NullPlayer
from helper.streaming_lan_cast.servers.manifest.crypto import KeyCache


class TestStateCoordinatorConcurrency(unittest.TestCase):
    """Verifies thread-safety of session state manager under high concurrent load."""

    def test_concurrent_state_read_write(self):
        """10 background threads hammer update_session, get_snap, and bump_epoch with 0 data races."""
        mgr = CastStateManager()
        num_threads = 10
        iterations_per_thread = 50
        errors = []

        def worker(thread_idx: int):
            try:
                for i in range(iterations_per_thread):
                    # Concurrent updates
                    mgr.update_session(
                        url=f"https://example.com/stream_{thread_idx}_{i}.m3u8",
                        device=f"192.168.1.{10 + thread_idx}",
                        name=f"Device-{thread_idx}",
                        title=f"Stream-{thread_idx}-{i}",
                        quality="1080p",
                        kind=TransportProtocol.CAST if i % 2 == 0 else TransportProtocol.DLNA,
                        cast_uuid=f"uuid-{thread_idx}-{i}",
                    )

                    # Concurrent reads
                    alive, snap = mgr.get_snap()
                    assert isinstance(alive, bool)
                    assert isinstance(snap, dict)
                    assert "url" in snap
                    assert "device" in snap

                    # Concurrent epoch bumps
                    mgr.bump_epoch()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        self.assertEqual(len(errors), 0, f"Thread errors: {errors}")
        self.assertEqual(mgr.epoch, num_threads * iterations_per_thread)

    def test_rapid_stop_relaunch_race(self):
        """Concurrent calls to start_stopping, reset, and set_player do not corrupt state or deadlock."""
        mgr = CastStateManager()
        stop_threads = 5
        set_threads = 5
        errors = []

        def stop_worker():
            try:
                for _ in range(30):
                    mgr.start_stopping(duration=0.01)
                    time.sleep(0.001)
                    mgr.reset()
            except Exception as e:
                errors.append(e)

        def set_worker(idx: int):
            try:
                player = NullPlayer()
                for i in range(30):
                    mgr.set_player(player)
                    _ = mgr.is_stopping()
                    _ = mgr.is_alive()
                    time.sleep(0.001)
            except Exception as e:
                errors.append(e)

        with concurrent.futures.ThreadPoolExecutor(max_workers=stop_threads + set_threads) as pool:
            futures = [pool.submit(stop_worker) for _ in range(stop_threads)]
            futures += [pool.submit(set_worker, i) for i in range(set_threads)]
            for f in concurrent.futures.as_completed(futures):
                try:
                    f.result()
                except Exception as e:
                    errors.append(e)

        self.assertEqual(len(errors), 0, f"Concurrent stop/set errors: {errors}")


class TestCryptoCacheConcurrency(unittest.TestCase):
    """Verifies thread-safety of KeyCache under multi-threaded AES-128 key fetching."""

    def test_concurrent_key_cache_put_get_clear(self):
        """10 threads concurrently writing, reading, and clearing cached encryption keys."""
        cache = KeyCache(ttl=1.0)
        num_threads = 10
        errors = []

        def cache_worker(t_id: int):
            try:
                for i in range(50):
                    key_url = f"https://cdn.example.com/keys/key_{i % 5}.bin"
                    fake_key = bytes([t_id, i % 256] * 8)

                    cache.put(key_url, fake_key)
                    val = cache.get(key_url)
                    if val is not None:
                        assert len(val) == 16

                    if i == 25:
                        cache.clear()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=cache_worker, args=(t,)) for t in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        self.assertEqual(len(errors), 0, f"Cache concurrency errors: {errors}")


if __name__ == "__main__":
    unittest.main()
