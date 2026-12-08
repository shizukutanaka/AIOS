"""Regression tests for structured-log recovery after a torn append."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aictl.core.logging import StructuredLogger


class TestStructuredLoggingAppendRecovery(unittest.TestCase):
    def test_log_after_torn_final_line_is_readable(self):
        """A post-crash log entry must not be glued onto the torn line."""
        with tempfile.TemporaryDirectory() as td:
            logger = StructuredLogger("test", Path(td))
            logger.info("before-crash")
            path = next(Path(td).glob("aictl-*.jsonl"))
            before = path.read_bytes()
            torn = json.dumps({"msg": "torn-write"}).encode("utf-8")
            path.write_bytes(before + torn[:len(torn) // 2])

            logger.info("after-crash")

            messages = {entry.get("msg") for entry in logger.read_logs(n=10)}
            self.assertIn("before-crash", messages)
            self.assertIn("after-crash", messages)
            self.assertNotIn("torn-write", messages)


if __name__ == "__main__":
    unittest.main()
