"""Pass wave5-aios31: append order is not timestamp order.

`window_usage()` reads metering_log.jsonl newest-first and used to stop at the
first record older than the cutoff. That is only valid if file order and
timestamp order agree. They do not have to: the log is append-only, while the
wall clock can step backwards and then recover (the same machine class the
upper-bound pass already handled), or concurrent writers can acquire the
append lock in a different order than they read the clock. Either way, an
in-window record can sit behind an older-stamped record in the file.

Stopping there silently dropped everything behind the inversion while still
reporting `complete=True`. The fair-share admission gate reads this window,
so the undercount made a busy tenant look idle. The scan must therefore use
its byte/event caps — not the first old timestamp — as the only termination
condition.
"""

from __future__ import annotations

import json
import unittest

from aictl.core.metering import TokenMeter
from tests.support import IsolatedStateTestCase


def _append_event(path, entity: str, timestamp: float,
                  prompt_tokens: int = 70, completion_tokens: int = 20) -> None:
    event = {
        "timestamp": timestamp,
        "entity_id": entity,
        "model": "m",
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(event) + "\n")


class TestOutOfOrderWindows(IsolatedStateTestCase):
    NOW = 1000.0

    def setUp(self):
        super().setUp()
        self.log_path = self.state_dir / "metering_log.jsonl"
        self.meter = TokenMeter(self.state_dir)

    def test_an_in_window_record_behind_an_old_record_is_counted(self):
        # The state left by appending at true time ~990, stepping the clock
        # back to ~900, appending again, and then recovering to ~1000. The
        # reverse scan meets 900 first; breaking there hid 990.
        _append_event(self.log_path, "before-clock-step", 990.0)
        _append_event(self.log_path, "while-clock-was-back", 900.0, 1, 1)

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertEqual(usage.buckets["before-clock-step"].total_tokens, 90)
        self.assertNotIn("while-clock-was-back", usage.buckets)

    def test_a_fully_scanned_tail_is_still_complete(self):
        _append_event(self.log_path, "before-clock-step", 990.0)
        _append_event(self.log_path, "while-clock-was-back", 900.0, 1, 1)

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertTrue(usage.complete)
        self.assertEqual(usage.events_scanned, 2)

    def test_records_before_the_cutoff_are_still_not_counted(self):
        # Continuing the scan must not widen the window: the lower boundary
        # remains a filter, exactly as it was when it was also a stop condition.
        _append_event(self.log_path, "too-old", 939.9, 1, 1)
        _append_event(self.log_path, "inside", 940.0, 2, 3)

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertNotIn("too-old", usage.buckets)
        self.assertEqual(usage.buckets["inside"].total_tokens, 5)

    def test_the_event_cap_counts_inspected_events_and_still_bounds_the_scan(self):
        # Removing the cutoff break must not remove the work bound. Reverse
        # scan order here is 898, 899, then the in-window 990; with cap=2 the
        # scan stops before reaching 990 and says so. The cap is deliberately
        # about inspected log events — including outside-window ones — because
        # inspecting them is the work being bounded.
        _append_event(self.log_path, "hidden-by-cap", 990.0)
        _append_event(self.log_path, "old-1", 899.0, 1, 1)
        _append_event(self.log_path, "old-2", 898.0, 1, 1)

        usage = self.meter.window_usage(60.0, now=self.NOW, max_events=2)

        self.assertFalse(usage.complete)
        self.assertEqual(usage.events_scanned, 2)
        self.assertNotIn("hidden-by-cap", usage.buckets)


if __name__ == "__main__":
    unittest.main()
