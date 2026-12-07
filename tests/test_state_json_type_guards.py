"""Regression tests for defensive root/element handling in JSON state stores."""

import argparse
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class TestNodeStateRootGuard(unittest.TestCase):
    def test_non_object_roots_degrade_to_default_node(self):
        from aictl.core.state import StateStore

        for content in ("[1, 2, 3]", "42", '"corrupt"', "null"):
            with self.subTest(content=content):
                state_dir = Path(tempfile.mkdtemp())
                store = StateStore(state_dir)
                (state_dir / "state.json").write_text(content)
                node = store.load_node()
                self.assertEqual(node.node_id, "")

    def test_valid_node_state_still_loads(self):
        from aictl.core.state import StateStore

        state_dir = Path(tempfile.mkdtemp())
        store = StateStore(state_dir)
        (state_dir / "state.json").write_text(json.dumps({"node_id": "node-1"}))
        self.assertEqual(store.load_node().node_id, "node-1")


class TestAPIKeyStoreGuards(unittest.TestCase):
    def test_non_object_root_degrades_to_empty_key_store(self):
        from aictl.core.apikeys import KeyManager

        state_dir = Path(tempfile.mkdtemp())
        (state_dir / "api_keys.json").write_text("[1, 2, 3]")
        mgr = KeyManager(state_dir)
        self.assertEqual(mgr.list_keys(), [])
        valid, reason, key = mgr.validate("aios-" + "x" * 32)
        self.assertFalse(valid)
        self.assertEqual(reason, "Key not found")
        self.assertIsNone(key)

    def test_non_dict_entries_are_skipped_without_dropping_valid_keys(self):
        from aictl.core.apikeys import KeyManager

        state_dir = Path(tempfile.mkdtemp())
        mgr = KeyManager(state_dir)
        raw, generated = mgr.generate_key("good")
        path = state_dir / "api_keys.json"
        data = json.loads(path.read_text())
        data["broken-string"] = "oops"
        data["broken-null"] = None
        path.write_text(json.dumps(data))

        self.assertEqual([k["key_id"] for k in mgr.list_keys()], [generated.key_id])
        valid, _, found = mgr.validate(raw)
        self.assertTrue(valid)
        self.assertEqual(found.key_id, generated.key_id)

    def test_incomplete_matching_entry_cannot_crash_validation(self):
        from aictl.core.apikeys import KeyManager

        state_dir = Path(tempfile.mkdtemp())
        raw = "aios-" + "x" * 32
        key_hash = hashlib.sha256(raw.encode()).hexdigest()
        (state_dir / "api_keys.json").write_text(json.dumps({
            "broken": {"key_hash": key_hash},
        }))
        valid, reason, key = KeyManager(state_dir).validate(raw)
        self.assertFalse(valid)
        self.assertEqual(reason, "Key not found")
        self.assertIsNone(key)


class TestLoRARegistryGuards(unittest.TestCase):
    def test_non_object_root_degrades_and_can_be_rewritten(self):
        from aictl.runtime.lora import BaseModel, LoRAManager

        state_dir = Path(tempfile.mkdtemp())
        (state_dir / "lora_registry.json").write_text("[1, 2, 3]")
        mgr = LoRAManager(state_dir)
        self.assertEqual(mgr.list_bases(), [])
        mgr.register_base(BaseModel("base-a"))
        self.assertEqual([b.name for b in mgr.list_bases()], ["base-a"])

    def test_wrong_sections_and_broken_elements_are_skipped(self):
        from aictl.runtime.lora import LoRAManager

        state_dir = Path(tempfile.mkdtemp())
        (state_dir / "lora_registry.json").write_text(json.dumps({
            "bases": {"broken": "oops", "good": {"name": "base-a"}},
            "adapters": {"broken": "oops", "good": {"name": "adapter-a", "base_model": "base-a"}},
        }))
        mgr = LoRAManager(state_dir)
        self.assertEqual([b.name for b in mgr.list_bases()], ["base-a"])
        self.assertEqual([a.name for a in mgr.list_adapters()], ["adapter-a"])

    def test_wrong_section_types_normalize_to_empty_sections(self):
        from aictl.runtime.lora import BaseModel, LoRAManager

        state_dir = Path(tempfile.mkdtemp())
        (state_dir / "lora_registry.json").write_text(json.dumps({
            "bases": [], "adapters": "oops",
        }))
        mgr = LoRAManager(state_dir)
        self.assertEqual(mgr.list_bases(), [])
        mgr.register_base(BaseModel("base-a"))
        self.assertEqual([b.name for b in mgr.list_bases()], ["base-a"])


class TestWarmupUsageGuards(unittest.TestCase):
    def test_non_object_root_degrades_and_can_be_rewritten(self):
        from aictl.core.state import StateStore
        from aictl.runtime.warmup import WarmupManager

        state_dir = Path(tempfile.mkdtemp())
        (state_dir / "model_usage.json").write_text("42")
        mgr = WarmupManager(StateStore(state_dir))
        self.assertEqual(mgr.get_warmup_candidates(), [])
        mgr.record_use("model-a", "ollama")
        self.assertEqual([r.model for r in mgr.get_warmup_candidates()], ["model-a"])

    def test_broken_entries_are_skipped_without_dropping_valid_entries(self):
        from aictl.core.state import StateStore
        from aictl.runtime.warmup import WarmupManager

        state_dir = Path(tempfile.mkdtemp())
        (state_dir / "model_usage.json").write_text(json.dumps({
            "ollama:good": {
                "model": "good", "engine": "ollama", "count": 5,
                "last_used": time.time(), "avg_load_time_ms": 0,
            },
            "ollama:broken": "oops",
            "ollama:wrong-count": {
                "model": "wrong", "engine": "ollama", "count": "5",
                "last_used": time.time(), "avg_load_time_ms": 0,
            },
        }))
        candidates = WarmupManager(StateStore(state_dir)).get_warmup_candidates()
        self.assertEqual([r.model for r in candidates], ["good"])


class TestClusterStateGuards(unittest.TestCase):
    def _manager(self, state_dir):
        from aictl.core.state import StateStore
        from aictl.runtime.nodes import NodeManager

        return NodeManager(StateStore(Path(state_dir)))

    def test_corrupt_or_non_object_cluster_state_degrades_to_default(self):
        for content in ("{not json", "[1, 2, 3]", "42", "null"):
            with self.subTest(content=content):
                state_dir = tempfile.mkdtemp()
                (Path(state_dir) / "cluster.json").write_text(content)
                cluster = self._manager(state_dir).load_cluster()
                self.assertEqual(cluster.mode, "local")
                self.assertEqual(cluster.peers, [])

    def test_broken_peers_are_skipped_without_dropping_valid_peers(self):
        state_dir = tempfile.mkdtemp()
        (Path(state_dir) / "cluster.json").write_text(json.dumps({
            "mode": "cluster",
            "peers": [
                {"node_id": "n1", "hostname": "host1", "address": "10.0.0.1"},
                "oops",
                {"node_id": "partial"},
            ],
        }))
        cluster = self._manager(state_dir).load_cluster()
        self.assertEqual(cluster.mode, "cluster")
        self.assertEqual([p.node_id for p in cluster.peers], ["n1"])


class TestContinuityIndexGuards(unittest.TestCase):
    def test_non_list_root_degrades_to_empty_index(self):
        from aictl.runtime.continuity import ContextContinuityEngine

        context_dir = Path(tempfile.mkdtemp())
        (context_dir / "index.json").write_text('{"not": "a list"}')
        self.assertEqual(ContextContinuityEngine(context_dir).list_snapshots(), [])

    def test_broken_items_are_skipped_without_dropping_valid_snapshots(self):
        from aictl.runtime.continuity import ContextContinuityEngine

        context_dir = Path(tempfile.mkdtemp())
        (context_dir / "index.json").write_text(json.dumps([
            {"snapshot_id": "good", "engine": "ollama", "model": "model-a"},
            "oops",
            {"snapshot_id": "partial"},
        ]))
        snapshots = ContextContinuityEngine(context_dir).list_snapshots()
        self.assertEqual([s.snapshot_id for s in snapshots], ["good"])


class TestCascadeStatsGuards(unittest.TestCase):
    def test_non_object_root_degrades_to_zero_stats(self):
        from aictl.cmd.route import _load_cascade_stats

        state_dir = tempfile.mkdtemp()
        with patch.dict(os.environ, {"AIOS_STATE_DIR": state_dir}):
            (Path(state_dir) / "cascade_stats.json").write_text("[1, 2, 3]")
            self.assertEqual(_load_cascade_stats(), {"total_runs": 0, "escalations": 0})

    def test_malformed_counter_values_degrade_individually(self):
        from aictl.cmd.route import _load_cascade_stats

        state_dir = tempfile.mkdtemp()
        with patch.dict(os.environ, {"AIOS_STATE_DIR": state_dir}):
            (Path(state_dir) / "cascade_stats.json").write_text(json.dumps({
                "total_runs": "7", "escalations": "oops",
            }))
            self.assertEqual(_load_cascade_stats(), {"total_runs": 7, "escalations": 0})

    def test_stats_command_survives_non_object_root(self):
        from aictl.cmd.route import run_stats

        state_dir = tempfile.mkdtemp()
        with patch.dict(os.environ, {"AIOS_STATE_DIR": state_dir}):
            (Path(state_dir) / "cascade_stats.json").write_text("null")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = run_stats(argparse.Namespace(json=True))
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.getvalue())["total_runs"], 0)


class TestWarmupScheduleStatusGuards(unittest.TestCase):
    def test_non_object_schedule_is_a_clean_corrupt_file_error(self):
        from aictl.cmd.warmup import run_schedule_status

        state_dir = tempfile.mkdtemp()
        (Path(state_dir) / "warmup_schedule.json").write_text("[1, 2, 3]")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_schedule_status(argparse.Namespace(state_dir=state_dir, json=True))
        self.assertEqual(code, 1)
        self.assertIn("corrupt", out.getvalue())

    def test_non_numeric_next_run_is_a_clean_corrupt_file_error(self):
        from aictl.cmd.warmup import run_schedule_status

        state_dir = tempfile.mkdtemp()
        (Path(state_dir) / "warmup_schedule.json").write_text(json.dumps({
            "next_run": "tomorrow",
        }))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_schedule_status(argparse.Namespace(state_dir=state_dir, json=True))
        self.assertEqual(code, 1)
        self.assertIn("corrupt", out.getvalue())


class TestSecurityScanStateGuards(unittest.TestCase):
    def test_non_object_state_files_do_not_turn_into_check_errors(self):
        from aictl.core.security import scan

        state_dir = Path(tempfile.mkdtemp())
        (state_dir / "api_keys.json").write_text("[1, 2, 3]")
        (state_dir / "config.json").write_text("42")
        report = scan(state_dir)
        self.assertNotIn("Security check error", [f.title for f in report.findings])

    def test_non_dict_api_key_entries_do_not_turn_into_check_errors(self):
        from aictl.core.security import scan

        state_dir = Path(tempfile.mkdtemp())
        (state_dir / "api_keys.json").write_text(json.dumps({"broken": "oops"}))
        report = scan(state_dir)
        self.assertNotIn("Security check error", [f.title for f in report.findings])


class TestTenantRegistryElementGuards(unittest.TestCase):
    def test_broken_and_partial_tenants_do_not_break_listing(self):
        from aictl.cmd.tenant import run_list
        from aictl.core.tenant import load_registry

        state_dir = tempfile.mkdtemp()
        valid = {"id": "good", "name": "Good", "tenant_class": "standard", "created_at": 1}
        (Path(state_dir) / "tenants.json").write_text(json.dumps({
            "good": valid,
            "broken": "oops",
            "partial": {"name": "partial"},
        }))
        self.assertEqual(sorted(load_registry(Path(state_dir) / "tenants.json")), ["good"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_list(argparse.Namespace(state_dir=state_dir, json=False))
        self.assertEqual(code, 0)

    def test_non_list_api_key_ids_do_not_break_reverse_lookup(self):
        from aictl.core.tenant import find_tenant_by_key_id

        state_dir = tempfile.mkdtemp()
        record = {"id": "good", "name": "Good", "api_key_ids": None}
        (Path(state_dir) / "tenants.json").write_text(json.dumps({"good": record}))
        self.assertIsNone(find_tenant_by_key_id(Path(state_dir), "kid"))


class TestBatchJobElementGuards(unittest.TestCase):
    def test_missing_or_wrong_jobs_section_degrades_to_empty_jobs(self):
        from aictl.cmd.batch import _load, run_status

        for content in ({}, {"jobs": []}):
            with self.subTest(content=content):
                state_dir = tempfile.mkdtemp()
                (Path(state_dir) / "batch.json").write_text(json.dumps(content))
                self.assertEqual(_load(state_dir)["jobs"], {})
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = run_status(argparse.Namespace(state_dir=state_dir, json=False))
                self.assertEqual(code, 0)

    def test_broken_and_partial_jobs_do_not_break_listing(self):
        from aictl.cmd.batch import _load, run_list

        state_dir = tempfile.mkdtemp()
        valid = {
            "schedule": "0 2 * * *", "input": "", "model": "m", "task": "embed",
            "last_run": None, "last_status": "pending", "runs": 0,
        }
        (Path(state_dir) / "batch.json").write_text(json.dumps({
            "jobs": {"good": valid, "broken": "oops", "partial": {"task": "embed"}},
        }))
        jobs = _load(state_dir)["jobs"]
        self.assertEqual(sorted(jobs), ["good", "partial"])
        self.assertEqual(jobs["partial"]["last_status"], "pending")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = run_list(argparse.Namespace(state_dir=state_dir, json=False))
        self.assertEqual(code, 0)


class TestQuotaElementGuards(unittest.TestCase):
    def test_missing_or_wrong_teams_section_degrades_to_empty_teams(self):
        from aictl.cmd.quota import _load, run_report

        for content in ({}, {"teams": []}):
            with self.subTest(content=content):
                state_dir = tempfile.mkdtemp()
                with patch.dict(os.environ, {"AIOS_STATE_DIR": state_dir}):
                    (Path(state_dir) / "quotas.json").write_text(json.dumps(content))
                    self.assertEqual(_load()["teams"], {})
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        code = run_report(argparse.Namespace(json=True))
                    self.assertEqual(code, 0)

    def test_broken_partial_and_wrong_numeric_teams_are_skipped(self):
        from aictl.cmd.quota import _load, run_list

        state_dir = tempfile.mkdtemp()
        valid = {"tokens_per_month": 100, "priority": "normal", "created_at": 1, "used_tokens": 5}
        with patch.dict(os.environ, {"AIOS_STATE_DIR": state_dir}):
            (Path(state_dir) / "quotas.json").write_text(json.dumps({"teams": {
                "good": valid,
                "broken": "oops",
                "partial": {"priority": "normal"},
                "wrong-numeric": {"tokens_per_month": "100", "used_tokens": "5"},
            }}))
            self.assertEqual(sorted(_load()["teams"]), ["good"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = run_list(argparse.Namespace(json=False))
            self.assertEqual(code, 0)


class TestPromptStoreElementGuards(unittest.TestCase):
    def test_broken_entries_and_versions_do_not_break_listing_or_history(self):
        from aictl.cmd.prompt import _load, run_history, run_list

        state_dir = tempfile.mkdtemp()
        valid = {
            "name": "good", "model": "m", "use_case": "u", "owner": "",
            "versions": [{"version": 1, "text": "hello", "created_at": 1, "created_at_str": "today"}],
        }
        with patch.dict(os.environ, {"AIOS_STATE_DIR": state_dir}):
            (Path(state_dir) / "prompts.json").write_text(json.dumps({
                "good": valid,
                "broken": "oops",
                "missing-versions": {"name": "bad"},
                "partial-version": {"name": "bad2", "versions": [{"version": 1}]},
            }))
            self.assertEqual(sorted(_load()), ["good", "missing-versions", "partial-version"])
            self.assertEqual(_load()["missing-versions"]["versions"], [])
            self.assertEqual(_load()["partial-version"]["versions"], [])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                list_code = run_list(argparse.Namespace(json=False))
                history_code = run_history(argparse.Namespace(name="broken", json=True))
            self.assertEqual(list_code, 0)
            self.assertEqual(history_code, 1)


class TestTypedFieldGuards(unittest.TestCase):
    def test_node_and_stack_wrong_typed_fields_are_ignored_or_skipped(self):
        from aictl.core.state import StateStore

        state_dir = Path(tempfile.mkdtemp())
        store = StateStore(state_dir)
        (state_dir / "state.json").write_text(json.dumps({
            "node_id": "node-1", "gpu_count": "1", "vram_total_mb": None,
        }))
        node = store.load_node()
        self.assertEqual(node.node_id, "node-1")
        self.assertEqual(node.gpu_count, 0)
        (state_dir / "stacks.json").write_text(json.dumps([
            {"name": "good", "file": "stack.yaml", "applied_at": 1, "services": []},
            {"name": "bad", "file": "stack.yaml", "applied_at": "now", "services": []},
        ]))
        self.assertEqual([s.name for s in store.load_stacks()], ["good"])

    def test_lora_wrong_numeric_fields_do_not_break_budget(self):
        from aictl.runtime.lora import LoRAManager

        state_dir = Path(tempfile.mkdtemp())
        (state_dir / "lora_registry.json").write_text(json.dumps({
            "bases": {
                "good": {"name": "good", "vram_mb": 100},
                "bad": {"name": "bad", "vram_mb": "100"},
            },
            "adapters": {
                "good": {"name": "good", "base_model": "good", "vram_overhead_mb": 10},
                "bad": {"name": "bad", "base_model": "good", "active": "yes"},
            },
        }))
        mgr = LoRAManager(state_dir)
        budget = mgr.vram_budget("good")
        self.assertEqual(budget["base_vram_mb"], 100)
        self.assertEqual(budget["adapter_vram_mb"], 10)
        self.assertEqual(budget["active_adapters"], 1)

    def test_scheduler_wrong_typed_schedule_values_do_not_raise(self):
        from aictl.core.scheduler import run_due_warmup

        state_dir = Path(tempfile.mkdtemp())
        for content in ({"next_run": "now"}, {"next_run": True}, {"next_run": 0, "top": "x"}):
            with self.subTest(content=content):
                (state_dir / "warmup_schedule.json").write_text(json.dumps(content))
                result = run_due_warmup(state_dir, now=time.time())
                self.assertIn(result, (None, {"top": 3, "warmed": 0, "candidates": 0}))

    def test_tco_and_route_wrong_typed_fields_fall_back_per_field(self):
        from aictl.cmd.route import _load_config as load_route_config
        from aictl.cmd.tco import _load_config as load_tco_config

        state_dir = tempfile.mkdtemp()
        with patch.dict(os.environ, {"AIOS_STATE_DIR": state_dir}):
            (Path(state_dir) / "tco.json").write_text(json.dumps({
                "gpu_watts": "450", "gpu_name": 42,
            }))
            tco = load_tco_config()
            self.assertEqual(tco["gpu_watts"], 450)
            self.assertIsInstance(tco["gpu_name"], str)

            (Path(state_dir) / "route_config.json").write_text(json.dumps({
                "simple": {"model": 42, "max_score": "30"},
            }))
            route = load_route_config()
            self.assertIsInstance(route["simple"]["model"], str)
            self.assertEqual(route["simple"]["max_score"], 30)


class TestMeteringElementGuards(unittest.TestCase):
    def test_one_broken_bucket_does_not_erase_valid_buckets(self):
        from aictl.core.metering import TokenMeter

        state_dir = Path(tempfile.mkdtemp())
        valid = {"entity_id": "good", "prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}
        (state_dir / "metering.json").write_text(json.dumps({
            "good": valid,
            "broken": {"prompt_tokens": 1},
            "wrong-numeric": {"entity_id": "bad", "prompt_tokens": "1"},
        }))
        self.assertEqual(sorted(TokenMeter(state_dir)._load_buckets()), ["good"])


class TestGuardStatsGuards(unittest.TestCase):
    def test_wrong_typed_redaction_counter_restarts_without_losing_new_scan(self):
        from aictl.core.guard import _guard_stats_path, _record_redaction_stat

        state_dir = tempfile.mkdtemp()
        with patch.dict(os.environ, {"AIOS_STATE_DIR": state_dir}):
            path = _guard_stats_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"total_redactions": "many"}))
            _record_redaction_stat(2, state_dir=Path(state_dir))
            self.assertEqual(json.loads(path.read_text())["total_redactions"], 2)


if __name__ == "__main__":
    unittest.main()
