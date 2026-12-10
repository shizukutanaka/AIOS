"""Regression tests: physical quantities whose range check had no owner (P-13).

The parse layers (``finite_float`` on the CLI, ``_float_arg`` in the MCP
server) own *finiteness* only; their contract says sign and range stay each
consumer's business. An inventory of every physical quantity that flows
through those layers (plus the quantities the TCO config stores) found the
consumers that never took up that side of the contract:

- ``tco summary --carbon-intensity``: the consumer checked finiteness only,
  so a negative intensity printed a negative CO₂e and a negative
  "km driven" equivalent — on the CLI, via a direct Namespace, and through
  the MCP ``aictl_tco`` tool. The same handler also folded an explicit 0
  into the 500 default via a falsy ``or`` (the MCP tool, which checks for
  the key's presence, honoured 0), silently changing the caller's value.
- ``tco fairshare --window``: a negative window degraded silently to the
  cumulative view (``window > 0`` is False) — the same silent wrong answer
  the existing NaN guard was written to prevent.
- ``cost budget --monthly-max``: a negative limit made every projection
  "exceeded" forever and was printed verbatim as if it were a real budget
  (the mirror image of the infinite limit the finite guard rejects).
- The stored TCO config (``gpu_price_jpy`` / ``kwh_rate_jpy`` /
  ``gpu_watts``): ``_load_config`` coerced types but not range or
  finiteness, so negative values produced negative kWh, electricity cost,
  depreciation and total TCO in every consumer, and a NaN wattage (JSON
  accepts the literal) crashed ``run_summary`` outright in ``round()``.

Quantities verified by probe to already own their range at the consumer
are not re-pinned here: cost --hours (core ``estimate_cost`` enforces
(0, 24]), deploy --size and isolation --params (positive-finite checks in
``optimize_vllm_flags`` / ``generate_isolation_for_model``), MCP
``model_size_b`` (same optimize check), dash --interval (finite fallback
plus a 0.5s floor), engines --timeout (conformance degrades to a complete
"unreachable" report, never raises), and the config's
``depreciation_months`` (consumers floor it at 1).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory


def _run(fn, args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = fn(args)
    return rc, out.getvalue(), err.getvalue()


class _StateDirCase(unittest.TestCase):
    """Run against a throwaway state dir so config/metering stay isolated."""

    def setUp(self):
        self._td = TemporaryDirectory()
        self._saved = os.environ.get("AIOS_STATE_DIR")
        os.environ["AIOS_STATE_DIR"] = self._td.name
        # run_summary consults the process-global semantic cache, whose db
        # path is resolved at construction; drop it so it is rebuilt under
        # this test's state dir instead of a previous test's deleted one.
        import aictl.core.sem_cache as sem_cache
        sem_cache._DEFAULT_CACHE = None

    def tearDown(self):
        import aictl.core.sem_cache as sem_cache
        sem_cache._DEFAULT_CACHE = None
        if self._saved is None:
            os.environ.pop("AIOS_STATE_DIR", None)
        else:
            os.environ["AIOS_STATE_DIR"] = self._saved
        self._td.cleanup()

    def write_tco_config(self, text: str) -> None:
        Path(self._td.name, "tco.json").write_text(text)


class TestCarbonIntensityRange(_StateDirCase):
    def test_negative_carbon_intensity_rejected(self):
        from aictl.cmd import tco
        rc, out, err = _run(tco.run_summary, argparse.Namespace(
            period_days=30, carbon_intensity=-500.0, json=True))
        self.assertEqual(rc, 1)
        self.assertIn("carbon-intensity", err)
        self.assertNotIn("co2e_kg", out)

    def test_explicit_zero_carbon_intensity_honoured(self):
        from aictl.cmd import tco
        rc, out, _ = _run(tco.run_summary, argparse.Namespace(
            period_days=30, carbon_intensity=0.0, json=True))
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["carbon_intensity_gco2_kwh"], 0.0)
        self.assertEqual(payload["co2e_kg"], 0.0)

    def test_default_carbon_intensity_unchanged(self):
        from aictl.cmd import tco
        rc, out, _ = _run(tco.run_summary, argparse.Namespace(
            period_days=30, carbon_intensity=None, json=True))
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["carbon_intensity_gco2_kwh"], 500)

    def test_mcp_negative_carbon_intensity_is_error(self):
        from aictl.mcp_server import _tool_tco
        res = _tool_tco({"carbon_intensity": -500})
        self.assertTrue(res.get("isError"))
        self.assertIn("carbon-intensity", res["content"][0]["text"])


class TestFairshareWindowRange(_StateDirCase):
    def test_negative_window_rejected(self):
        from aictl.cmd import tco
        rc, out, err = _run(tco.run_fairshare, argparse.Namespace(
            window=-3600.0, json=True))
        self.assertEqual(rc, 1)
        self.assertIn("--window", err)

    def test_zero_window_still_cumulative(self):
        from aictl.cmd import tco
        rc, _, _ = _run(tco.run_fairshare, argparse.Namespace(
            window=0.0, json=True))
        self.assertEqual(rc, 0)

    def test_positive_window_still_windowed(self):
        from aictl.core.metering import TokenMeter
        from aictl.cmd import tco
        TokenMeter().record("e1", "m", prompt_tokens=10, completion_tokens=5)
        rc, out, _ = _run(tco.run_fairshare, argparse.Namespace(
            window=3600.0, json=True))
        self.assertEqual(rc, 0)
        self.assertIn("window", json.loads(out))


class TestBudgetRange(_StateDirCase):
    def test_negative_monthly_max_rejected(self):
        from aictl.cmd import cost
        rc, out, err = _run(cost.run_budget, argparse.Namespace(
            monthly_max=-100.0, currency="JPY", days=14, json=True))
        self.assertEqual(rc, 1)
        self.assertIn("monthly-max", err)
        self.assertNotIn("monthly_max", out)

    def test_zero_monthly_max_still_checks(self):
        from aictl.cmd import cost
        rc, out, _ = _run(cost.run_budget, argparse.Namespace(
            monthly_max=0.0, currency="JPY", days=14, json=True))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["monthly_max"], 0.0)


class TestTcoConfigRanges(_StateDirCase):
    def test_negative_quantities_coerced_to_defaults(self):
        from aictl.cmd.tco import _load_config, _DEFAULTS
        self.write_tco_config(json.dumps({
            "gpu_price_jpy": -600000, "kwh_rate_jpy": -25, "gpu_watts": -350}))
        cfg = _load_config()
        for key in ("gpu_price_jpy", "kwh_rate_jpy", "gpu_watts"):
            self.assertEqual(cfg[key], _DEFAULTS[key], key)

    def test_nonfinite_quantities_coerced_to_defaults(self):
        from aictl.cmd.tco import _load_config, _DEFAULTS
        self.write_tco_config(
            '{"gpu_watts": NaN, "gpu_price_jpy": Infinity}')
        cfg = _load_config()
        self.assertEqual(cfg["gpu_watts"], _DEFAULTS["gpu_watts"])
        self.assertEqual(cfg["gpu_price_jpy"], _DEFAULTS["gpu_price_jpy"])

    def test_valid_quantities_preserved(self):
        from aictl.cmd.tco import _load_config
        self.write_tco_config(json.dumps({
            "gpu_price_jpy": 0, "kwh_rate_jpy": 33, "gpu_watts": 700,
            "depreciation_months": 12}))
        cfg = _load_config()
        self.assertEqual(cfg["gpu_price_jpy"], 0)
        self.assertEqual(cfg["kwh_rate_jpy"], 33)
        self.assertEqual(cfg["gpu_watts"], 700)
        self.assertEqual(cfg["depreciation_months"], 12)

    def test_summary_with_negative_config_has_no_negative_totals(self):
        from aictl.cmd import tco
        self.write_tco_config(json.dumps({
            "gpu_price_jpy": -600000, "kwh_rate_jpy": -25, "gpu_watts": -350,
            "depreciation_months": 36, "gpu_name": "RTX 4090"}))
        rc, out, _ = _run(tco.run_summary, argparse.Namespace(
            period_days=30, carbon_intensity=None, json=True))
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        for key in ("depreciation_jpy", "electricity_jpy", "total_jpy",
                    "kwh", "co2e_kg"):
            self.assertGreaterEqual(payload[key], 0, key)

    def test_summary_with_nan_watts_config_does_not_crash(self):
        from aictl.cmd import tco
        self.write_tco_config('{"gpu_watts": NaN}')
        rc, out, _ = _run(tco.run_summary, argparse.Namespace(
            period_days=30, carbon_intensity=None, json=True))
        self.assertEqual(rc, 0)
        self.assertNotIn("NaN", out)
        json.loads(out)


if __name__ == "__main__":
    unittest.main()
