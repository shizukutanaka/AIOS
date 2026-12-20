"""Regression tests for malformed persisted JSON records (sweep wave 254)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from aictl.core.audit import AuditLog
from aictl.core.logging import StructuredLogger


class TestAuditMalformedRows(unittest.TestCase):
    def _write_rows(self, root: Path, rows: list[object]) -> Path:
        path = root / "audit" / "audit-2026-01-01.jsonl"
        path.parent.mkdir(exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return path

    def test_non_object_rows_are_skipped_not_turned_into_ghost_entries(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            valid = {"timestamp": 1767225600.0, "event": "valid", "resource": "r",
                     "actor": "a", "action": "x", "outcome": "success",
                     "details": {}, "node_id": "n"}
            self._write_rows(root, [[], 42, None, "x", valid])
            entries = AuditLog(root).read(n=10)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].event, "valid")

    def test_wrong_field_types_are_skipped_under_filters(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rows = [
                {"timestamp": "not-a-number", "event": "valid"},
                {"timestamp": 10**1000, "event": "valid"},
                {"timestamp": 0, "event": "valid"},
                {"event": "valid"},
                {"timestamp": 1767225600.0},
                {"timestamp": 1767225600.0, "event": "valid", "details": []},
                {"timestamp": 1767225600.0, "event": "valid", "outcome": 42},
                {"timestamp": 1767225600.0, "event": "valid", "resource": "r",
                 "actor": "a", "action": "x", "outcome": "success",
                 "details": {}, "node_id": "n"},
            ]
            self._write_rows(root, rows)
            entries = AuditLog(root).read(n=10, event_filter="valid")
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].outcome, "success")


class TestStructuredLogMalformedRows(unittest.TestCase):
    def test_malformed_rows_are_skipped_and_valid_rows_survive(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "aictl-2026-01-01.jsonl"
            rows = [
                [],
                42,
                {},
                {"msg": "ghost"},
                {"ts": "2026-01-01T00:00:00+00:00", "level": [], "msg": "bad"},
                {"ts": "2026-01-01T00:00:00+00:00", "level": "INFO", "msg": "bad",
                 "correlation_id": 42},
                {"ts": "2026-01-01T00:00:00+00:00", "level": "INFO",
                 "logger": "x", "msg": "good", "extra": {"nested": []}},
            ]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            logger = StructuredLogger("test", log_dir=root)
            entries = logger.read_logs(level="INFO")
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["msg"], "good")


class TestGenAISpanMalformedRows(unittest.TestCase):
    def test_malformed_persisted_spans_do_not_corrupt_or_crash_summaries(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spans = [
                {"ttft_ms": 100.0, "output_tokens": 10, "start_time_ns": 1, "end_time_ns": 100000001},
                {"ttft_ms": "NaN", "output_tokens": 10, "start_time_ns": 1, "end_time_ns": 2},
                {"ttft_ms": 100.0, "output_tokens": True, "start_time_ns": 1, "end_time_ns": 2},
                {"ttft_ms": 100.0, "output_tokens": 10, "start_time_ns": 10**1000, "end_time_ns": 10**1000 + 1},
                {"ttft_ms": 200.0, "output_tokens": 20, "start_time_ns": 1, "end_time_ns": 200000001},
            ]
            (root / "genai_spans.jsonl").write_text(
                "".join(json.dumps(row) + "\n" for row in spans))
            from aictl.metrics.slo import SLOTarget, goodput_from_spans
            result = goodput_from_spans(
                str(root / "genai_spans.jsonl"), SLOTarget(ttft_p95_ms=500, itl_p95_ms=100))
            self.assertEqual(result.total_requests, 2)


class TestHookSubscriptionMalformedRows(unittest.TestCase):
    def test_invalid_persisted_subscription_cannot_reenable_or_execute(self):
        from aictl.core.hook_dispatch import dispatch, load_subscriptions

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "hook.sh"
            marker = root / "fired"
            script.write_text(f"#!/bin/sh\ntouch {marker}\n")
            script.chmod(0o755)
            rows = [
                {"event_type": "x", "kind": "script", "target": str(script), "enabled": "false"},
                {"event_type": "x", "kind": "script", "target": str(script)},
                {"event_type": "x", "kind": "script", "target": "relative-script", "enabled": True},
                {"event_type": "x", "kind": "webhook", "target": "file:///tmp/x", "enabled": True},
                {"event_type": "x", "kind": "script", "target": str(script), "enabled": False},
                {"event_type": "x", "kind": "script", "target": str(script), "enabled": True},
            ]
            (root / "hooks_subscriptions.json").write_text(json.dumps({"subscriptions": rows}))
            loaded = load_subscriptions(root)
            self.assertEqual(len(loaded), 2)
            self.assertEqual([s.enabled for s in loaded], [False, True])
            results = dispatch("x", state_dir=root)
            self.assertEqual(len(results), 1)
            self.assertTrue(marker.exists())


class TestTrustBaselineMalformedRows(unittest.TestCase):
    def test_malformed_baseline_record_fails_closed_instead_of_crashing(self):
        from aictl.trust.baseline import BaselineStore

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = root / "state"
            state.mkdir()
            model = root / "model.gguf"
            model.write_bytes(b"weights")
            store = BaselineStore(state)
            store.record(model)
            data = json.loads((state / "trust_baseline.json").read_text())
            data[str(model)] = "corrupt-scalar"
            (state / "trust_baseline.json").write_text(json.dumps(data))

            results = store.check(model)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["status"], "changed")
            all_results = store.check_all()
            self.assertEqual([r["status"] for r in all_results], ["changed"])


class TestPerfMalformedRows(unittest.TestCase):
    def test_wrong_field_types_do_not_kill_performance_summary(self):
        import aictl.core.perf as perf

        valid = {"timestamp": 1.0, "command": "ok", "duration_ms": 5.0,
                 "exit_code": 0, "rss_mb_peak": 10.0, "error_type": ""}
        rows = [
            dict(valid, command=[]),
            dict(valid, duration_ms="bad"),
            dict(valid, exit_code="0"),
            dict(valid, rss_mb_peak=float("nan")),
            valid,
        ]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "perf.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            original = perf._perf_path
            perf._perf_path = lambda: path
            try:
                records = perf.read_recent(limit=10)
                self.assertEqual(len(records), 1)
                summary = perf.summary()
                self.assertEqual(summary["ok"]["count"], 1)
            finally:
                perf._perf_path = original


class TestRouteKnnCacheMalformedRows(unittest.TestCase):
    def test_malformed_cache_bank_is_rebuilt_not_reused(self):
        from unittest.mock import patch
        from aictl.cmd import route
        from aictl.core import rag

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            malformed = {
                "bank_hash": route._knn_examples_hash(),
                "semantic": True,
                "built_at": 1.0,
                "bank": [{"tier": "simple", "prompt": "x", "vector": "not-a-vector"}],
            }
            (root / "route_knn_cache.json").write_text(json.dumps(malformed))
            route._reset_knn_cache_for_testing()
            def embed(texts):
                return [[0.25] * (rag.FALLBACK_DIM + 1) for _ in texts]

            with patch.object(route, "resolve_state_dir", return_value=root), \
                 patch.object(rag, "embed_text", side_effect=embed):
                try:
                    bank, semantic = route._get_knn_bank()
                finally:
                    route._reset_knn_cache_for_testing()
            self.assertTrue(semantic)
            self.assertTrue(bank)
            self.assertTrue(all(isinstance(row.get("vector"), list) for row in bank))


class TestImportBundleTypedFields(unittest.TestCase):
    def test_string_signed_value_cannot_become_a_signature_attestation(self):
        import argparse
        import contextlib
        import io
        from aictl.cmd import import_cmd
        from aictl.core.state import StateStore

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bundle = root / "bundle.json"
            bundle.write_text(json.dumps({
                "export_version": "1",
                "stacks": [],
                "models": [{"id": "m1", "name": "m1", "digest": "sha256:x",
                            "format": "gguf", "signed": "false"}],
            }))
            state = root / "state"
            args = argparse.Namespace(file=str(bundle), json=True, dry_run=False,
                                      skip_models=False, skip_stacks=False,
                                      state_dir=str(state))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = import_cmd.run(args)
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["models_imported"], 0)
            self.assertTrue(any("signed" in warning for warning in payload["warnings"]))
            self.assertEqual(StateStore(state).list_models(), [])

    def test_wrongly_typed_stack_is_not_reported_imported_then_dropped(self):
        import argparse
        import contextlib
        import io
        from aictl.cmd import import_cmd
        from aictl.core.state import StateStore

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bundle = root / "bundle.json"
            bundle.write_text(json.dumps({
                "export_version": "1",
                "stacks": [{"name": "s1", "file": "f.yaml", "applied_at": "not-a-time"}],
                "models": [],
            }))
            state = root / "state"
            args = argparse.Namespace(file=str(bundle), json=True, dry_run=False,
                                      skip_models=False, skip_stacks=False,
                                      state_dir=str(state))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = import_cmd.run(args)
            self.assertEqual(code, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["stacks_imported"], 0)
            self.assertTrue(any("applied_at" in warning for warning in payload["warnings"]))
            self.assertEqual(StateStore(state).load_stacks(), [])


class TestModelRegistryMalformedRows(unittest.TestCase):
    def test_malformed_sqlite_row_cannot_attest_false_signedness_or_crash_reads(self):
        from aictl.core.state import StateStore

        with tempfile.TemporaryDirectory() as td:
            store = StateStore(td)
            store.register_model("good", "good-model", "sha256:good", signed=True)
            db = store._db()
            try:
                db.execute(
                    "INSERT INTO models VALUES (?,?,?,?,?,?,?,?,?)",
                    ("bad", "bad-model", "sha256:bad", "large", "gguf",
                     "false", "bad-signer", "yesterday", "available"),
                )
                db.execute(
                    "INSERT INTO models VALUES (?,?,?,?,?,?,?,?,?)",
                    ("nullbad", "null-model", "sha256:null", None, None,
                     None, None, None, None),
                )
                db.commit()
            finally:
                db.close()

            rows = store.list_models()
            self.assertEqual([row["name"] for row in rows], ["good-model"])
            self.assertNotIn("bad-model", {str(row.get("name")) for row in rows})


class TestNonFinitePersistedOperationalValues(unittest.TestCase):
    def test_stack_applied_at_outside_float_time_domain_is_dropped(self):
        from aictl.core.state import StateStore

        rows = [
            {"name": "good", "file": "f.yaml", "applied_at": 1.0, "services": []},
            {"name": "nan", "file": "f.yaml", "applied_at": float("nan"), "services": []},
            {"name": "huge", "file": "f.yaml", "applied_at": 10**1000, "services": []},
        ]
        with tempfile.TemporaryDirectory() as td:
            Path(td, "stacks.json").write_text(json.dumps(rows))
            self.assertEqual([s.name for s in StateStore(td).load_stacks()], ["good"])

    def test_api_key_out_of_domain_timestamp_cannot_crash_or_survive_as_valid(self):
        from aictl.core.apikeys import KeyManager

        with tempfile.TemporaryDirectory() as td:
            mgr = KeyManager(td)
            _, generated = mgr.generate_key("good")
            path = Path(td, "api_keys.json")
            data = json.loads(path.read_text())
            data["bad"] = {
                "key_id": "bad", "key_hash": "h", "name": "bad",
                "created_at": 10**1000, "expires_at": 0, "active": True,
                "rate_limit_rpm": 1, "rate_limit_tpm": 1,
                "total_requests": 0, "total_tokens": 0,
            }
            path.write_text(json.dumps(data))
            self.assertEqual([row["key_id"] for row in mgr.list_keys()], [generated.key_id])

    def test_tenant_and_batch_nonfinite_times_normalize_to_unknown(self):
        from aictl.core.tenant import load_registry
        from aictl.cmd.batch import _load as load_batch

        with tempfile.TemporaryDirectory() as td:
            registry = Path(td, "tenants.json")
            registry.write_text(json.dumps({"t": {
                "id": "t", "name": "tenant", "tenant_class": "standard",
                "created_at": 10**1000, "api_key_ids": [],
            }}))
            self.assertEqual(load_registry(registry)["t"]["created_at"], 0)

            Path(td, "batch.json").write_text(json.dumps({"jobs": {"j": {
                "task": "embed", "schedule": "* * * * *", "input": "",
                "model": "auto", "last_run": float("nan"),
                "last_status": "ok", "runs": 1,
            }}}))
            last_run = load_batch(td)["jobs"]["j"]["last_run"]
            self.assertIsNone(last_run)

    def test_nan_warmup_interval_does_not_busy_fire_every_scheduler_tick(self):
        import time
        from aictl.core.scheduler import run_due_warmup

        with tempfile.TemporaryDirectory() as td:
            Path(td, "warmup_schedule.json").write_text(json.dumps({
                "next_run": 0, "interval_secs": float("nan"), "top": 1,
            }))
            now = time.time()
            first = run_due_warmup(td, now=now)
            second = run_due_warmup(td, now=now)
            self.assertIsNotNone(first)
            self.assertIsNone(second)

    def test_nonfinite_context_index_values_do_not_make_snapshots_immortal(self):
        import time
        from aictl.runtime.continuity import ContextContinuityEngine

        rows = [
            {"snapshot_id": "good", "engine": "vllm", "model": "m",
             "created_at": time.time(), "size_bytes": 1, "num_entries": 1,
             "ttl_seconds": 3600, "metadata": {}, "status": "saved"},
        ]
        for field in ("created_at", "size_bytes", "num_entries", "ttl_seconds"):
            bad = dict(rows[0])
            bad["snapshot_id"] = f"bad-{field}"
            bad[field] = float("nan")
            rows.append(bad)
        negative_ttl = dict(rows[0])
        negative_ttl["snapshot_id"] = "negative-ttl"
        negative_ttl["ttl_seconds"] = -1
        rows.append(negative_ttl)

        with tempfile.TemporaryDirectory() as td:
            engine = ContextContinuityEngine(Path(td))
            engine._index_path.write_text(json.dumps(rows))
            self.assertEqual([snap.snapshot_id for snap in engine._load_index()], ["good"])


    def test_snapshot_created_at_outside_float_time_domain_is_invalid(self):
        from aictl.core.snapshots import SnapshotManager, validate_snapshot_data
        from aictl.core.state import StateStore

        payload = {"snapshot_id": "bad-time", "created_at": 10**1000,
                   "version": "1", "stacks": [], "models": []}
        self.assertTrue(any("created_at" in p for p in validate_snapshot_data(payload)))
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(td)
            manager = SnapshotManager(store)
            manager.snap_dir.mkdir(parents=True, exist_ok=True)
            (manager.snap_dir / "bad-time.json").write_text(json.dumps(payload))
            rows = manager.list_snapshots()
            self.assertEqual(rows[0]["created_at"], 0)

    def test_nonfinite_cluster_peer_times_do_not_make_peer_unexpirable(self):
        from aictl.core.state import StateStore
        from aictl.runtime.nodes import NodeManager

        valid = {"node_id": "good", "hostname": "h", "address": "127.0.0.1",
                 "port": 7700, "paired_at": 1.0, "last_seen": 1.0,
                 "role": "peer", "status": "active"}
        rows = [valid]
        for field in ("paired_at", "last_seen", "port"):
            bad = dict(valid)
            bad["node_id"] = f"bad-{field}"
            bad[field] = float("nan")
            rows.append(bad)
        huge = dict(valid)
        huge["node_id"] = "bad-huge"
        huge["last_seen"] = 10**1000
        rows.append(huge)
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(td)
            (Path(td) / "cluster.json").write_text(json.dumps({
                "mode": "cluster", "leader_id": "", "join_token": "", "peers": rows,
            }))
            peers = NodeManager(store).load_cluster().peers
            self.assertEqual([peer.node_id for peer in peers], ["good"])


if __name__ == "__main__":
    unittest.main()
