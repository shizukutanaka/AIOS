"""Pass wave5-aios33: validate the values inside each metering event.

The window reader is a safety input for admission, not just a report. Before
this pass it converted fields with bare ``float()``/``int()``: one non-numeric
value raised out of the whole read (which the proxy's fail-open wrapper turned
into an open gate), NaN comparisons silently counted an undatable event as
inside the window, numeric strings were accepted, fractions were truncated,
and negative or non-finite token counts distorted the totals.

If a line is not an event object, its window membership is unknowable; if it
is an object whose timestamp is invalid, membership is likewise unknowable;
and if it is inside the requested window with invalid attribution or token
counts, its usage cannot be accounted for. Those cases exclude the bad input
and return ``complete=False``. Undecodable non-empty lines are also incomplete
evidence: metering updates the cumulative bucket before appending the log
record, so a crash-torn line may represent real usage. Skipping it must not be
reported as clean, complete coverage. The gate already treats incomplete
windows as unsuitable for admission decisions and falls back to cumulative
usage.
"""

from __future__ import annotations

import json
import unittest

from aictl.core.constants import METERING_EVENT_TOKENS_MAX
from aictl.core.metering import TokenMeter
from tests.support import IsolatedStateTestCase


class TestWindowEventValidation(IsolatedStateTestCase):
    NOW = 1000.0

    def setUp(self):
        super().setUp()
        self.log_path = self.state_dir / "metering_log.jsonl"
        self.meter = TokenMeter(self.state_dir)

    def _event(self, **overrides):
        event = {
            "timestamp": self.NOW,
            "entity_id": "bad",
            "model": "m",
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "total_tokens": 2,
        }
        event.update(overrides)
        return event

    def _write(self, *events) -> None:
        with open(self.log_path, "w", encoding="utf-8") as f:
            for event in events:
                f.write(json.dumps(event, allow_nan=True) + "\n")

    def test_a_non_numeric_timestamp_does_not_fail_the_whole_read(self):
        self._write(self._event(timestamp="bad"),
                    self._event(entity_id="good", prompt_tokens=3, completion_tokens=4))

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertFalse(usage.complete)
        self.assertNotIn("bad", usage.buckets)
        self.assertEqual(usage.buckets["good"].total_tokens, 7)

    def test_undatable_timestamps_are_neither_coerced_nor_counted(self):
        for bad_timestamp in ("1000", float("nan"), None, True):
            with self.subTest(timestamp=bad_timestamp):
                self._write(self._event(timestamp=bad_timestamp))

                usage = self.meter.window_usage(60.0, now=self.NOW)

                self.assertFalse(usage.complete)
                self.assertNotIn("bad", usage.buckets)

    def test_invalid_token_values_do_not_raise_or_distort_the_totals(self):
        invalid_values = (
            "bad", float("nan"), float("inf"), -1, 1.5, True,
            METERING_EVENT_TOKENS_MAX + 1,
        )
        for field in ("prompt_tokens", "completion_tokens"):
            for value in invalid_values:
                with self.subTest(field=field, value=value):
                    self._write(self._event(**{field: value}),
                                self._event(entity_id="good", prompt_tokens=3, completion_tokens=4))

                    usage = self.meter.window_usage(60.0, now=self.NOW)

                    self.assertFalse(usage.complete)
                    self.assertNotIn("bad", usage.buckets)
                    self.assertEqual(usage.buckets["good"].total_tokens, 7)

    def test_integral_numeric_token_counts_remain_valid(self):
        self._write(self._event(prompt_tokens=2.0, completion_tokens=3,
                                total_tokens=5))

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertTrue(usage.complete)
        self.assertEqual(usage.buckets["bad"].prompt_tokens, 2)
        self.assertEqual(usage.buckets["bad"].completion_tokens, 3)

    def test_the_token_count_upper_bound_is_inclusive(self):
        self._write(self._event(prompt_tokens=METERING_EVENT_TOKENS_MAX,
                                completion_tokens=0))

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertTrue(usage.complete)
        self.assertEqual(usage.buckets["bad"].prompt_tokens,
                         METERING_EVENT_TOKENS_MAX)

    def test_an_unattributable_in_window_event_makes_the_window_incomplete(self):
        for entity in ("", 12, None):
            with self.subTest(entity=entity):
                self._write(self._event(entity_id=entity),
                            self._event(entity_id="good", prompt_tokens=3, completion_tokens=4))

                usage = self.meter.window_usage(60.0, now=self.NOW)

                self.assertFalse(usage.complete)
                self.assertNotIn("12", usage.buckets)
                self.assertEqual(usage.buckets["good"].total_tokens, 7)

    def test_invalid_tokens_outside_the_window_do_not_affect_its_completeness(self):
        # The bad token count is irrelevant once a valid timestamp places the
        # event outside [cutoff, now]; validating it anyway would make ancient
        # corruption poison every current window forever.
        self._write(self._event(timestamp=self.NOW - 120, prompt_tokens="bad"),
                    self._event(timestamp=self.NOW + 120, completion_tokens=float("nan")),
                    self._event(entity_id="good", prompt_tokens=3, completion_tokens=4))

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertTrue(usage.complete)
        self.assertEqual(set(usage.buckets), {"good"})

    def test_a_committed_non_object_json_record_makes_coverage_unknown(self):
        good = json.dumps(self._event(entity_id="good", prompt_tokens=3,
                                      completion_tokens=4))
        self.log_path.write_text("null\n" + good + "\n", encoding="utf-8")

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertFalse(usage.complete)
        self.assertEqual(usage.buckets["good"].total_tokens, 7)

    def test_a_torn_json_frame_is_incomplete_without_hiding_good_events(self):
        # This is the crash-recovery shape pinned by metering_append_recovery:
        # a partial final write followed by a newline before the next event.
        # The good events remain readable, but the torn write may have been
        # real usage already included in the cumulative bucket, so coverage is
        # not complete.
        good = json.dumps(self._event(entity_id="good", prompt_tokens=3,
                                      completion_tokens=4))
        torn = json.dumps(self._event(entity_id="torn"))[:40]
        self.log_path.write_text(good + "\n" + torn + "\n", encoding="utf-8")

        usage = self.meter.window_usage(60.0, now=self.NOW)

        self.assertFalse(usage.complete)
        self.assertEqual(usage.buckets["good"].total_tokens, 7)


if __name__ == "__main__":
    unittest.main()
