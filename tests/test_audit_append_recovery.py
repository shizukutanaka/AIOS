"""Regression tests for audit-log recovery after a torn append."""

import json
import os
import sys
import tempfile
import time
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


class TestAuditRotation(unittest.TestCase):
    def test_rotation_moves_complete_lines_and_reads_newest_first(self):
        """Rotation must not leave the newest entries behind the old active file."""
        with tempfile.TemporaryDirectory() as td:
            log = AuditLog(Path(td))
            log.MAX_SIZE = 300

            log.write(AuditEntry(event="before.rotation.1", details={"pad": "x" * 80}))
            log.write(AuditEntry(event="before.rotation.2", details={"pad": "x" * 80}))
            log.write(AuditEntry(event="after.rotation"))

            events = [entry.event for entry in log.read(n=10)]
            self.assertEqual(events, ["after.rotation", "before.rotation.2",
                                      "before.rotation.1"])
            active_events = [
                json.loads(line)["event"]
                for line in log._current_file().read_text().splitlines()
            ]
            self.assertEqual(active_events, ["after.rotation"])
            all_lines = [
                line
                for path in log.dir.glob("audit-*.jsonl")
                for line in path.read_text().splitlines()
            ]
            self.assertEqual(len(all_lines), 3)
            self.assertEqual(sorted(json.loads(line)["event"] for line in all_lines),
                             ["after.rotation", "before.rotation.1",
                              "before.rotation.2"])

    def test_repeated_rotation_keeps_each_entry_exactly_once_in_order(self):
        with tempfile.TemporaryDirectory() as td:
            log = AuditLog(Path(td))
            log.MAX_SIZE = 120

            for i in range(3):
                log.write(AuditEntry(event=f"event.{i}", details={"pad": "x" * 80}))

            events = [entry.event for entry in log.read(n=10)]
            self.assertEqual(events, ["event.2", "event.1", "event.0"])
            all_events = [
                json.loads(line)["event"]
                for path in log.dir.glob("audit-*.jsonl")
                for line in path.read_text().splitlines()
            ]
            self.assertEqual(sorted(all_events), ["event.0", "event.1", "event.2"])

    def test_legacy_rotation_fragments_read_by_write_time(self):
        with tempfile.TemporaryDirectory() as td:
            log = AuditLog(Path(td))
            base = log._current_file()
            date = base.name[len("audit-"):-len(".jsonl")]
            oldest = AuditEntry(event="legacy.oldest")
            middle = AuditEntry(event="legacy.middle")
            newest = AuditEntry(event="legacy.newest")
            base.write_text(json.dumps(asdict(oldest)) + "\n")
            middle_path = log.dir / f"audit-{date}-100.jsonl"
            newest_path = log.dir / f"audit-{date}-200.jsonl"
            middle_path.write_text(json.dumps(asdict(middle)) + "\n")
            newest_path.write_text(json.dumps(asdict(newest)) + "\n")
            now = time.time()
            os.utime(base, (now - 30, now - 30))
            os.utime(middle_path, (now - 20, now - 20))
            os.utime(newest_path, (now - 10, now - 10))

            events = [entry.event for entry in log.read(n=10)]
            self.assertEqual(events, ["legacy.newest", "legacy.middle", "legacy.oldest"])


if __name__ == "__main__":
    unittest.main()
