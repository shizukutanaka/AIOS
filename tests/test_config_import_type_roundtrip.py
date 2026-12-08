"""Regression tests for config import type validation."""

from __future__ import annotations

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse
import contextlib
import io
import json
import unittest

from tests.support import IsolatedStateTestCase


class TestConfigImportTypeValidation(IsolatedStateTestCase):
    def _import_payload(self, payload: dict) -> tuple[int, str]:
        from aictl.cmd.config import run_import

        source = self.state_dir / "import.json"
        source.write_text(json.dumps(payload))
        out = io.StringIO()
        args = argparse.Namespace(state_dir=str(self.state_dir), file=str(source), json=False)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = run_import(args)
        return code, out.getvalue()

    def test_float_for_integer_port_is_rejected_before_saving(self):
        code, output = self._import_payload({"daemon": {"port": 8080.0}})
        self.assertEqual(code, 1)
        self.assertIn("daemon.port", output)
        self.assertFalse((self.state_dir / "config.json").exists())

    def test_bool_for_integer_port_is_rejected_before_saving(self):
        code, output = self._import_payload({"daemon": {"port": True}})
        self.assertEqual(code, 1)
        self.assertIn("daemon.port", output)
        self.assertFalse((self.state_dir / "config.json").exists())

    def test_string_for_integer_root_field_is_rejected_before_saving(self):
        code, output = self._import_payload({"route_knn_margin": "5"})
        self.assertEqual(code, 1)
        self.assertIn("route_knn_margin", output)
        self.assertFalse((self.state_dir / "config.json").exists())

    def test_string_for_boolean_field_is_rejected_before_saving(self):
        code, output = self._import_payload({"quadlet_rootless": "false"})
        self.assertEqual(code, 1)
        self.assertIn("quadlet_rootless", output)
        self.assertFalse((self.state_dir / "config.json").exists())

    def test_correctly_typed_import_roundtrips_unchanged(self):
        from aictl.core.config import load_config

        code, _ = self._import_payload({
            "daemon": {"port": 8080},
            "route_knn_margin": 6,
            "quadlet_rootless": False,
            "slo": {"ttft_p95_ms": 250.0},
        })
        self.assertEqual(code, 0)
        loaded = load_config(self.state_dir)
        self.assertEqual(loaded.daemon.port, 8080)
        self.assertEqual(loaded.route_knn_margin, 6)
        self.assertIs(loaded.quadlet_rootless, False)
        self.assertEqual(loaded.slo.ttft_p95_ms, 250.0)


if __name__ == "__main__":
    unittest.main()
