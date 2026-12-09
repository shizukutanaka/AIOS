"""Regression tests for metering-log recovery after a torn append."""

import json
import multiprocessing as mp
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aictl.core.metering import TokenMeter


def _record_worker(arg):
    state_dir, count = arg
    meter = TokenMeter(Path(state_dir))
    for _ in range(count):
        meter.record("shared-entity", "model", 5, 7)


def _write_legacy_bucket(state_dir: Path, entity: str, quota_per_minute: int) -> None:
    now = time.time()
    # This is the v1.5 metering.json shape: quota_tokens_per_minute already
    # existed, but tokens_this_minute/minute_start did not.
    (state_dir / "metering.json").write_text(json.dumps({
        entity: {
            "entity_id": entity,
            "entity_type": "apikey",
            "prompt_tokens": 90,
            "completion_tokens": 0,
            "total_tokens": 90,
            "request_count": 1,
            "first_request_at": now - 30,
            "last_request_at": now - 30,
            "quota_tokens_per_day": 0,
            "quota_tokens_per_month": 0,
            "quota_tokens_per_minute": quota_per_minute,
            "tokens_today": 90,
            "tokens_this_month": 90,
            "today_date": time.strftime("%Y-%m-%d"),
            "month_date": time.strftime("%Y-%m"),
        }
    }))


def _append_metering_event(state_dir: Path, entity: str, timestamp: float,
                           prompt_tokens: int, completion_tokens: int) -> None:
    event = {
        "timestamp": timestamp,
        "entity_id": entity,
        "model": "legacy-model",
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
        "latency_ms": 1.0,
    }
    with open(state_dir / "metering_log.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(event) + "\n")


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


class TestConcurrentTokenMetering(unittest.TestCase):
    def test_concurrent_records_have_no_lost_updates(self):
        workers = 6
        records_per_worker = 12
        with tempfile.TemporaryDirectory() as d:
            ctx = mp.get_context("spawn")
            with ctx.Pool(workers) as pool:
                pool.map(_record_worker, [(d, records_per_worker)] * workers)

            usage = TokenMeter(Path(d)).get_usage("shared-entity")

        self.assertIsNotNone(usage)
        self.assertEqual(usage.request_count, workers * records_per_worker)
        self.assertEqual(usage.total_tokens, workers * records_per_worker * 12)


class TestLegacyMeteringMigration(unittest.TestCase):
    def test_legacy_minute_usage_is_reconstructed_before_quota_check(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            entity = "legacy-key"
            now = time.time()
            _write_legacy_bucket(state_dir, entity, quota_per_minute=100)
            with open(state_dir / "metering_log.jsonl", "w", encoding="utf-8") as f:
                f.write('{"timestamp": ' + "1" * 5000 + '}\n')
            _append_metering_event(state_dir, entity, now - 30, 70, 20)

            meter = TokenMeter(state_dir)
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.tokens_this_minute, 90)
            self.assertEqual(usage.minute_start, now - 30)

            # The configured minute budget is 100. Counting the 90 tokens from
            # the pre-upgrade log, another 20 must be rejected; the pre-fix
            # default of tokens_this_minute=0 admitted them.
            self.assertFalse(meter.record(entity, "legacy-model", 10, 10))

    def test_current_schema_minute_fields_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            entity = "current-key"
            now = time.time()
            (state_dir / "metering.json").write_text(json.dumps({
                entity: {
                    "entity_id": entity,
                    "entity_type": "apikey",
                    "quota_tokens_per_minute": 100,
                    "tokens_this_minute": 5,
                    "minute_start": now,
                }
            }))
            _append_metering_event(state_dir, entity, now - 5, 70, 20)

            usage = TokenMeter(state_dir).get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.tokens_this_minute, 5)
            self.assertEqual(usage.minute_start, now)


def _write_raw_log(state_dir: Path, lines: list[str]) -> None:
    with open(state_dir / "metering_log.jsonl", "w", encoding="utf-8") as f:
        for line in lines:
            f.write(line + "\n")


def _raw_event(entity: str, timestamp, prompt_tokens, completion_tokens) -> str:
    return json.dumps({
        "timestamp": timestamp, "entity_id": entity, "model": "legacy-model",
        "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
    })


class TestLegacyReconstructionQuarantine(unittest.TestCase):
    """Legacy minute-window reconstruction follows the quarantine policy:
    events that fail the readers' canonical validation contribute nothing
    and mark the window incomplete, and record() fails the per-minute
    quota check closed while that window is live."""

    def _legacy_meter(self, state_dir: Path, entity: str,
                      lines: list[str] | None) -> TokenMeter:
        _write_legacy_bucket(state_dir, entity, quota_per_minute=100)
        if lines is not None:
            _write_raw_log(state_dir, lines)
        return TokenMeter(state_dir)

    def test_fractional_event_is_quarantined_not_truncated(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 30, 10.9, 0)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            # Pre-fix this reconstructed 10 (truncated) and admitted more.
            self.assertEqual(usage.tokens_this_minute, 0)
            self.assertFalse(usage.minute_window_complete)
            self.assertFalse(meter.record(entity, "m", 20, 0))

    def test_string_token_event_no_longer_passes_quota_silently(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 30, "5000", 0)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.tokens_this_minute, 0)
            self.assertFalse(usage.minute_window_complete)
            # Pre-fix the event vanished and the quota check admitted this.
            self.assertFalse(meter.record(entity, "m", 20, 0))

    def test_negative_event_is_not_clamped_and_taints_window(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 30, -500, 0),
                _raw_event(entity, now - 20, 10, 0)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            # The valid event still counts exactly; the negative one is
            # quarantined rather than clamped into the sum.
            self.assertEqual(usage.tokens_this_minute, 10)
            self.assertFalse(usage.minute_window_complete)
            # 10 + 5 fits the quota numerically, but partial evidence must
            # not be enforced as if it were complete.
            self.assertFalse(meter.record(entity, "m", 5, 0))

    def test_event_above_canonical_max_is_quarantined(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 30, 2**63, 0)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.tokens_this_minute, 0)
            self.assertFalse(usage.minute_window_complete)
            self.assertFalse(meter.record(entity, "m", 20, 0))

    def test_event_at_canonical_max_is_counted(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 30, 2**63 - 1, 0)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.tokens_this_minute, 2**63 - 1)
            self.assertTrue(usage.minute_window_complete)

    def test_invalid_event_in_superseded_window_does_not_taint(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 300, "x", 0),
                _raw_event(entity, now - 30, 40, 10)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.tokens_this_minute, 50)
            self.assertTrue(usage.minute_window_complete)
            self.assertTrue(meter.record(entity, "m", 20, 0))

    def test_tainted_window_heals_after_expiry(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 90, "x", 0)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertFalse(usage.minute_window_complete)
            # The tainted window started 90s ago, so the reset on record()
            # clears it instead of blocking forever.
            self.assertTrue(meter.record(entity, "m", 20, 0))
            healed = meter.get_usage(entity)
            self.assertIsNotNone(healed)
            self.assertTrue(healed.minute_window_complete)
            self.assertEqual(healed.tokens_this_minute, 20)

    def test_unplaceable_event_anchors_at_last_request_at(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, "soon", 10, 0)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertFalse(usage.minute_window_complete)
            stored = json.loads((state_dir / "metering.json").read_text())
            self.assertAlmostEqual(usage.minute_start,
                                   stored[entity]["last_request_at"], delta=1.0)
            self.assertFalse(meter.record(entity, "m", 20, 0))
            self.assertLess(now - usage.minute_start, 60)

    def test_missing_log_is_a_complete_empty_window(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            meter = self._legacy_meter(state_dir, entity, None)
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.tokens_this_minute, 0)
            self.assertTrue(usage.minute_window_complete)
            self.assertTrue(meter.record(entity, "m", 20, 0))

    def test_minute_window_complete_round_trips_and_is_type_guarded(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 30, 40, 10)])
            self.assertTrue(meter.record(entity, "m", 20, 0))
            stored = json.loads((state_dir / "metering.json").read_text())
            self.assertIs(stored[entity]["minute_window_complete"], True)
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            _write_legacy_bucket(state_dir, entity, quota_per_minute=100)
            stored = json.loads((state_dir / "metering.json").read_text())
            stored[entity]["tokens_this_minute"] = 0
            stored[entity]["minute_start"] = time.time()
            stored[entity]["minute_window_complete"] = "yes"
            (state_dir / "metering.json").write_text(json.dumps(stored))
            self.assertIsNone(TokenMeter(state_dir).get_usage(entity))


class TestLegacyReconstructionQuarantineVisibility(unittest.TestCase):
    """The quarantine policy's observability: minute_window_complete says
    a rebuilt window lost evidence, and minute_window_quarantined_events
    says how much. The count is positional like the taint — it charges
    only the current window — and it persists with the bucket so the
    status surfaces (meter --json, daemon status, MCP) that serialize
    buckets carry it without new plumbing."""

    def _legacy_meter(self, state_dir: Path, entity: str,
                      lines: list[str] | None) -> TokenMeter:
        _write_legacy_bucket(state_dir, entity, quota_per_minute=100)
        if lines is not None:
            _write_raw_log(state_dir, lines)
        return TokenMeter(state_dir)

    def test_quarantined_events_are_counted_for_the_current_window(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 30, 40, 10),
                _raw_event(entity, now - 25, 10.9, 0),
                _raw_event(entity, now - 20, "5000", 0),
                _raw_event(entity, now - 15, -5, 0)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            # The valid event still counts exactly; the three invalid ones
            # are reported as quarantined instead of vanishing silently.
            self.assertEqual(usage.tokens_this_minute, 50)
            self.assertFalse(usage.minute_window_complete)
            self.assertEqual(usage.minute_window_quarantined_events, 3)

    def test_unplaceable_events_are_counted(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 30, 40, 10),
                _raw_event(entity, "soon", 10, 0)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertFalse(usage.minute_window_complete)
            self.assertEqual(usage.minute_window_quarantined_events, 1)

    def test_quarantined_event_in_superseded_window_is_not_counted(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 300, "x", 0),
                _raw_event(entity, now - 30, 40, 10)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            # Positional, like the taint: the superseded window's loss is
            # not charged against the current, complete window.
            self.assertTrue(usage.minute_window_complete)
            self.assertEqual(usage.minute_window_quarantined_events, 0)

    def test_complete_window_reports_zero_quarantined(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 30, 40, 10)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertTrue(usage.minute_window_complete)
            self.assertEqual(usage.minute_window_quarantined_events, 0)

    def test_quarantine_count_round_trips_through_a_save(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 25, 10.9, 0),
                _raw_event(entity, now - 20, "5000", 0),
                _raw_event(entity, now - 30, 40, 10)])
            # set_quota loads (reconstructing) and saves without touching
            # the window, so the rebuilt count is what gets persisted.
            meter.set_quota(entity, per_day=1000)
            stored = json.loads((state_dir / "metering.json").read_text())
            self.assertEqual(
                stored[entity]["minute_window_quarantined_events"], 2)
            # The saved bucket is current-schema, so a fresh load reads the
            # count back from the file instead of reconstructing.
            usage = TokenMeter(state_dir).get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertFalse(usage.minute_window_complete)
            self.assertEqual(usage.minute_window_quarantined_events, 2)

    def test_quarantine_count_is_type_guarded(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            _write_legacy_bucket(state_dir, entity, quota_per_minute=100)
            stored = json.loads((state_dir / "metering.json").read_text())
            stored[entity]["tokens_this_minute"] = 0
            stored[entity]["minute_start"] = time.time()
            stored[entity]["minute_window_complete"] = True
            stored[entity]["minute_window_quarantined_events"] = "many"
            (state_dir / "metering.json").write_text(json.dumps(stored))
            self.assertIsNone(TokenMeter(state_dir).get_usage(entity))

    def test_quarantine_count_clears_when_the_window_heals(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 90, "x", 0)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertFalse(usage.minute_window_complete)
            self.assertEqual(usage.minute_window_quarantined_events, 1)
            # The tainted window started 90s ago, so record() resets it —
            # and the count, which describes that window, clears with it.
            self.assertTrue(meter.record(entity, "m", 20, 0))
            healed = meter.get_usage(entity)
            self.assertIsNotNone(healed)
            self.assertTrue(healed.minute_window_complete)
            self.assertEqual(healed.minute_window_quarantined_events, 0)

    def test_truncated_tail_counts_quarantined_events_in_the_tail(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            lines = [
                _raw_event("other-key", now - 3600, 1, 1),
                _raw_event("other-key", now - 3500, 1, 1),
                _raw_event("other-key", now - 3400, 1, 1),
                _raw_event(entity, now - 30, 40, 10),
                _raw_event(entity, now - 20, "x", 0),
            ]
            meter = self._legacy_meter(state_dir, entity, lines)
            size = sum(len(line.encode("utf-8")) + 1 for line in lines)
            head = sum(len(line.encode("utf-8")) + 1 for line in lines[:2])
            with mock.patch("aictl.core.metering.METERING_WINDOW_TAIL_BYTES",
                            size - head):
                usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            # Incomplete because the tail is truncated; the count still
            # reports the event the tail scan itself quarantined.
            self.assertFalse(usage.minute_window_complete)
            self.assertEqual(usage.tokens_this_minute, 50)
            self.assertEqual(usage.minute_window_quarantined_events, 1)

    def test_quarantine_reasons_split_by_failed_validation(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 30, 40, 10),
                _raw_event(entity, now - 25, 10.9, 0),
                _raw_event(entity, now - 20, "5000", 0),
                _raw_event(entity, "soon", 10, 0)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            # The total says how much evidence was lost; the reasons say
            # which validation each lost event failed, and they sum to it.
            self.assertEqual(usage.minute_window_quarantined_events, 3)
            self.assertEqual(usage.minute_window_quarantine_reasons,
                             {"invalid_timestamp": 1,
                              "invalid_token_count": 2})
            self.assertEqual(
                sum(usage.minute_window_quarantine_reasons.values()),
                usage.minute_window_quarantined_events)

    def test_quarantine_reasons_in_superseded_window_are_not_charged(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 300, "x", 0),
                _raw_event(entity, now - 30, 40, 10)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            # Positional like the count: the superseded window's reasons
            # are not charged against the current, complete window.
            self.assertTrue(usage.minute_window_complete)
            self.assertEqual(usage.minute_window_quarantine_reasons, {})

    def test_quarantine_reasons_round_trip_through_a_save(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 25, 10.9, 0),
                _raw_event(entity, "soon", 10, 0),
                _raw_event(entity, now - 30, 40, 10)])
            meter.set_quota(entity, per_day=1000)
            stored = json.loads((state_dir / "metering.json").read_text())
            self.assertEqual(
                stored[entity]["minute_window_quarantine_reasons"],
                {"invalid_timestamp": 1, "invalid_token_count": 1})
            usage = TokenMeter(state_dir).get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.minute_window_quarantine_reasons,
                             {"invalid_timestamp": 1,
                              "invalid_token_count": 1})

    def test_quarantine_reasons_are_type_guarded(self):
        bad_values = [
            "many",
            ["invalid_timestamp"],
            {"raw_event_value": 1},
            {"invalid_timestamp": "one"},
            {"invalid_timestamp": True},
            {"invalid_timestamp": -1},
            {"invalid_timestamp": 1.5},
        ]
        for bad in bad_values:
            with self.subTest(bad=bad), \
                    tempfile.TemporaryDirectory() as td:
                state_dir, entity = Path(td), "legacy-key"
                _write_legacy_bucket(state_dir, entity, quota_per_minute=100)
                stored = json.loads((state_dir / "metering.json").read_text())
                stored[entity]["tokens_this_minute"] = 0
                stored[entity]["minute_start"] = time.time()
                stored[entity]["minute_window_complete"] = True
                stored[entity]["minute_window_quarantined_events"] = 0
                stored[entity]["minute_window_quarantine_reasons"] = bad
                (state_dir / "metering.json").write_text(json.dumps(stored))
                self.assertIsNone(TokenMeter(state_dir).get_usage(entity))

    def test_quarantine_reasons_clear_when_the_window_heals(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 90, "x", 0)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.minute_window_quarantine_reasons,
                             {"invalid_token_count": 1})
            self.assertTrue(meter.record(entity, "m", 20, 0))
            healed = meter.get_usage(entity)
            self.assertIsNotNone(healed)
            self.assertTrue(healed.minute_window_complete)
            self.assertEqual(healed.minute_window_quarantined_events, 0)
            self.assertEqual(healed.minute_window_quarantine_reasons, {})

    def test_truncated_tail_reports_quarantine_reasons(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            lines = [
                _raw_event("other-key", now - 3600, 1, 1),
                _raw_event("other-key", now - 3500, 1, 1),
                _raw_event("other-key", now - 3400, 1, 1),
                _raw_event(entity, now - 30, 40, 10),
                _raw_event(entity, now - 20, "x", 0),
            ]
            meter = self._legacy_meter(state_dir, entity, lines)
            size = sum(len(line.encode("utf-8")) + 1 for line in lines)
            head = sum(len(line.encode("utf-8")) + 1 for line in lines[:2])
            with mock.patch("aictl.core.metering.METERING_WINDOW_TAIL_BYTES",
                            size - head):
                usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.minute_window_quarantined_events, 1)
            self.assertEqual(usage.minute_window_quarantine_reasons,
                             {"invalid_token_count": 1})


class TestQuarantineHasNoCumulativeAggregate(unittest.TestCase):
    """Quarantine observability is derivation-only, by design.

    Record rejections get a persistent cumulative aggregate
    (metering_rejections.json) because each rejection happens once, at
    write time, and the rejected record is written nowhere else — the
    aggregate is its only trace. Quarantine is the opposite shape: the
    events stay in the append-only log and their counts are re-derived
    from it on every load, so a cumulative counter incremented at
    derivation time would count loads, not events. The population is
    also closed — record() canonicalizes new writes, so only legacy
    reconstruction can quarantine. These tests pin the absence of a
    cumulative quarantine aggregate as a design decision, not a gap.
    """

    def _legacy_meter(self, state_dir: Path, entity: str,
                      lines: list[str]) -> TokenMeter:
        _write_legacy_bucket(state_dir, entity, quota_per_minute=100)
        _write_raw_log(state_dir, lines)
        return TokenMeter(state_dir)

    @staticmethod
    def _state_files(state_dir: Path) -> set[str]:
        return {p.name for p in state_dir.iterdir()
                if not p.name.endswith(".lock")}

    def test_quarantine_counts_are_rederived_identically_on_repeated_loads(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 30, 40, 10),
                _raw_event(entity, now - 25, 10.9, 0),
                _raw_event(entity, now - 20, "5000", 0),
                _raw_event(entity, "soon", 10, 0)])
            # Derivation is a pure function of the log: every load —
            # through any read path, any number of times — reports the
            # same count and reasons. Nothing accumulates between loads.
            for _ in range(3):
                usage = meter.get_usage(entity)
                self.assertIsNotNone(usage)
                self.assertEqual(usage.minute_window_quarantined_events, 3)
                self.assertEqual(usage.minute_window_quarantine_reasons,
                                 {"invalid_timestamp": 1,
                                  "invalid_token_count": 2})
            listed = {b.entity_id: b for b in meter.list_usage()}
            self.assertEqual(
                listed[entity].minute_window_quarantined_events, 3)

    def test_quarantine_never_creates_a_persistent_aggregate(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 90, "x", 0)])
            expected = {"metering.json", "metering_log.jsonl"}
            # Reconstruction on a read-only load writes nothing.
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.minute_window_quarantined_events, 1)
            self.assertEqual(self._state_files(state_dir), expected)
            # A save path persists the rebuilt bucket, not an aggregate.
            meter.set_quota(entity, per_day=1000)
            self.assertEqual(self._state_files(state_dir), expected)
            # Healing the window clears the counts and still leaves no
            # cumulative trace behind: the episode's evidence is the log
            # itself, which reconstruction never modifies.
            self.assertTrue(meter.record(entity, "m", 20, 0))
            healed = meter.get_usage(entity)
            self.assertIsNotNone(healed)
            self.assertEqual(healed.minute_window_quarantined_events, 0)
            self.assertEqual(self._state_files(state_dir), expected)

    def test_quarantine_does_not_feed_the_rejection_aggregate(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            meter = self._legacy_meter(state_dir, entity, [
                _raw_event(entity, now - 25, 10.9, 0),
                _raw_event(entity, "soon", 10, 0)])
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.minute_window_quarantined_events, 2)
            # The two observability channels stay separate: the rejection
            # aggregate counts write-path rejections only, and quarantine
            # — a read-side derivation — never appears in it.
            self.assertEqual(meter.rejection_stats(),
                             {"total": 0, "reasons": {}})
            self.assertFalse(
                (state_dir / "metering_rejections.json").exists())


class TestLegacyReconstructionScanCap(unittest.TestCase):
    """The reconstruction scan is bounded to a tail of the log, like
    window_usage(): a tail that cannot reach the start of the file yields
    a partial window, which is marked incomplete so record() fails the
    per-minute quota check closed instead of enforcing a partial sum."""

    def _meter_with_log(self, state_dir: Path, entity: str,
                        lines: list[str]) -> TokenMeter:
        _write_legacy_bucket(state_dir, entity, quota_per_minute=100)
        _write_raw_log(state_dir, lines)
        return TokenMeter(state_dir)

    @staticmethod
    def _written_size(lines: list[str]) -> int:
        return sum(len(line.encode("utf-8")) + 1 for line in lines)

    def test_truncated_tail_marks_window_incomplete_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            lines = [
                _raw_event("other-key", now - 3600, 1, 1),
                _raw_event("other-key", now - 3500, 1, 1),
                _raw_event("other-key", now - 3400, 1, 1),
                _raw_event(entity, now - 300, 7, 3),
                _raw_event(entity, now - 30, 40, 10),
                _raw_event(entity, now - 20, 1, 1),
            ]
            meter = self._meter_with_log(state_dir, entity, lines)
            # The tail covers the entity's windows but not the head of the
            # file, so the rebuilt window is a partial answer.
            cap = self._written_size(lines) - self._written_size(lines[:2])
            with mock.patch("aictl.core.metering.METERING_WINDOW_TAIL_BYTES",
                            cap):
                usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.tokens_this_minute, 52)
            self.assertFalse(usage.minute_window_complete)
            # 52 + 20 fits the quota of 100 numerically, but the window is
            # known-partial, so admission fails closed while it is live.
            with mock.patch("aictl.core.metering.METERING_WINDOW_TAIL_BYTES",
                            cap):
                self.assertFalse(meter.record(entity, "m", 20, 0))

    def test_log_exactly_at_cap_is_complete_and_exact(self):
        lines_for = lambda now: [  # noqa: E731 - small local builder
            _raw_event("legacy-key", now - 30, 40, 10),
            _raw_event("legacy-key", now - 20, 1, 1),
        ]
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            lines = lines_for(time.time())
            meter = self._meter_with_log(state_dir, entity, lines)
            size = self._written_size(lines)
            with mock.patch("aictl.core.metering.METERING_WINDOW_TAIL_BYTES",
                            size):
                usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.tokens_this_minute, 52)
            self.assertTrue(usage.minute_window_complete)
            with mock.patch("aictl.core.metering.METERING_WINDOW_TAIL_BYTES",
                            size):
                self.assertTrue(meter.record(entity, "m", 20, 0))
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            lines = lines_for(time.time())
            meter = self._meter_with_log(state_dir, entity, lines)
            size = self._written_size(lines)
            # One byte less and the tail no longer reaches the first line:
            # the same log now reports an incomplete window.
            with mock.patch("aictl.core.metering.METERING_WINDOW_TAIL_BYTES",
                            size - 1):
                usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertFalse(usage.minute_window_complete)

    def test_huge_log_with_default_cap_is_bounded_and_incomplete(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            filler = _raw_event("other-key", now - 3600, 1, 1)
            lines = [filler] * 40_000 + [
                _raw_event(entity, now - 30, 40, 10),
                _raw_event(entity, now - 20, 1, 1),
            ]
            # Sanity: the log really exceeds the production tail cap.
            self.assertGreater(self._written_size(lines),
                               4 * 1024 * 1024)
            meter = self._meter_with_log(state_dir, entity, lines)
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.tokens_this_minute, 52)
            self.assertFalse(usage.minute_window_complete)
            self.assertFalse(meter.record(entity, "m", 20, 0))

    def test_truncated_tail_anchors_incomplete_window_at_last_activity(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            now = time.time()
            lines = [
                _raw_event(entity, now - 119, 1, 0),   # window A start
                _raw_event(entity, now - 60, 30, 0),   # window A, 59s on
                _raw_event(entity, now - 58, 2, 0),    # window B start
            ]
            meter = self._meter_with_log(state_dir, entity, lines)
            # Full-scan truth: the final window is B alone.
            usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertTrue(usage.minute_window_complete)
            self.assertEqual(usage.tokens_this_minute, 2)
            self.assertAlmostEqual(usage.minute_start, now - 58, delta=1.0)
            # Cut the tail into the middle of the window-A start line. A
            # tail-local scan groups the surviving two events into one
            # window starting at now-60 with a merged total of 32 — neither
            # value is the true final window's. The reported window must
            # be incomplete and anchored at the last logged activity
            # (now-58), so the fail-closed period covers window B's whole
            # remaining life instead of expiring at now-60 + 60s.
            size = self._written_size(lines)
            cap = size - (len(lines[0].encode("utf-8")) + 1) + 5
            with mock.patch("aictl.core.metering.METERING_WINDOW_TAIL_BYTES",
                            cap):
                usage = meter.get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertFalse(usage.minute_window_complete)
            self.assertEqual(usage.tokens_this_minute, 32)
            self.assertAlmostEqual(usage.minute_start, now - 58, delta=1.0)
            with mock.patch("aictl.core.metering.METERING_WINDOW_TAIL_BYTES",
                            cap):
                self.assertFalse(meter.record(entity, "m", 20, 0))

    def test_unreadable_log_is_an_incomplete_window(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir, entity = Path(td), "legacy-key"
            _write_legacy_bucket(state_dir, entity, quota_per_minute=100)
            # A directory where the log should be makes the read fail with
            # an OSError that is not FileNotFoundError.
            (state_dir / "metering_log.jsonl").mkdir()
            usage = TokenMeter(state_dir).get_usage(entity)
            self.assertIsNotNone(usage)
            self.assertEqual(usage.tokens_this_minute, 0)
            self.assertFalse(usage.minute_window_complete)


if __name__ == "__main__":
    unittest.main()
