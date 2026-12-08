"""Regression tests for metering-log recovery after a torn append."""

import json
import multiprocessing as mp
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aictl.core.metering import TokenMeter


def _record_worker(arg):
    state_dir, count = arg
    meter = TokenMeter(Path(state_dir))
    for _ in range(count):
        meter.record("shared-entity", "model", 5, 7)


class TestMeteringAppendRecovery(unittest.TestCase):
    def test_record_after_torn_final_line_is_readable(self):
        """A post-crash metering event must not be glued onto the torn line."""
        with tempfile.TemporaryDirectory() as td:
            meter = TokenMeter(Path(td))
            now = time.time()
            before = {
                "timestamp": now,
                "entity_id": "before-crash",
                "model": "m",
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
            }
            torn = {
                "timestamp": now,
                "entity_id": "torn-write",
                "model": "m",
                "prompt_tokens": 9,
                "completion_tokens": 9,
                "total_tokens": 18,
            }
            torn_bytes = json.dumps(torn).encode("utf-8")
            meter._log_path.write_bytes(
                json.dumps(before).encode("utf-8") + b"\n"
                + torn_bytes[:len(torn_bytes) // 2]
            )

            meter.record("after-crash", "m", 3, 4)

            entities = meter.window_usage(3600).buckets
            self.assertIn("before-crash", entities)
            self.assertIn("after-crash", entities)
            self.assertNotIn("torn-write", entities)


class TestConcurrentTokenMetering(unittest.TestCase):
    def test_concurrent_records_have_no_lost_updates(self):
        workers = 6
        records_per_worker = 12
        with tempfile.TemporaryDirectory() as d:
            ctx = mp.get_context("spawn")
            with ctx.Pool(workers) as pool:
                pool.map(_record_worker, [(d, records_per_worker)] * workers)

            usage = TokenMeter(Path(d)).get_usage("shared-entity")

        self.assertIsNotNone(usage)
        self.assertEqual(usage.request_count, workers * records_per_worker)
        self.assertEqual(usage.total_tokens, workers * records_per_worker * 12)


if __name__ == "__main__":
    unittest.main()
