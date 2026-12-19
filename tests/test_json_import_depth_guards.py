"""Regression tests: deeply nested user JSON must be rejected with a reason.

The guided-decoding paths already own this boundary. These are the adjacent
import/input paths: Python's json parser raises RecursionError before any
schema/shape validation can run, so catching only JSONDecodeError turns a
small malformed input file into an uncaught traceback.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.support import IsolatedStateTestCase


_DEEP_JSON = "[" * 10_000 + "0" + "]" * 10_000


def _capture(func, args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = func(args)
    return code, out.getvalue()


class TestDeepJsonImportGuards(IsolatedStateTestCase):
    def _deep_file(self) -> Path:
        path = self.state_dir / "deep.json"
        path.write_text(_DEEP_JSON)
        return path

    def test_config_import_rejects_deep_json_with_reason(self):
        from aictl.cmd.config import run_import

        path = self._deep_file()
        code, output = _capture(run_import, argparse.Namespace(
            state_dir=str(self.state_dir), file=str(path), json=False))
        self.assertEqual(code, 1)
        self.assertIn("too deeply nested", output)
        self.assertFalse((self.state_dir / "config.json").exists())

    def test_context_import_rejects_deep_json_with_reason(self):
        from aictl.cmd.context import run_import

        path = self._deep_file()
        code, output = _capture(run_import, argparse.Namespace(
            state_dir=str(self.state_dir), file=str(path), json=False))
        self.assertEqual(code, 1)
        self.assertIn("too deeply nested", output)

    def test_bundle_import_rejects_deep_json_with_reason(self):
        from aictl.cmd.import_cmd import run

        path = self._deep_file()
        code, output = _capture(run, argparse.Namespace(
            state_dir=str(self.state_dir), file=str(path), dry_run=True,
            skip_models=False, skip_stacks=False, json=False))
        self.assertEqual(code, 1)
        self.assertIn("too deeply nested", output)

    def test_eval_suite_loader_rejects_deep_json_with_reason(self):
        from aictl.cmd.eval import _load_suite_file

        data, error = _load_suite_file(self._deep_file())
        self.assertIsNone(data)
        self.assertIn("too deeply nested", error)

    def test_positive_controls_still_pass(self):
        from aictl.cmd.config import run_import as import_config
        from aictl.cmd.context import run_import as import_context
        from aictl.cmd.import_cmd import run as import_bundle
        from aictl.cmd.eval import _load_suite_file

        config_file = self.state_dir / "config-import.json"
        config_file.write_text(json.dumps({"daemon": {"port": 8080}}))
        code, _ = _capture(import_config, argparse.Namespace(
            state_dir=str(self.state_dir), file=str(config_file), json=False))
        self.assertEqual(code, 0)

        context_file = self.state_dir / "context-import.json"
        context_file.write_text(json.dumps({
            "snapshot_id": "snap-positive", "engine": "ollama", "model": "m",
        }))
        code, _ = _capture(import_context, argparse.Namespace(
            state_dir=str(self.state_dir), file=str(context_file), json=False))
        self.assertEqual(code, 0)

        bundle_file = self.state_dir / "bundle.json"
        bundle_file.write_text(json.dumps({"export_version": "1", "stacks": [], "models": []}))
        code, _ = _capture(import_bundle, argparse.Namespace(
            state_dir=str(self.state_dir), file=str(bundle_file), dry_run=True,
            skip_models=False, skip_stacks=False, json=False))
        self.assertEqual(code, 0)

        suite_file = self.state_dir / "suite.json"
        suite_file.write_text(json.dumps({"cases": []}))
        data, error = _load_suite_file(suite_file)
        self.assertEqual(error, "")
        self.assertEqual(data, {"cases": []})


if __name__ == "__main__":
    unittest.main()
