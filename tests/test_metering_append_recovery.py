"""Regression tests for metering-log recovery after a torn append."""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aictl.core.metering import TokenMeter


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


if __name__ == "__main__":
    unittest.main()
