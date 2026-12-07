"""Regression tests for audit-log recovery after a torn append."""

import json
import sys
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aictl.core.audit import AuditEntry, AuditLog


class TestAuditAppendRecovery(unittest.TestCase):
    def test_write_after_torn_final_line_is_readable(self):
        """A post-crash audit entry must not be glued onto the torn line."""
        with tempfile.TemporaryDirectory() as td:
            log = AuditLog(Path(td))
            path = log._current_file()

            before = AuditEntry(event="before.crash", resource="old")
            torn = AuditEntry(event="torn.write", resource="lost")
            torn_bytes = json.dumps(asdict(torn)).encode("utf-8")
            path.write_bytes(
                json.dumps(asdict(before)).encode("utf-8") + b"\n"
                + torn_bytes[:len(torn_bytes) // 2]
            )

            log.write(AuditEntry(event="after.crash", resource="new"))

            events = {entry.event for entry in log.read(n=10)}
            self.assertIn("before.crash", events)
            self.assertIn("after.crash", events)
            self.assertNotIn("torn.write", events)


if __name__ == "__main__":
    unittest.main()
