"""Unit tests for SegmentCache (single-flight deduplication, read-ahead, LRU) and FetchClient."""

import threading
import time
import unittest

from helper.streaming_lan_cast.core.pacer import NullPacer
from helper.streaming_lan_cast.servers.fetch import FetchClient, FetchResponse
from helper.streaming_lan_cast.servers.segment_cache import SegmentCache


class TestSegmentCache(unittest.TestCase):
    def test_basic_caching_and_lru(self):
        cache = SegmentCache(max_segments=2)
        fetch_counts = {"s1": 0, "s2": 0, "s3": 0}

        def fetcher(u):
            fetch_counts[u] += 1
            return f"data_for_{u}".encode()

        # Fetch s1
        d1 = cache.get_or_fetch("s1", fetcher)
        self.assertEqual(d1, b"data_for_s1")
        self.assertEqual(fetch_counts["s1"], 1)

        # Hit s1
        d1_cached = cache.get_or_fetch("s1", fetcher)
        self.assertEqual(d1_cached, b"data_for_s1")
        self.assertEqual(fetch_counts["s1"], 1)  # No second fetch

        # Fetch s2
        cache.get_or_fetch("s2", fetcher)
        self.assertEqual(fetch_counts["s2"], 1)

        # Touch s1 so s2 is older
        cache.get("s1")

        # Fetch s3 -> capacity 2 exceeded, s2 should be evicted
        cache.get_or_fetch("s3", fetcher)
        self.assertEqual(fetch_counts["s3"], 1)

        # Verify s1 is still in cache
        self.assertIsNotNone(cache.get("s1"))
        # Verify s2 was evicted
        self.assertIsNone(cache.get("s2"))

    def test_range_slicing(self):
        cache = SegmentCache(max_segments=4)
        sample = b"0123456789ABCDEF"  # 16 bytes

        def fetcher(_):
            return sample

        # Slice bytes 0-3
        slice_0_3, total = cache.get_slice("u1", 0, 3, fetcher)
        self.assertEqual(slice_0_3, b"0123")
        self.assertEqual(total, 16)

        # Slice bytes 10-15
        slice_10_15, total = cache.get_slice("u1", 10, 15, fetcher)
        self.assertEqual(slice_10_15, b"ABCDEF")
        self.assertEqual(total, 16)

        # Slice unbounded start: bytes=None to 4
        slice_start, total = cache.get_slice("u1", None, 4, fetcher)
        self.assertEqual(slice_start, b"01234")

        # Slice unbounded end: bytes=12 to None
        slice_end, total = cache.get_slice("u1", 12, None, fetcher)
        self.assertEqual(slice_end, b"CDEF")

    def test_single_flight_concurrent_deduplication(self):
        """Verifies that 10 concurrent threads requesting the same segment invoke fetcher only ONCE."""
        cache = SegmentCache(max_segments=5)
        fetch_call_count = 0
        lock = threading.Lock()

        def slow_fetcher(u):
            nonlocal fetch_call_count
            with lock:
                fetch_call_count += 1
            time.sleep(0.08)  # simulate network transfer delay
            return b"segment_payload_1234567890"

        results = [None] * 10
        errors = []

        def worker(idx):
            try:
                data = cache.get_or_fetch("heavy_segment_url", slow_fetcher)
                results[idx] = data
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0)
        # All 10 threads should get the exact payload
        for res in results:
            self.assertEqual(res, b"segment_payload_1234567890")

        # The fetcher must have been called EXACTLY ONCE!
        self.assertEqual(fetch_call_count, 1)

        # Stats should show 9 hits and 1 miss
        st = cache.stats()
        self.assertEqual(st["misses"], 1)
        self.assertEqual(st["hits"], 9)

    def test_prefetch(self):
        cache = SegmentCache(max_segments=5)
        done = threading.Event()

        def fetcher(u):
            done.set()
            return b"prefetched_data"

        cache.prefetch("future_seg", fetcher)
        self.assertTrue(done.wait(timeout=2.0))
        time.sleep(0.05)  # allow put() to complete

        cached = cache.get("future_seg")
        self.assertEqual(cached, b"prefetched_data")


class TestFetchClient(unittest.TestCase):
    def test_fetch_response_reader(self):
        data = b"Hello world streamed"
        resp = FetchResponse(
            status_code=200,
            headers={"Content-Length": str(len(data))},
            reader=data,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.read(), data)

    def test_fetch_client_instantiation(self):
        client = FetchClient(NullPacer(), default_headers={"User-Agent": "TestUA"})
        self.assertEqual(client.default_headers["User-Agent"], "TestUA")

    def test_fetch_client_requires_pacer(self):
        with self.assertRaises(TypeError):
            FetchClient()
        with self.assertRaises(TypeError):
            FetchClient(None)


if __name__ == "__main__":
    unittest.main()
