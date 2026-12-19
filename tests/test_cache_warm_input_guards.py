"""Regression tests for malformed cache-warm JSONL input rows."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _run(path: Path, state_dir: Path) -> tuple[int, str]:
    from aictl.cmd.cache_cmd import run_warm
    out = io.StringIO()
    args = argparse.Namespace(file=str(path), dry_run=True, json=False,
                              state_dir=str(state_dir))
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = run_warm(args)
    return code, out.getvalue()


class TestCacheWarmInputGuards(unittest.TestCase):
    def test_deep_json_row_is_reported_as_a_row_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "input.jsonl"
            path.write_text("[" * 10_000 + "0" + "]" * 10_000 + "\n")
            code, output = _run(path, root)
            self.assertEqual(code, 1)
            self.assertIn("line 1", output)
            self.assertIn("too deeply nested", output)

    def test_scalar_row_is_reported_as_a_row_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "input.jsonl"
            path.write_text("42\n")
            code, output = _run(path, root)
            self.assertEqual(code, 1)
            self.assertIn("line 1", output)
            self.assertIn("object", output)

    def test_wrong_typed_required_fields_are_row_errors(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "input.jsonl"
            path.write_text(json.dumps({
                "prompt": 42, "response": "world", "model": "m",
            }) + "\n")
            code, output = _run(path, root)
            self.assertEqual(code, 1)
            self.assertIn("line 1", output)
            self.assertIn("string", output)

    def test_numeric_token_string_is_not_silently_coerced(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "input.jsonl"
            path.write_text(json.dumps({
                "prompt": "hello", "response": "world", "model": "m",
                "tokens": "12",
            }) + "\n")
            code, output = _run(path, root)
            self.assertEqual(code, 1)
            self.assertIn("line 1", output)
            self.assertIn("tokens", output)

    def test_valid_row_still_passes_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "input.jsonl"
            path.write_text(json.dumps({
                "prompt": "hello", "response": "world", "model": "m",
            }) + "\n")
            code, output = _run(path, root)
            self.assertEqual(code, 0)
            self.assertIn("1 valid entries", output)


if __name__ == "__main__":
    unittest.main()
