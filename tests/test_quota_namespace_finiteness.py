"""Regression tests for non-finite quota limits passed around argparse."""

import argparse
import contextlib
import io
import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class TestQuotaNamespaceFiniteness(unittest.TestCase):
    def _run_create(self, tokens_per_month):
        from aictl.cmd.quota import run_create

        with tempfile.TemporaryDirectory() as td:
            with patch.dict(os.environ, {"AIOS_STATE_DIR": td}):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = run_create(argparse.Namespace(
                        team="programmatic-team",
                        tokens_per_month=tokens_per_month,
                        priority="normal",
                        json=True,
                    ))
                qpath = Path(td, "quotas.json")
                raw = qpath.read_text(encoding="utf-8") if qpath.exists() else ""
                return rc, out.getvalue(), raw

    def test_nonfinite_tokens_per_month_rejected_before_save(self):
        for value in (math.nan, math.inf, -math.inf):
            with self.subTest(value=value):
                rc, out, raw = self._run_create(value)
                self.assertEqual(rc, 1)
                payload = json.loads(out)
                self.assertIn("finite", payload["error"])
                self.assertEqual(raw, "")

    def test_positive_finite_tokens_per_month_still_accepted(self):
        rc, out, raw = self._run_create(1000)
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["tokens_per_month"], 1000)
        self.assertIn('"tokens_per_month": 1000', raw)


if __name__ == "__main__":
    unittest.main()
