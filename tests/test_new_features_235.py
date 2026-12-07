"""Pass 235: trust baseline root type guard.

A trust_baseline.json whose root is a list, scalar, or null is valid JSON but
not the object shape BaselineStore persists. Before this guard the four readers
of the same `_load()` entry point diverged: list_all returned the foreign value
(or a falsey empty list), check/check_all raised AttributeError, record raised
TypeError, and doctor --deep inherited the crash. A malformed root now degrades
to the same empty baseline shape as unreadable or unparsable JSON, consistently
across record/check/list/check_all and the doctor remediation surface.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path


def _model_dir() -> Path:
    path = Path(tempfile.mkdtemp())
    (path / "model.gguf").write_bytes(b"weights")
    return path


def _store_with_root(payload):
    from aictl.trust.baseline import BaselineStore

    state = Path(tempfile.mkdtemp())
    (state / "trust_baseline.json").write_text(json.dumps(payload))
    return BaselineStore(state), state


class TestMalformedRootDegradesToEmpty(unittest.TestCase):
    def test_list_root_list_all_is_empty_object(self):
        store, _ = _store_with_root([{"digest": "foreign"}])
        self.assertEqual(store.list_all(), {})

    def test_scalar_root_list_all_is_empty_object(self):
        store, _ = _store_with_root("foreign")
        self.assertEqual(store.list_all(), {})

    def test_null_root_list_all_is_empty_object(self):
        store, _ = _store_with_root(None)
        self.assertEqual(store.list_all(), {})

    def test_list_root_check_all_is_empty(self):
        store, _ = _store_with_root([{"digest": "foreign"}])
        self.assertEqual(store.check_all(), [])

    def test_scalar_root_check_all_is_empty(self):
        store, _ = _store_with_root("foreign")
        self.assertEqual(store.check_all(), [])

    def test_null_root_check_all_is_empty(self):
        store, _ = _store_with_root(None)
        self.assertEqual(store.check_all(), [])

    def test_list_root_target_check_reports_new_not_crash(self):
        store, _ = _store_with_root([{"digest": "foreign"}])
        results = store.check(_model_dir())
        self.assertEqual([r["status"] for r in results], ["new"])

    def test_scalar_root_target_check_reports_new_not_crash(self):
        store, _ = _store_with_root("foreign")
        results = store.check(_model_dir())
        self.assertEqual([r["status"] for r in results], ["new"])

    def test_null_root_target_check_reports_new_not_crash(self):
        store, _ = _store_with_root(None)
        results = store.check(_model_dir())
        self.assertEqual([r["status"] for r in results], ["new"])

    def test_list_root_record_rewrites_object_store(self):
        store, state = _store_with_root([{"digest": "foreign"}])
        recorded = store.record(_model_dir())
        self.assertEqual(len(recorded), 1)
        self.assertIsInstance(json.loads((state / "trust_baseline.json").read_text()), dict)
        self.assertEqual(len(store.list_all()), 1)

    def test_scalar_root_record_rewrites_object_store(self):
        store, state = _store_with_root("foreign")
        recorded = store.record(_model_dir())
        self.assertEqual(len(recorded), 1)
        self.assertIsInstance(json.loads((state / "trust_baseline.json").read_text()), dict)
        self.assertEqual(len(store.list_all()), 1)

    def test_null_root_record_rewrites_object_store(self):
        store, state = _store_with_root(None)
        recorded = store.record(_model_dir())
        self.assertEqual(len(recorded), 1)
        self.assertIsInstance(json.loads((state / "trust_baseline.json").read_text()), dict)
        self.assertEqual(len(store.list_all()), 1)

    def test_valid_object_root_is_preserved(self):
        key = "/tmp/model.gguf"
        entry = {"digest": "sha256:x", "size": 1, "recorded_at": 1.0, "source": "test"}
        store, _ = _store_with_root({key: entry})
        self.assertEqual(store.list_all(), {key: entry})


class TestMalformedRootCommandSurfaces(unittest.TestCase):
    def _run_trust(self, func, state: Path, **kwargs):
        namespace = argparse.Namespace(state_dir=str(state), **kwargs)
        out, errbuf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errbuf):
            code = func(namespace)
        return code, out.getvalue(), errbuf.getvalue()

    def test_scalar_root_list_json_returns_empty_object(self):
        from aictl.cmd.trust import run_list

        store, state = _store_with_root("foreign")
        self.assertEqual(store.list_all(), {})
        code, out, err = self._run_trust(run_list, state, json=True)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"baselines": {}, "count": 0})
        self.assertNotIn("Unexpected error", err)

    def test_list_root_check_all_reports_no_baselines_not_crash(self):
        from aictl.cmd.trust import run_check

        _, state = _store_with_root([{"digest": "foreign"}])
        code, out, err = self._run_trust(run_check, state, path="", json=False)
        self.assertEqual(code, 1)
        self.assertIn("No baselines recorded", err)
        self.assertNotIn("Unexpected error", err)
        self.assertNotIn("AttributeError", err)

    def test_null_root_doctor_remediations_do_not_crash(self):
        from aictl.cmd.doctor import _trust_baseline_remediations
        from aictl.core.state import StateStore

        _, state = _store_with_root(None)
        self.assertEqual(_trust_baseline_remediations(StateStore(state)), [])

    def test_malformed_root_doctor_deep_json_survives(self):
        from aictl.cmd import doctor

        _, state = _store_with_root([{"digest": "foreign"}])
        args = argparse.Namespace(state_dir=str(state), deep=True, fix=False, json=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = doctor.run(args)
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["trust_baseline"], {"status": "ok", "results": []})


if __name__ == "__main__":
    unittest.main()
