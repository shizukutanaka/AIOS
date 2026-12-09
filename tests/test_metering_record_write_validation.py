"""Write-side validation for new metering records.

The rolling-window reader treats fractional, boolean, non-finite, oversized,
or unattributable in-window token events as invalid evidence. ``record()`` must
not create that shape itself: finite negative counts keep the established
clamp-to-zero behaviour, integral numeric values are canonicalized to ``int``,
and the invalid shapes raise before either metering store is touched.
"""

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aictl.core.constants import METERING_EVENT_TOKENS_MAX
from aictl.core.metering import TokenMeter
from tests.support import IsolatedStateTestCase


class TestRecordWriteValidation(IsolatedStateTestCase):
    def setUp(self):
        super().setUp()
        self.meter = TokenMeter(self.state_dir)

    def _assert_no_stores_written(self):
        self.assertFalse((self.state_dir / "metering.json").exists())
        self.assertFalse((self.state_dir / "metering_log.jsonl").exists())

    def test_positive_fractional_token_counts_are_rejected_before_writing(self):
        for field in ("prompt_tokens", "completion_tokens"):
            with self.subTest(field=field):
                values = {"prompt_tokens": 1, "completion_tokens": 1}
                values[field] = 1.5

                with self.assertRaises(ValueError):
                    self.meter.record("entity", "model",
                                      values["prompt_tokens"],
                                      values["completion_tokens"])
                self._assert_no_stores_written()

    def test_bool_numeric_string_and_none_token_counts_are_rejected(self):
        invalid_values = (True, False, "7", None)
        for value in invalid_values:
            with self.subTest(value=value):
                with self.assertRaises(TypeError):
                    self.meter.record("entity", "model", value, 0)
                self._assert_no_stores_written()

    def test_non_finite_token_counts_are_rejected_before_writing(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.meter.record("entity", "model", value, 0)
                self._assert_no_stores_written()

    def test_token_counts_above_the_reader_bound_are_rejected_before_writing(self):
        for value in (METERING_EVENT_TOKENS_MAX + 1, 10**100):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.meter.record("entity", "model", value, 0)
                self._assert_no_stores_written()

    def test_negative_finite_token_counts_keep_the_zero_clamp(self):
        self.assertTrue(self.meter.record("entity", "model", -5, -0.5))

        bucket = self.meter.get_usage("entity")
        self.assertIsNotNone(bucket)
        self.assertEqual(bucket.prompt_tokens, 0)
        self.assertEqual(bucket.completion_tokens, 0)
        self.assertEqual(bucket.total_tokens, 0)

        event = json.loads((self.state_dir / "metering_log.jsonl").read_text())
        self.assertEqual(event["prompt_tokens"], 0)
        self.assertEqual(event["completion_tokens"], 0)
        self.assertEqual(event["total_tokens"], 0)

    def test_integral_float_token_counts_are_canonicalized_to_int(self):
        self.assertTrue(self.meter.record("entity", "model", 2.0, 3.0))

        event = json.loads((self.state_dir / "metering_log.jsonl").read_text())
        self.assertEqual(event["prompt_tokens"], 2)
        self.assertEqual(event["completion_tokens"], 3)
        self.assertIs(type(event["prompt_tokens"]), int)
        self.assertIs(type(event["completion_tokens"]), int)

        usage = self.meter.window_usage(60.0)
        self.assertTrue(usage.complete)
        self.assertEqual(usage.buckets["entity"].total_tokens, 5)

    def test_the_reader_upper_bound_remains_inclusive_for_new_writes(self):
        self.assertTrue(self.meter.record(
            "entity", "model", METERING_EVENT_TOKENS_MAX, 0))

        usage = self.meter.window_usage(60.0)
        self.assertTrue(usage.complete)
        self.assertEqual(usage.buckets["entity"].prompt_tokens,
                         METERING_EVENT_TOKENS_MAX)

    def test_unattributable_entities_are_rejected_before_writing(self):
        with self.assertRaises(ValueError):
            self.meter.record("", "model", 1, 1)
        self._assert_no_stores_written()

        for entity in (12, None, True):
            with self.subTest(entity=entity):
                with self.assertRaises(TypeError):
                    self.meter.record(entity, "model", 1, 1)
                self._assert_no_stores_written()

    def test_non_string_entity_type_is_rejected_before_writing(self):
        with self.assertRaises(TypeError):
            self.meter.record("entity", "model", 1, 1, entity_type=12)
        self._assert_no_stores_written()


if __name__ == "__main__":
    unittest.main()
