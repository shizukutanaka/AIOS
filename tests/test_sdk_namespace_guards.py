"""Regression tests: values that bypass the CLI parser entirely (P-13).

The argparse layer validates numeric flags with shared types
(``positive_int`` / ``nonneg_int`` / ``finite_float`` in
``aictl.core.argtypes``), and that module's contract says handlers keep
their own guards as defense-in-depth for programmatic callers that
construct a ``Namespace`` directly. An inventory of every typed flag's
consumer found that contract broken in ten places — the value was used
exactly where the parser type had been added to protect it:

- ``KeyManager.generate_key`` stored a negative rpm verbatim and folded
  a negative expires into the 0 sentinel (a key that never expires).
- ``daemon logs`` sliced with the raw count (0 = whole log, -2 = all
  but the first two lines).
- ``cost budget`` compared against an infinite ``monthly_max`` (every
  projection "under budget") and emitted NaN/Infinity JSON literals.
- ``capacity`` divided by a raw ``concurrent`` (0 crashed) and reported
  "loads" for negative context/concurrent.
- ``DGDRSpec`` carried negative SLA targets into ``meets_sla`` /
  ``disagg_recommended`` (both inverted) and into generated manifests.
- ``optimize_vllm_flags`` crashed on a NaN/inf model size and generated
  flags for negative sizes / GPU counts.
- ``spec bench`` printed a negative speedup and a vLLM command with
  ``--num-speculative-tokens -3``.
- ``generate_isolation_for_model`` produced NaN/negative memory limits
  (written into systemd units by the apply path).
- ``tco summary`` / ``tco fairshare`` emitted NaN/Infinity literals for
  a non-finite carbon intensity / window.
- ``dash --watch`` let an infinite interval reach ``time.sleep``.

Each test below builds the Namespace (or calls the consumer) directly,
the way an SDK caller does, and pins the consumer-side guard. The
consumers that already validated, clamped or degraded loudly (audit,
snapshot, model cleanup/cache, context gc, meter quota, warmup, rag,
recommend, optimize --top, route --n, fit, lora autotune, engines
conformance, gate --jobs) are not re-pinned here; they were verified by
probe for this pass.
"""

from __future__ import annotations

import argparse
import io
import math
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory


def _run(fn, args):
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = fn(args)
    return rc, buf.getvalue()


class TestApiKeyNamespaceBypass(unittest.TestCase):
    def test_negative_expires_rejected_not_folded_to_never(self):
        from aictl.core.apikeys import KeyManager
        with TemporaryDirectory() as td:
            mgr = KeyManager(Path(td))
            with self.assertRaises(ValueError):
                mgr.generate_key("svc", expires_days=-1)
            self.assertEqual(mgr.list_keys(), [])

    def test_negative_rpm_rejected_not_stored(self):
        from aictl.core.apikeys import KeyManager
        with TemporaryDirectory() as td:
            mgr = KeyManager(Path(td))
            with self.assertRaises(ValueError):
                mgr.generate_key("svc", rate_limit_rpm=-5)
            self.assertEqual(mgr.list_keys(), [])

    def test_zero_sentinels_still_mean_unlimited_and_never(self):
        from aictl.core.apikeys import KeyManager
        with TemporaryDirectory() as td:
            mgr = KeyManager(Path(td))
            _raw, key = mgr.generate_key("svc", rate_limit_rpm=0, expires_days=0)
            self.assertEqual(key.rate_limit_rpm, 0)
            self.assertEqual(key.expires_at, 0)


class TestDaemonLogsNamespaceBypass(unittest.TestCase):
    def test_zero_and_negative_lines_floor_at_one(self):
        from aictl.cmd import daemon
        with TemporaryDirectory() as td:
            Path(td, "daemon.log").write_text(
                "\n".join(f"line{i}" for i in range(10)))
            import aictl.cmd.daemon as dmod
            orig = dmod.resolve_state_dir
            dmod.resolve_state_dir = lambda *a, **kw: Path(td)
            try:
                for n in (0, -2):
                    rc, out = _run(daemon.run_logs, argparse.Namespace(
                        lines=n, json=True))
                    self.assertEqual(rc, 0)
                    import json
                    self.assertEqual(len(json.loads(out)["lines"]), 1)
                rc, out = _run(daemon.run_logs, argparse.Namespace(
                    lines=3, json=True))
                self.assertEqual(len(json.loads(out)["lines"]), 3)
            finally:
                dmod.resolve_state_dir = orig


class TestCostBudgetNamespaceBypass(unittest.TestCase):
    def test_infinite_monthly_max_rejected(self):
        from aictl.cmd import cost
        rc, _out = _run(cost.run_budget, argparse.Namespace(
            monthly_max=math.inf, currency="JPY", days=14, json=True))
        self.assertEqual(rc, 1)

    def test_nan_monthly_max_rejected(self):
        from aictl.cmd import cost
        rc, _out = _run(cost.run_budget, argparse.Namespace(
            monthly_max=math.nan, currency="JPY", days=14, json=True))
        self.assertEqual(rc, 1)


class TestCapacityNamespaceBypass(unittest.TestCase):
    def _args(self, **kw):
        base = dict(model="llama3.1:8b", gpu="RTX 4090", compare="",
                    pack="", quant="all", context=8192, concurrent=1,
                    json=True)
        base.update(kw)
        return argparse.Namespace(**base)

    def test_negative_context_rejected(self):
        from aictl.cmd import capacity
        rc, _ = _run(capacity.run, self._args(context=-8192))
        self.assertEqual(rc, 1)

    def test_zero_concurrent_rejected_not_division_crash(self):
        from aictl.cmd import capacity
        rc, _ = _run(capacity.run, self._args(concurrent=0))
        self.assertEqual(rc, 1)

    def test_negative_concurrent_rejected(self):
        from aictl.cmd import capacity
        rc, _ = _run(capacity.run, self._args(concurrent=-2))
        self.assertEqual(rc, 1)


class TestDGDRSpecNamespaceBypass(unittest.TestCase):
    def test_negative_sla_targets_rejected_at_construction(self):
        from aictl.runtime.dynamo import DGDRSpec
        with self.assertRaises(ValueError):
            DGDRSpec(model="llama-8b", sla_throughput_tps=-100)
        with self.assertRaises(ValueError):
            DGDRSpec(model="llama-8b", sla_ttft_ms=-500)
        with self.assertRaises(ValueError):
            DGDRSpec(model="llama-8b", sla_tpot_ms=0)

    def test_valid_spec_still_estimates(self):
        from aictl.runtime.dynamo import DGDRSpec, estimate_dgdr_resources
        est = estimate_dgdr_resources(DGDRSpec(model="llama-8b", hardware="H100"))
        self.assertIn("meets_sla", est)


class TestOptimizeNamespaceBypass(unittest.TestCase):
    def _hw(self, **kw):
        from aictl.runtime.optimize import HardwareProfile
        base = dict(gpu_name="RTX 4090", gpu_count=1, vram_per_gpu_mb=24576,
                    compute_capability=89)
        base.update(kw)
        return HardwareProfile(**base)

    def test_nan_and_inf_model_size_rejected(self):
        from aictl.runtime.optimize import optimize_vllm_flags
        for bad in (math.nan, math.inf, -8.0, 0.0):
            with self.assertRaises(ValueError):
                optimize_vllm_flags("m", bad, self._hw())

    def test_negative_gpu_count_rejected(self):
        from aictl.runtime.optimize import optimize_vllm_flags
        with self.assertRaises(ValueError):
            optimize_vllm_flags("m", 8.0, self._hw(gpu_count=-1))

    def test_valid_call_still_works(self):
        from aictl.runtime.optimize import optimize_vllm_flags
        result = optimize_vllm_flags("llama3.1:8b", 8.0, self._hw())
        self.assertIn("--model", result.flags)


class TestSpecBenchNamespaceBypass(unittest.TestCase):
    def test_negative_gamma_rejected(self):
        from aictl.cmd import spec
        rc, out = _run(spec.run_bench, argparse.Namespace(
            target="llama3.1:70b", draft="llama3.2:1b", gamma=-3, json=True))
        self.assertEqual(rc, 1)
        self.assertNotIn("num-speculative-tokens -3", out)


class TestIsolationNamespaceBypass(unittest.TestCase):
    def test_nonfinite_and_negative_params_rejected(self):
        from aictl.runtime.isolation import generate_isolation_for_model
        for bad in (math.nan, math.inf, -7.0, 0.0):
            with self.assertRaises(ValueError):
                generate_isolation_for_model("m", bad)

    def test_valid_params_still_work(self):
        from aictl.runtime.isolation import generate_isolation_for_model
        cfg = generate_isolation_for_model("llama3:8b", 8.0, vram_gb=24)
        self.assertGreater(cfg.memory_min_gb, 0)


class TestTcoNamespaceBypass(unittest.TestCase):
    def test_nan_carbon_intensity_rejected(self):
        from aictl.cmd import tco
        rc, out = _run(tco.run_summary, argparse.Namespace(
            period_days=30, carbon_intensity=math.nan, json=True))
        self.assertEqual(rc, 1)
        self.assertNotIn("NaN", out)

    def test_infinite_window_rejected(self):
        from aictl.cmd import tco
        rc, out = _run(tco.run_fairshare, argparse.Namespace(
            window=math.inf, json=True))
        self.assertEqual(rc, 1)
        self.assertNotIn("Infinity", out)


class TestDashNamespaceBypass(unittest.TestCase):
    def test_infinite_interval_falls_back_not_overflow(self):
        # The watch loop would run forever; drive it with a fake sleep that
        # records the interval and stops the loop after one iteration.
        import aictl.cmd.dash as dash
        seen = {}

        def fake_sleep(seconds):
            seen["interval"] = seconds
            raise KeyboardInterrupt

        orig_sleep = dash.time.sleep
        orig_render = dash._render
        orig_clear = dash._clear
        dash.time.sleep = fake_sleep
        dash._render = lambda: None
        dash._clear = lambda: None
        try:
            rc, _ = _run(dash.run, argparse.Namespace(
                watch=True, interval=math.inf))
        finally:
            dash.time.sleep = orig_sleep
            dash._render = orig_render
            dash._clear = orig_clear
        self.assertEqual(rc, 0)
        self.assertTrue(math.isfinite(seen["interval"]))
        self.assertGreaterEqual(seen["interval"], 0.5)


if __name__ == "__main__":
    unittest.main()
