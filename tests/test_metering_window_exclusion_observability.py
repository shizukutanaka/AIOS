"""Pass wave5-aios34: make excluded metering records observable.

aios33 made corrupt or undatable records fail closed for aggregation: they are
excluded and the window becomes ``complete=False``. That protects the admission
gate, but the caller still could not tell whether zero, one, or hundreds of
records had been dropped, nor why. These tests pin additive observability on
``WindowedUsage``: the existing fields keep their meanings, while
``events_excluded`` and ``exclusion_reasons`` describe validation exclusions.
Records with valid timestamps outside the requested window are boundary-
filtered before payload validation; they are not validation exclusions and
must not be counted.
"""

from __future__ import annotations

import argparse
import io
import json
import unittest
from contextlib import redirect_stdout

from aictl.cmd.tco import run_fairshare
from aictl.core.metering import TokenMeter, WindowedUsage
from tests.support import IsolatedStateTestCase


class TestWindowExclusionObservability(IsolatedStateTestCase):
    NOW = 1000.0

    def setUp(self):
        super().setUp()
        self.log_path = self.state_dir / "metering_log.jsonl"
        self.meter = TokenMeter(self.state_dir)

    def _event(self, **overrides):
        event = {
            "timestamp": self.NOW,
            "entity_id": "entity",
            "model": "m",
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "total_tokens": 2,
        }
        event.update(overrides)
        return event

    def _write_events(self, *events) -> None:
        with open(self.log_path, "w", encoding="utf-8") as f:
            for event in events:
                f.write(json.dumps(event, allow_nan=True) + "\n")

    def test_a_clean_window_has_zero_exclusions_and_an_empty_breakdown(self):
        self._write_events(self._event(entity_id="good", prompt_tokens=3,
                                       completion_tokens=4))

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertTrue(usage.complete)
        self.assertEqual(usage.events_excluded, 0)
        self.assertEqual(usage.exclusion_reasons, {})
        self.assertEqual(usage.to_dict()["events_excluded"], 0)
        self.assertEqual(usage.to_dict()["exclusion_reasons"], {})

    def test_mixed_exclusions_are_counted_once_per_record_by_reason(self):
        good = json.dumps(self._event(entity_id="good", prompt_tokens=3,
                                      completion_tokens=4))
        lines = [
            good,
            "{torn-json",
            "null",
            json.dumps(self._event(timestamp="bad")),
            json.dumps(self._event(entity_id=12)),
            json.dumps(self._event(prompt_tokens="bad")),
            json.dumps(self._event(completion_tokens=float("nan"))),
        ]
        self.log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertFalse(usage.complete)
        self.assertEqual(usage.events_scanned, 7)
        self.assertEqual(usage.events_excluded, 6)
        self.assertEqual(usage.exclusion_reasons, {
            "undecodable_line": 1,
            "non_object_event": 1,
            "invalid_timestamp": 1,
            "invalid_entity_id": 1,
            "invalid_token_counts": 2,
        })
        self.assertEqual(sum(usage.exclusion_reasons.values()),
                         usage.events_excluded)
        self.assertEqual(usage.buckets["good"].total_tokens, 7)

    def test_repeated_exclusions_accumulate_instead_of_overwriting(self):
        self._write_events(self._event(timestamp="bad"),
                           self._event(timestamp=None),
                           self._event(timestamp=True))

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertEqual(usage.events_excluded, 3)
        self.assertEqual(usage.exclusion_reasons, {"invalid_timestamp": 3})

    def test_boundary_filtering_is_not_reported_as_corruption(self):
        self._write_events(
            self._event(timestamp=self.NOW - 120, prompt_tokens="bad"),
            self._event(timestamp=self.NOW + 120, completion_tokens="bad"),
            self._event(entity_id="good", prompt_tokens=3, completion_tokens=4),
        )

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertTrue(usage.complete)
        self.assertEqual(usage.events_excluded, 0)
        self.assertEqual(usage.exclusion_reasons, {})

    def test_the_additive_fields_do_not_change_the_existing_result_shape(self):
        # Existing callers construct WindowedUsage with four positional values;
        # the new observability must not force them to change.
        usage = WindowedUsage({}, 3600.0, False, 5)

        self.assertFalse(usage.complete)
        self.assertEqual(usage.events_scanned, 5)
        self.assertEqual(usage.events_excluded, 0)
        self.assertEqual(usage.exclusion_reasons, {})
        self.assertEqual(usage.to_dict()["window_seconds"], 3600.0)
        self.assertEqual(usage.to_dict()["events_scanned"], 5)

    def test_the_json_report_carries_the_exclusion_breakdown(self):
        self._write_events(self._event(entity_id="good", prompt_tokens=3,
                                       completion_tokens=4),
                           self._event(timestamp="bad"))

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            run_fairshare(argparse.Namespace(json=True, window=3600.0))
        payload = json.loads(buffer.getvalue())

        self.assertEqual(payload["window"]["events_excluded"], 1)
        self.assertEqual(payload["window"]["exclusion_reasons"],
                         {"invalid_timestamp": 1})
        self.assertFalse(payload["window"]["complete"])

    def test_the_human_report_names_the_count_and_reasons(self):
        self._write_events(self._event(entity_id="good", prompt_tokens=3,
                                       completion_tokens=4),
                           self._event(timestamp="bad"))

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            run_fairshare(argparse.Namespace(json=False, window=3600.0))
        output = buffer.getvalue()

        self.assertIn("INCOMPLETE, some usage not counted", output)
        self.assertIn("1 unusable record excluded", output)
        self.assertIn("invalid_timestamp=1", output)


if __name__ == "__main__":
    unittest.main()
