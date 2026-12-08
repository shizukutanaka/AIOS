"""Pass wave5-aios30: the rolling usage window had no upper bound.

`TokenMeter.window_usage(window, now=T)` documents a window of the last
`window` seconds — the interval [T - window, T]. The scan enforced only the
lower edge: any record with `timestamp >= cutoff` was counted, whenever it
actually happened. Under normal operation every record is written with the
current wall clock, so nothing can be stamped later than the read — the
missing upper edge is invisible.

The wall clock is not monotonic, though, and this project targets exactly the
machines where it steps: bootc appliance images, VMs that get snapshotted and
resumed, boxes whose first NTP sync happens after the network comes up. A
backward step leaves every pre-step record stamped ahead of post-step time.
Those records then counted toward *every* window for the entire rewind
duration — a clock set back an hour inflated the fair-share measurement for
an hour, and the live admission gate read it as heavier usage than existed,
deferring tenants on service nobody consumed. `complete` was True throughout:
the answer was wrong and the reader was told it was trustworthy.

The boundary itself is unchanged: a record exactly at `now` is inside, a
record exactly at the cutoff is inside — both edges inclusive, matching what
the lower edge already did.
"""

from __future__ import annotations

import json
import unittest

from aictl.core.metering import TokenMeter
from tests.support import IsolatedStateTestCase


def _append_event(path, entity: str, timestamp: float,
                  prompt_tokens: int = 1, completion_tokens: int = 1) -> None:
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


class _RewoundClockCase(IsolatedStateTestCase):
    """The file state a backward clock step produces, nothing hand-crafted
    beyond what append order and `time.time()` produce on their own."""

    NOW = 1000.0

    def setUp(self):
        super().setUp()
        self.log_path = self.state_dir / "metering_log.jsonl"
        # Written first, while the clock still read the true time ~990.
        _append_event(self.log_path, "before-jump", 990.0)
        # Written while the clock was wrong — a resumed snapshot, a boot before
        # the first NTP sync — reading ~1500.
        _append_event(self.log_path, "pre-step", 1500.0)
        _append_event(self.log_path, "pre-step", 1501.0)
        # Written after the step corrected the clock back to ~1000 — appended
        # at the end, because the log is append-only regardless of what the
        # clock did.
        _append_event(self.log_path, "post-step", 995.0)
        _append_event(self.log_path, "post-step", 999.0)
        self.meter = TokenMeter(self.state_dir)


class TestFutureRecordsStayOutsideTheWindow(_RewoundClockCase):
    def test_pre_step_records_are_not_counted(self):
        usage = self.meter.window_usage(60.0, now=self.NOW)
        self.assertNotIn("pre-step", usage.buckets)
        self.assertEqual(usage.buckets["post-step"].total_tokens, 4)

    def test_the_result_is_still_complete(self):
        # Skipping future records is not a cap and not a truncation — the
        # window was fully measured, so the reader must not be told otherwise.
        usage = self.meter.window_usage(60.0, now=self.NOW)
        self.assertTrue(usage.complete)

    def test_the_scan_continues_past_future_records(self):
        # Reversed scan order is: post-step in-window, pre-step future, then
        # before-jump — which is inside the window [940, 1000] but sits behind
        # the future records in the file. Stopping the scan at the first
        # future record would silently drop it.
        usage = self.meter.window_usage(60.0, now=self.NOW)
        self.assertEqual(usage.buckets["before-jump"].total_tokens, 2)


class TestTheClockCatchingUp(IsolatedStateTestCase):
    def test_early_records_reenter_the_window_once_now_passes_them(self):
        # They are early, not invalid: written while the clock read ~1500,
        # they belong to the window whose `now` has reached 1520.
        log_path = self.state_dir / "metering_log.jsonl"
        _append_event(log_path, "pre-step", 1500.0)
        _append_event(log_path, "pre-step", 1501.0)
        meter = TokenMeter(self.state_dir)
        self.assertNotIn("pre-step", meter.window_usage(60.0, now=1000.0).buckets)
        usage = meter.window_usage(60.0, now=1520.0)
        self.assertEqual(usage.buckets["pre-step"].total_tokens, 4)


class TestTheBoundaryEdges(IsolatedStateTestCase):
    def setUp(self):
        super().setUp()
        self.log_path = self.state_dir / "metering_log.jsonl"
        self.meter = TokenMeter(self.state_dir)

    def test_a_record_exactly_at_now_is_inside(self):
        now = 1000.0
        _append_event(self.log_path, "at-now", now)
        usage = self.meter.window_usage(60.0, now=now)
        self.assertIn("at-now", usage.buckets)

    def test_a_record_exactly_at_the_cutoff_is_inside(self):
        now = 1000.0
        _append_event(self.log_path, "at-cutoff", now - 60.0)
        _append_event(self.log_path, "inside", now - 30.0)
        usage = self.meter.window_usage(60.0, now=now)
        self.assertIn("at-cutoff", usage.buckets)

    def test_a_record_beyond_now_is_outside_even_within_the_lower_edge(self):
        now = 1000.0
        _append_event(self.log_path, "future", now + 0.5)
        usage = self.meter.window_usage(60.0, now=now)
        self.assertNotIn("future", usage.buckets)
        self.assertTrue(usage.complete)


class TestNormalOperationIsUnchanged(IsolatedStateTestCase):
    def test_records_written_by_record_are_all_counted(self):
        meter = TokenMeter(self.state_dir)
        meter.record("alpha", "m", 3, 4)
        meter.record("beta", "m", 5, 6)
        usage = meter.window_usage(3600)
        self.assertTrue(usage.complete)
        self.assertEqual(usage.buckets["alpha"].total_tokens, 7)
        self.assertEqual(usage.buckets["beta"].total_tokens, 11)


if __name__ == "__main__":
    unittest.main()
