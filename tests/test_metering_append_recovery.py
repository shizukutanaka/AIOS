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


def _write_legacy_bucket(state_dir: Path, entity: str, quota_per_minute: int) -> None:
    now = time.time()
    # This is the v1.5 metering.json shape: quota_tokens_per_minute already
    # existed, but tokens_this_minute/minute_start did not.
    (state_dir / "metering.json").write_text(json.dumps({
        entity: {
            "entity_id": entity,
            "entity_type": "apikey",
            "prompt_tokens": 90,
            "completion_tokens": 0,
            "total_tokens": 90,
            "request_count": 1,
            "first_request_at": now - 30,
            "last_request_at": now - 30,
            "quota_tokens_per_day": 0,
            "quota_tokens_per_month": 0,
            "quota_tokens_per_minute": quota_per_minute,
            "tokens_today": 90,
            "tokens_this_month": 90,
            "today_date": time.strftime("%Y-%m-%d"),
            "month_date": time.strftime("%Y-%m"),
        }
    }))


def _append_metering_event(state_dir: Path, entity: str, timestamp: float,
                           prompt_tokens: int, completion_tokens: int) -> None:
    event = {
        "timestamp": timestamp,
        "entity_id": entity,
        "model": "legacy-model",
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "latency_ms": 1.0,
    }
    with open(state_dir / "metering_log.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(event) + "\n")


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


class TestLegacyMeteringMigration(unittest.TestCase):
    def test_legacy_minute_usage_is_reconstructed_before_quota_check(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            entity = "legacy-key"
            now = time.time()
            _write_legacy_bucket(state_dir, entity, quota_per_minute=100)
            with open(state_dir / "metering_log.jsonl", "w", encoding="utf-8") as f:
                f.write('{"timestamp": ' + "1" * 5000 + '}\n')
            _append_metering_event(state_dir, entity, now - 30, 70, 20)

            meter = TokenMeter(state_dir)
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.tokens_this_minute, 90)
            self.assertEqual(usage.minute_start, now - 30)

            # The configured minute budget is 100. Counting the 90 tokens from
            # the pre-upgrade log, another 20 must be rejected; the pre-fix
            # default of tokens_this_minute=0 admitted them.
            self.assertFalse(meter.record(entity, "legacy-model", 10, 10))

    def test_current_schema_minute_fields_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            entity = "current-key"
            now = time.time()
            (state_dir / "metering.json").write_text(json.dumps({
                entity: {
                    "entity_id": entity,
                    "entity_type": "apikey",
                    "quota_tokens_per_minute": 100,
                    "tokens_this_minute": 5,
                    "minute_start": now,
                }
            }))
            _append_metering_event(state_dir, entity, now - 5, 70, 20)

            usage = TokenMeter(state_dir).get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.tokens_this_minute, 5)
            self.assertEqual(usage.minute_start, now)


if __name__ == "__main__":
    unittest.main()
