"""Regression tests for the residual env-float audit lane.

These tests pin behavior verified against the real CLI surface in that lane:
out-of-range ports were kernel errors misreported as internal bugs, negative
isolation VRAM silently selected CPU mode, --ram was accepted but unused, and
`fabric damon` emitted leaf sysfs writes without the writes that create their
parent directories.
"""

from __future__ import annotations

import argparse
import io
import math
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _run_handler(fn, args):
    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = fn(args)
    return rc, out.getvalue(), err.getvalue()


def _parser_for(register):
    parser = argparse.ArgumentParser(prog="aictl")
    sub = parser.add_subparsers()
    register(sub)
    return parser


class TestPortValidationWiring(unittest.TestCase):
    def _assert_parse_rejected(self, register, argv):
        parser = _parser_for(register)
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                parser.parse_args(argv)
        self.assertEqual(cm.exception.code, 2)

    def test_serve_proxy_and_daemon_reject_out_of_range_port_at_parse_time(self):
        from aictl.cmd import daemon, proxy, serve
        self._assert_parse_rejected(serve.register, ["serve", "--port", "65536"])
        self._assert_parse_rejected(proxy.register, ["proxy", "--port", "0"])
        self._assert_parse_rejected(daemon.register, ["daemon", "status", "--port", "-1"])

    def test_demo_rejects_out_of_range_ports_at_parse_time(self):
        from aictl.cmd import demo
        self._assert_parse_rejected(
            demo.register, ["demo", "--engine-port", "70000", "--daemon-port", "7700"])
        self._assert_parse_rejected(
            demo.register, ["demo", "--engine-port", "9999", "--daemon-port", "0"])

    def test_proxy_rejects_programmatic_invalid_port_before_success_output(self):
        from aictl.cmd import proxy
        rc, out, err = _run_handler(proxy.run, argparse.Namespace(
            host="127.0.0.1", port=70000, state_dir=None))
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("--port", err)

    def test_serve_demo_and_daemon_status_reject_programmatic_invalid_port(self):
        from aictl.cmd import daemon, demo, serve
        for fn, ns in (
            (serve.run, argparse.Namespace(host="127.0.0.1", port=-1, state_dir=None)),
            (demo.run, argparse.Namespace(engine_port=0, daemon_port=7700,
                                          host="127.0.0.1", auto=True)),
            (daemon.run_status, argparse.Namespace(host="127.0.0.1", port=65536, json=True)),
        ):
            rc, out, err = _run_handler(fn, ns)
            self.assertEqual(rc, 1)
            self.assertEqual(out, "")
            self.assertIn("port", err)


class TestIsolationCapacityValidation(unittest.TestCase):
    def test_negative_vram_is_rejected_not_folded_into_cpu_mode(self):
        from aictl.runtime.isolation import generate_isolation_for_model
        with self.assertRaisesRegex(ValueError, "vram_gb"):
            generate_isolation_for_model("llama3:8b", 8.0, vram_gb=-1)

    def test_nonfinite_vram_and_ram_are_rejected(self):
        from aictl.runtime.isolation import generate_isolation_for_model
        for kwargs in ({"vram_gb": math.inf}, {"ram_gb": math.nan}):
            with self.assertRaises(ValueError, msg=repr(kwargs)):
                generate_isolation_for_model("llama3:8b", 8.0, **kwargs)

    def test_insufficient_declared_ram_is_rejected(self):
        from aictl.runtime.isolation import generate_isolation_for_model
        # 8B params in CPU mode needs 8 * 2 * 1.2 = 19.2 GB.
        with self.assertRaisesRegex(ValueError, "insufficient"):
            generate_isolation_for_model("llama3:8b", 8.0, vram_gb=0, ram_gb=8)

    def test_sufficient_declared_ram_preserves_existing_config(self):
        from aictl.runtime.isolation import generate_isolation_for_model
        cfg = generate_isolation_for_model("llama3:8b", 8.0, vram_gb=24, ram_gb=32)
        self.assertEqual(cfg.memory_min_gb, 4.0)
        self.assertEqual(cfg.memory_max_gb, 8.0)

    def test_config_handler_rejects_invalid_values_without_json_body(self):
        from aictl.cmd.isolation import run_config
        rc, out, err = _run_handler(run_config, argparse.Namespace(
            model="llama3:8b", params=8.0, vram=-1, ram=0, json=True))
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("vram_gb", err)

    def test_parser_rejects_negative_vram_and_ram(self):
        from aictl.cmd import isolation
        parser = _parser_for(isolation.register)
        for argv in (
            ["isolation", "config", "m", "--vram", "-1"],
            ["isolation", "config", "m", "--ram", "-1"],
            ["isolation", "apply", "m", "--vram", "-1"],
        ):
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit, msg=repr(argv)):
                    parser.parse_args(argv)


class TestDamonConfigSequence(unittest.TestCase):
    def test_config_contains_kernel_documented_construction_sequence_in_order(self):
        from aictl.runtime.fabric import generate_damon_config
        writes = generate_damon_config(pid=1234, sample_us=5000)["sysfs_writes"]
        base = "/sys/kernel/mm/damon/admin/kdamonds"
        self.assertEqual(list(writes), [
            f"{base}/nr_kdamonds",
            f"{base}/0/contexts/nr_contexts",
            f"{base}/0/contexts/0/operations",
            f"{base}/0/contexts/0/targets/nr_targets",
            f"{base}/0/contexts/0/targets/0/pid_target",
            f"{base}/0/contexts/0/monitoring_attrs/intervals/sample_us",
            f"{base}/0/contexts/0/monitoring_attrs/intervals/aggr_us",
            f"{base}/0/state",
        ])
        self.assertEqual(writes[f"{base}/0/contexts/0/operations"], "vaddr")
        self.assertEqual(writes[f"{base}/0/contexts/0/targets/0/pid_target"], "1234")
        self.assertEqual(writes[f"{base}/0/state"], "on")

    def test_invalid_pid_and_intervals_are_rejected(self):
        from aictl.runtime.fabric import generate_damon_config
        for kwargs in (
            {"pid": 0}, {"pid": -1}, {"pid": True},
            {"pid": 1, "sample_us": 0}, {"pid": 1, "aggr_us": -1},
        ):
            with self.assertRaises(ValueError, msg=repr(kwargs)):
                generate_damon_config(**kwargs)

    def test_handler_rejects_invalid_values_without_json_body(self):
        from aictl.cmd.fabric import run_damon
        rc, out, err = _run_handler(run_damon, argparse.Namespace(
            pid=-1, sample_us=5000, json=True))
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("pid", err)

    def test_parser_rejects_nonpositive_pid_and_sample(self):
        from aictl.cmd import fabric
        parser = _parser_for(fabric.register)
        for argv in (
            ["fabric", "damon", "0"],
            ["fabric", "damon", "123", "--sample-us", "0"],
        ):
            with redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit, msg=repr(argv)):
                    parser.parse_args(argv)


if __name__ == "__main__":
    unittest.main()
