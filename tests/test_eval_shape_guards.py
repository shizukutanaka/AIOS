"""Regression tests: malformed eval-suite elements fail locally, not the run."""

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


class TestEvalShapeGuards(unittest.TestCase):
    def setUp(self):
        from aictl.sdk import _AmbientContext
        _AmbientContext.reset_for_testing()

    def _run_suite(self, cases, use_json=True):
        from aictl.cmd.eval import run_eval
        with tempfile.TemporaryDirectory() as td:
            suite = Path(td) / "suite.json"
            suite.write_text(json.dumps({"cases": cases}))
            out = io.StringIO()
            args = argparse.Namespace(suite=str(suite), model="auto", save=None,
                                      json=use_json)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = run_eval(args)
            return code, out.getvalue()

    def test_non_list_cases_is_rejected_with_reason(self):
        code, output = self._run_suite("not-a-list")
        self.assertEqual(code, 1)
        self.assertIn("cases", output)
        self.assertIn("array", output)

    def test_falsey_non_list_cases_is_not_silently_empty(self):
        for bad in ({}, ""):
            with self.subTest(bad=bad):
                code, output = self._run_suite(bad)
                self.assertEqual(code, 1)
                self.assertIn("array", output)

    def test_scalar_case_becomes_a_failed_case_instead_of_crashing(self):
        code, output = self._run_suite([42])
        self.assertEqual(code, 1)
        payload = json.loads(output)
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["failed"], 1)
        self.assertIn("object", payload["cases"][0]["error"])

    def test_scalar_case_reason_is_visible_in_human_output(self):
        code, output = self._run_suite([42], use_json=False)
        self.assertEqual(code, 1)
        self.assertIn("malformed case", output)
        self.assertIn("object", output)

    def test_scalar_assertion_becomes_a_failed_assertion(self):
        from aictl.cmd.eval import _run_case
        result = _run_case({"id": "bad", "prompt": "hi", "assertions": [42]}, "auto")
        self.assertFalse(result["passed"])
        self.assertEqual(len(result["assertions"]), 1)
        self.assertFalse(result["assertions"][0]["passed"])
        self.assertIn("object", result["assertions"][0]["reason"])

    def test_wrong_shaped_inputs_and_prompt_fail_the_case_before_inference(self):
        from aictl.cmd.eval import _run_case
        for case, fragment in (
            ({"id": "bad-inputs", "prompt": "hi", "inputs": 42, "assertions": []}, "inputs"),
            ({"id": "bad-prompt", "prompt": 42, "assertions": []}, "prompt"),
        ):
            with self.subTest(case=case["id"]):
                result = _run_case(case, "auto")
                self.assertFalse(result["passed"])
                self.assertIn(fragment, result["error"])
                self.assertIn("malformed case", result["error"])

    def test_normal_case_still_runs(self):
        from aictl.cmd.eval import _run_case
        result = _run_case({"id": "good", "prompt": "hi",
                            "assertions": [{"type": "min_length", "value": 1}]}, "auto")
        self.assertTrue(result["passed"])
        self.assertIsNone(result["error"])


if __name__ == "__main__":
    unittest.main()
