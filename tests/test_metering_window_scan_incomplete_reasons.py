"""Pass wave5-aios35: separate bounded-scan causes from record corruption.

aios34 made per-record validation exclusions observable through
``events_excluded`` and ``exclusion_reasons``. An incomplete window with zero
excluded records still had several operationally different causes: the byte
cap left part of the log unread, the event cap ended the scan, or the log
could not be read at all. These tests pin ``scan_incomplete_reasons`` as
additive observability for those scan-level causes. They also pin the
separation in the other direction: corruption-only incompleteness has no scan
reason. The meanings of ``complete`` and ``events_scanned`` are unchanged.
"""

from __future__ import annotations

import argparse
import io
import json
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from aictl.cmd.tco import run_fairshare
from aictl.core.metering import TokenMeter, WindowedUsage
from tests.support import IsolatedStateTestCase


class TestWindowScanIncompleteReasons(IsolatedStateTestCase):
    NOW = 1000.0

    def setUp(self):
        super().setUp()
        self.log_path = self.state_dir / "metering_log.jsonl"
        self.meter = TokenMeter(self.state_dir)

    def _event(self, timestamp=None, entity="entity", **overrides):
        event = {
            "timestamp": self.NOW if timestamp is None else timestamp,
            "entity_id": entity,
            "model": "m",
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "total_tokens": 2,
        }
        event.update(overrides)
        return event

    def _write_events(self, *events) -> int:
        data = "".join(json.dumps(event) + "\n" for event in events)
        self.log_path.write_text(data, encoding="utf-8")
        return len(data.encode("utf-8"))

    def test_a_clean_window_has_no_scan_incomplete_reasons(self):
        self._write_events(self._event(entity="good"))

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertTrue(usage.complete)
        self.assertEqual(usage.events_excluded, 0)
        self.assertEqual(usage.scan_incomplete_reasons, [])
        self.assertEqual(usage.to_dict()["scan_incomplete_reasons"], [])

    def test_the_event_cap_is_named_without_implicating_corruption(self):
        self._write_events(self._event(entity="oldest", timestamp=990.0),
                           self._event(entity="middle", timestamp=991.0),
                           self._event(entity="newest", timestamp=992.0))

        usage = self.meter.window_usage(60.0, now=self.NOW, max_events=1)

        self.assertFalse(usage.complete)
        self.assertEqual(usage.events_scanned, 1)
        self.assertEqual(usage.events_excluded, 0)
        self.assertEqual(usage.scan_incomplete_reasons, ["event_cap"])
        self.assertNotIn("oldest", usage.buckets)

    def test_the_byte_cap_is_named_when_part_of_the_log_is_unread(self):
        size = self._write_events(self._event(entity="oldest", timestamp=990.0),
                                  self._event(entity="middle", timestamp=991.0),
                                  self._event(entity="newest", timestamp=992.0))

        usage = self.meter.window_usage(60.0, now=self.NOW,
                                        tail_bytes=size - 1)

        self.assertFalse(usage.complete)
        self.assertEqual(usage.events_excluded, 0)
        self.assertEqual(usage.scan_incomplete_reasons, ["byte_cap"])

    def test_byte_and_event_caps_are_reported_together_when_both_apply(self):
        size = self._write_events(self._event(entity="oldest", timestamp=990.0),
                                  self._event(entity="middle", timestamp=991.0),
                                  self._event(entity="newest", timestamp=992.0))

        usage = self.meter.window_usage(60.0, now=self.NOW,
                                        max_events=1,
                                        tail_bytes=size - 1)

        self.assertFalse(usage.complete)
        self.assertEqual(usage.events_excluded, 0)
        self.assertEqual(usage.scan_incomplete_reasons,
                         ["byte_cap", "event_cap"])

    def test_record_corruption_alone_does_not_implicate_the_scan_caps(self):
        self._write_events(self._event(timestamp="bad"))

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertFalse(usage.complete)
        self.assertEqual(usage.events_excluded, 1)
        self.assertEqual(usage.exclusion_reasons, {"invalid_timestamp": 1})
        self.assertEqual(usage.scan_incomplete_reasons, [])

    def test_an_os_error_is_distinguished_from_cap_limited_scans(self):
        self._write_events(self._event(entity="good"))

        with patch.object(type(self.log_path), "stat",
                          side_effect=OSError("disk gone")):
            usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertFalse(usage.complete)
        self.assertEqual(usage.events_scanned, 0)
        self.assertEqual(usage.events_excluded, 0)
        self.assertEqual(usage.scan_incomplete_reasons, ["os_error"])
        self.assertEqual(usage.to_dict()["scan_incomplete_reasons"], ["os_error"])

    def test_scan_and_record_causes_can_be_reported_independently_together(self):
        self._write_events(self._event(entity="hidden", timestamp=991.0),
                           self._event(timestamp="bad"))

        usage = self.meter.window_usage(60.0, now=self.NOW, max_events=1)

        self.assertFalse(usage.complete)
        self.assertEqual(usage.events_excluded, 1)
        self.assertEqual(usage.exclusion_reasons, {"invalid_timestamp": 1})
        self.assertEqual(usage.scan_incomplete_reasons, ["event_cap"])

    def test_the_additive_field_does_not_change_the_existing_result_shape(self):
        usage = WindowedUsage({}, 3600.0, False, 5)

        self.assertFalse(usage.complete)
        self.assertEqual(usage.events_scanned, 5)
        self.assertEqual(usage.events_excluded, 0)
        self.assertEqual(usage.scan_incomplete_reasons, [])
        self.assertEqual(usage.to_dict()["window_seconds"], 3600.0)

    def _write_current_events(self, count=3) -> None:
        now = time.time()
        self._write_events(*(self._event(timestamp=now, entity=f"entity-{i}")
                             for i in range(count)))

    def test_the_json_report_carries_scan_incomplete_reasons(self):
        self._write_current_events()

        buffer = io.StringIO()
        with patch("aictl.core.constants.METERING_WINDOW_MAX_EVENTS", 1), \
                redirect_stdout(buffer):
            run_fairshare(argparse.Namespace(json=True, window=3600.0))
        payload = json.loads(buffer.getvalue())

        self.assertFalse(payload["window"]["complete"])
        self.assertEqual(payload["window"]["events_excluded"], 0)
        self.assertEqual(payload["window"]["scan_incomplete_reasons"],
                         ["event_cap"])

    def test_the_human_report_names_scan_incomplete_reasons(self):
        self._write_current_events()

        buffer = io.StringIO()
        with patch("aictl.core.constants.METERING_WINDOW_MAX_EVENTS", 1), \
                redirect_stdout(buffer):
            run_fairshare(argparse.Namespace(json=False, window=3600.0))
        output = buffer.getvalue()

        self.assertIn("INCOMPLETE, some usage not counted", output)
        self.assertIn("scan incomplete: event_cap", output)


if __name__ == "__main__":
    unittest.main()
