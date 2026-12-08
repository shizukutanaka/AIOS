"""Regression tests: non-finite floats must not be accepted as config input.

`float("nan")` and `float("inf")` are valid Python conversions, so the CLI's
type coercion accepted them. Several range checks then compared false against
NaN (or true for positive infinity), the mutation reported success, and the
loader — which deliberately degrades non-finite persisted floats to defaults —
made the value vanish on the next read.
"""

from __future__ import annotations

import argparse
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

from tests.support import IsolatedStateTestCase


class TestNonFiniteConfigInput(IsolatedStateTestCase):
    def _set(self, key: str, value: str) -> tuple[int, str]:
        from aictl.cmd.config import run_set

        out, errbuf = io.StringIO(), io.StringIO()
        args = argparse.Namespace(state_dir=str(self.state_dir), key=key,
                                  value=value, json=False)
        with redirect_stdout(out), redirect_stderr(errbuf):
            code = run_set(args)
        return code, out.getvalue() + errbuf.getvalue()

    def test_non_finite_floats_are_refused_instead_of_reporting_success(self):
        for key in (
            "slo.ttft_p95_ms",
            "slo.itl_p95_ms",
            "slo.tokens_per_sec_min",
            "slo.error_rate_max",
            "slo.kv_cache_max",
            "slo.psi_memory_some_max",
            "fair_share_yield_ratio",
            "fair_share_window_seconds",
            "fair_share_queue_timeout_seconds",
            "cache_similarity_floor",
            "route_knn_min_agreement",
        ):
            for value in ("nan", "inf", "-inf"):
                with self.subTest(key=key, value=value):
                    config_path = self.state_dir / "config.json"
                    if config_path.exists():
                        config_path.unlink()
                    code, output = self._set(key, value)
                    self.assertEqual(code, 1)
                    self.assertIn("finite", output)
                    self.assertFalse(config_path.exists())

    def test_import_refuses_a_non_finite_float(self):
        from aictl.cmd.config import run_import

        source = self.state_dir / "import.json"
        source.write_text(json.dumps({"fair_share_window_seconds": float("nan")}))
        out, errbuf = io.StringIO(), io.StringIO()
        args = argparse.Namespace(state_dir=str(self.state_dir), file=str(source),
                                  json=False)
        with redirect_stdout(out), redirect_stderr(errbuf):
            code = run_import(args)
        self.assertEqual(code, 1)
        self.assertIn("finite", out.getvalue() + errbuf.getvalue())
        self.assertFalse((self.state_dir / "config.json").exists())

    def test_finite_edge_values_still_follow_their_documented_rules(self):
        # Zero is explicitly documented as the cumulative fair-share window;
        # rejecting non-finite input must not tighten unrelated boundaries.
        code, _ = self._set("fair_share_window_seconds", "0")
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
