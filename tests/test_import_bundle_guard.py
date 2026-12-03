"""Regression tests: `aictl import` shape guards for malformed bundles.

A bundle whose root is not a JSON object (null / array / string / number)
previously crashed with AttributeError on `bundle.get(...)`. Sections
(`stacks` / `models`) that are not lists were iterated as strings — importing
one bogus entry per character — or crashed. Non-dict elements crashed the
`.get(...)` lookups inside the exception handler itself, producing secondary
exceptions.

Guards: non-dict root is a clean error (return 1, success False); non-list
sections and non-dict elements are skipped with warnings while the rest of
the bundle imports normally.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path


def _write_bundle(payload):
    d = Path(tempfile.mkdtemp())
    f = d / "bundle.json"
    f.write_text(json.dumps(payload))
    return f, Path(tempfile.mkdtemp())


def _import_json(bundle_path, state_dir):
    from aictl.cmd import import_cmd
    args = argparse.Namespace(file=str(bundle_path), json=True, dry_run=True,
                              skip_models=False, skip_stacks=False,
                              state_dir=str(state_dir))
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        code = import_cmd.run(args)
    return code, json.loads(out_buf.getvalue())


def _bundle(**overrides):
    base = {"export_version": "1", "stacks": [], "models": []}
    base.update(overrides)
    return base


class TestNonDictRoot(unittest.TestCase):
    def _check(self, payload):
        f, sd = _write_bundle(payload)
        code, out = _import_json(f, sd)
        self.assertEqual(code, 1)
        self.assertFalse(out["success"])
        self.assertIn("root must be a JSON object", out["error"])

    def test_null_root(self):
        self._check(None)

    def test_array_root(self):
        self._check([{"stacks": []}])

    def test_string_root(self):
        self._check("not a bundle")

    def test_number_root(self):
        self._check(42)


class TestMalformedSections(unittest.TestCase):
    def test_stacks_string_skipped_with_warning(self):
        f, sd = _write_bundle(_bundle(stacks="mystack", models=[{"id": "m1", "name": "m1"}]))
        code, out = _import_json(f, sd)
        self.assertEqual(code, 0)
        self.assertTrue(out["success"])
        self.assertEqual(out["stacks_imported"], 0)
        self.assertEqual(out["models_imported"], 1)
        self.assertTrue(any("stacks" in w and "not a list" in w for w in out["warnings"]))

    def test_stacks_null_skipped_with_warning(self):
        f, sd = _write_bundle(_bundle(stacks=None, models=[{"id": "m1", "name": "m1"}]))
        code, out = _import_json(f, sd)
        self.assertEqual(code, 0)
        self.assertEqual(out["stacks_imported"], 0)
        self.assertEqual(out["models_imported"], 1)
        self.assertTrue(any("stacks" in w and "not a list" in w for w in out["warnings"]))

    def test_models_string_not_iterated_charwise(self):
        f, sd = _write_bundle(_bundle(models="abcdef"))
        code, out = _import_json(f, sd)
        self.assertEqual(code, 0)
        self.assertEqual(out["models_imported"], 0)
        self.assertTrue(any("models" in w and "not a list" in w for w in out["warnings"]))


class TestMalformedElements(unittest.TestCase):
    def test_stacks_numeric_element_skipped(self):
        f, sd = _write_bundle(_bundle(
            stacks=[42, {"name": "ok", "file": "f.yaml", "applied_at": 0.0,
                         "status": "running"}],
        ))
        code, out = _import_json(f, sd)
        self.assertEqual(code, 0)
        self.assertEqual(out["stacks_imported"], 1)
        self.assertTrue(any("int" in w and "stack" in w for w in out["warnings"]))

    def test_models_numeric_element_skipped_not_counted(self):
        f, sd = _write_bundle(_bundle(models=[7, {"id": "m1", "name": "m1"}]))
        code, out = _import_json(f, sd)
        self.assertEqual(code, 0)
        self.assertEqual(out["models_imported"], 1)
        self.assertTrue(any("int" in w and "model" in w for w in out["warnings"]))


class TestNormalBundleUnchanged(unittest.TestCase):
    def test_normal_bundle_imports_as_before(self):
        f, sd = _write_bundle(_bundle(
            stacks=[{"name": "s1", "file": "f.yaml", "applied_at": 0.0,
                     "status": "running"}],
            models=[{"id": "m1", "name": "m1", "digest": "sha256:x",
                     "format": "gguf", "signed": True}],
        ))
        code, out = _import_json(f, sd)
        self.assertEqual(code, 0)
        self.assertTrue(out["success"])
        self.assertEqual(out["stacks_imported"], 1)
        self.assertEqual(out["models_imported"], 1)
        self.assertEqual(out["warnings"], [])
        self.assertEqual(out["export_version"], "1")
        self.assertTrue(out["dry_run"])


if __name__ == "__main__":
    unittest.main()
