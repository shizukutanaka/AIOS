"""Operator visibility for write-side metering rejections.

`record()` rejects usage shapes that would corrupt the ledger, while the proxy
intentionally never fails the inference request because metering failed. The
rejection therefore needs a separate, privacy-safe signal: persistent counts
by stable validation reason, exposed without token values or identifiers.
"""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aictl.core.constants import METERING_EVENT_TOKENS_MAX
from aictl.core.metering import TokenMeter
from tests.support import IsolatedStateTestCase


class TestRecordRejectionAggregate(IsolatedStateTestCase):
    def setUp(self):
        super().setUp()
        self.meter = TokenMeter(self.state_dir)

    def test_rejections_are_aggregated_by_stable_reason(self):
        invalid_calls = (
            ("entity", "model", 1.5, 0),           # fractional prompt tokens
            ("entity", "model", 0, float("inf")),  # non-finite completion tokens
            ("entity", "model", True, 0),          # bool prompt tokens
            ("entity", "model", METERING_EVENT_TOKENS_MAX + 1, 0),
            ("", "model", 1, 1),                   # unattributable entity
        )
        for call in invalid_calls:
            with self.subTest(call=call):
                with self.assertRaises((TypeError, ValueError)):
                    self.meter.record(*call)

        stats = self.meter.rejection_stats()
        self.assertEqual(stats["total"], len(invalid_calls))
        self.assertEqual(stats["reasons"], {
            "invalid_entity_id_empty": 1,
            "invalid_prompt_tokens_non_integral": 1,
            "invalid_completion_tokens_non_finite": 1,
            "invalid_prompt_tokens_type": 1,
            "invalid_prompt_tokens_out_of_range": 1,
        })

    def test_rejection_output_contains_no_usage_values_or_identifiers(self):
        secretish_entity = "entity-should-not-appear"
        private_model = "private-model-should-not-appear"
        with self.assertRaises(ValueError):
            self.meter.record(secretish_entity, private_model, 123456.5, 0)

        raw = (self.state_dir / "metering_rejections.json").read_text()
        self.assertNotIn(secretish_entity, raw)
        self.assertNotIn(private_model, raw)
        self.assertNotIn("123456.5", raw)
        self.assertEqual(set(json.loads(raw)), {"total", "reasons"})

    def test_valid_records_do_not_create_rejection_state(self):
        self.assertTrue(self.meter.record("entity", "model", 2, 3))

        self.assertEqual(self.meter.rejection_stats(),
                         {"total": 0, "reasons": {}})
        self.assertFalse((self.state_dir / "metering_rejections.json").exists())

    def test_corrupt_advisory_state_never_changes_the_rejection(self):
        (self.state_dir / "metering_rejections.json").write_text("not json")

        with self.assertRaises(ValueError):
            self.meter.record("entity", "model", 1.5, 0)

        stats = self.meter.rejection_stats()
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["reasons"],
                         {"invalid_prompt_tokens_non_integral": 1})

    def test_unknown_reason_labels_are_not_republished(self):
        foreign = "entity-or-model-must-not-be-republished"
        (self.state_dir / "metering_rejections.json").write_text(json.dumps({
            "total": 99,
            "reasons": {foreign: 4,
                        "invalid_prompt_tokens_type": 2},
        }))

        stats = self.meter.rejection_stats()
        self.assertEqual(stats, {"total": 2,
                                 "reasons": {"invalid_prompt_tokens_type": 2}})
        self.assertNotIn(foreign, json.dumps(stats))


class _ProxyStub:
    """Binds the real proxy metering path to a socket-free handler."""

    from aictl.daemon.proxy import ProxyHandler as _H
    _meter_tokens = _H._meter_tokens

    def __init__(self, state_dir: Path, bearer: str = ""):
        self.store = type("S", (), {"dir": state_dir})()
        self.headers = {}
        if bearer:
            self.headers["Authorization"] = f"Bearer {bearer}"
        self.wfile = io.BytesIO()


class TestProxyRejectionVisibility(IsolatedStateTestCase):
    def test_proxy_swallowing_metering_failure_still_leaves_aggregate(self):
        bearer = "aios-secret-should-not-appear"
        entity_hint = "secret-should-not-appear"
        model = "proxy-private-model"
        response = json.dumps({
            "usage": {"prompt_tokens": 1.5, "completion_tokens": 2},
        }).encode()

        stub = _ProxyStub(self.state_dir, bearer=bearer)
        stub._meter_tokens({"model": model}, response)  # must not raise

        stats = TokenMeter(self.state_dir).rejection_stats()
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["reasons"],
                         {"invalid_prompt_tokens_non_integral": 1})
        self.assertFalse((self.state_dir / "metering.json").exists())
        self.assertFalse((self.state_dir / "metering_log.jsonl").exists())
        raw = (self.state_dir / "metering_rejections.json").read_text()
        self.assertNotIn(entity_hint, raw)
        self.assertNotIn(model, raw)
        self.assertNotIn("1.5", raw)

    def test_aiosd_metering_endpoint_includes_the_aggregate(self):
        with self.assertRaises(ValueError):
            TokenMeter(self.state_dir).record("entity", "model", 1.5, 0)
        from aictl.core.state import StateStore
        from aictl.daemon.aiosd import AIOSHandler

        handler = AIOSHandler.__new__(AIOSHandler)
        handler.store = StateStore(self.state_dir)
        captured = {}
        handler._json_response = lambda data, status=200: captured.update(
            {"data": data, "status": status})

        handler._metering_status()

        self.assertEqual(captured["status"], 200)
        self.assertEqual(captured["data"]["record_rejections"], {
            "total": 1,
            "reasons": {"invalid_prompt_tokens_non_integral": 1},
        })

    def test_prometheus_exposes_total_and_reason_without_identifiers(self):
        with tempfile.TemporaryDirectory() as metrics_dir, \
                tempfile.TemporaryDirectory() as ambient_dir:
            meter = TokenMeter(Path(metrics_dir))
            with self.assertRaises(ValueError):
                meter.record("metrics-entity-should-not-appear",
                             "metrics-model-should-not-appear", 1.5, 0)
            with self.assertRaises(TypeError):
                meter.record("metrics-entity-should-not-appear",
                             "metrics-model-should-not-appear", True, 0)

            env = {"AIOS_STATE_DIR": ambient_dir,
                   "AICTL_STATE_DIR": ambient_dir}
            with patch.dict(os.environ, env):
                from aictl.core.state import StateStore
                from aictl.metrics.prometheus import generate_metrics_text
                text = generate_metrics_text(StateStore(Path(metrics_dir)))

        self.assertIn("aios_metering_record_rejections_total 2", text)
        self.assertIn(
            'aios_metering_record_rejections_by_reason_total'
            '{reason="invalid_prompt_tokens_non_integral"} 1', text)
        self.assertIn(
            'aios_metering_record_rejections_by_reason_total'
            '{reason="invalid_prompt_tokens_type"} 1', text)
        self.assertIn("# TYPE aios_metering_record_rejections_total counter", text)
        self.assertEqual(
            text.count("# TYPE aios_metering_record_rejections_by_reason_total counter"),
            1)
        self.assertNotIn("metrics-entity-should-not-appear", text)
        self.assertNotIn("metrics-model-should-not-appear", text)


class TestLegacyQuarantinePrometheusVisibility(unittest.TestCase):
    """The legacy-reconstruction counterpart of the rejection aggregate:
    prometheus carries how many entities sit on an incomplete rebuilt
    minute window and how many log events quarantine charged against
    those windows — counts only, never entity identifiers."""

    def test_prometheus_exposes_legacy_quarantine_gauges(self):
        import time
        with tempfile.TemporaryDirectory() as metrics_dir, \
                tempfile.TemporaryDirectory() as ambient_dir:
            state_dir = Path(metrics_dir)
            entity = "legacy-entity-should-not-appear"
            now = time.time()
            (state_dir / "metering.json").write_text(json.dumps({
                entity: {
                    "entity_id": entity,
                    "entity_type": "apikey",
                    "quota_tokens_per_minute": 100,
                    "last_request_at": now - 30,
                }
            }))
            events = [
                {"timestamp": now - 30, "entity_id": entity,
                 "model": "m", "prompt_tokens": 40, "completion_tokens": 10},
                {"timestamp": now - 25, "entity_id": entity,
                 "model": "m", "prompt_tokens": 10.9, "completion_tokens": 0},
                {"timestamp": now - 20, "entity_id": entity,
                 "model": "m", "prompt_tokens": "5000",
                 "completion_tokens": 0},
            ]
            (state_dir / "metering_log.jsonl").write_text(
                "".join(json.dumps(e) + "\n" for e in events))

            env = {"AIOS_STATE_DIR": ambient_dir,
                   "AICTL_STATE_DIR": ambient_dir}
            with patch.dict(os.environ, env):
                from aictl.core.state import StateStore
                from aictl.metrics.prometheus import generate_metrics_text
                text = generate_metrics_text(StateStore(state_dir))

        self.assertIn("aios_metering_legacy_minute_windows_incomplete 1", text)
        self.assertIn("aios_metering_legacy_minute_quarantined_events 2", text)
        self.assertIn(
            "# TYPE aios_metering_legacy_minute_windows_incomplete gauge", text)
        self.assertIn(
            "# TYPE aios_metering_legacy_minute_quarantined_events gauge", text)
        self.assertNotIn(entity, text)

    def test_prometheus_exposes_quarantine_reasons_by_label(self):
        import time
        with tempfile.TemporaryDirectory() as metrics_dir, \
                tempfile.TemporaryDirectory() as ambient_dir:
            state_dir = Path(metrics_dir)
            entity = "legacy-entity-should-not-appear"
            now = time.time()
            (state_dir / "metering.json").write_text(json.dumps({
                entity: {
                    "entity_id": entity,
                    "entity_type": "apikey",
                    "quota_tokens_per_minute": 100,
                    "last_request_at": now - 30,
                }
            }))
            events = [
                {"timestamp": now - 30, "entity_id": entity,
                 "model": "m", "prompt_tokens": 40, "completion_tokens": 10},
                {"timestamp": now - 25, "entity_id": entity,
                 "model": "m", "prompt_tokens": 10.9, "completion_tokens": 0},
                {"timestamp": "not-a-timestamp-xyz", "entity_id": entity,
                 "model": "m", "prompt_tokens": 10, "completion_tokens": 0},
            ]
            (state_dir / "metering_log.jsonl").write_text(
                "".join(json.dumps(e) + "\n" for e in events))

            env = {"AIOS_STATE_DIR": ambient_dir,
                   "AICTL_STATE_DIR": ambient_dir}
            with patch.dict(os.environ, env):
                from aictl.core.state import StateStore
                from aictl.metrics.prometheus import generate_metrics_text
                text = generate_metrics_text(StateStore(state_dir))

        by_reason = "aios_metering_legacy_minute_quarantined_events_by_reason"
        self.assertIn(f"# TYPE {by_reason} gauge", text)
        self.assertIn(f'{by_reason}{{reason="invalid_token_count"}} 1', text)
        self.assertIn(f'{by_reason}{{reason="invalid_timestamp"}} 1', text)
        # Labels come only from the closed reason set: no event value
        # (the raw timestamp string) and no entity identifier leaks.
        self.assertNotIn(entity, text)
        self.assertNotIn("not-a-timestamp-xyz", text)


if __name__ == "__main__":
    unittest.main()
