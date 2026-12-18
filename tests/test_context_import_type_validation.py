"""Regression tests for context snapshot import type validation."""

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


class TestContextImportTypeValidation(IsolatedStateTestCase):
    def _import_payload(self, payload: dict) -> tuple[int, str]:
        from aictl.cmd.context import run_import

        source = self.state_dir / "context-import.json"
        source.write_text(json.dumps(payload))
        out = io.StringIO()
        args = argparse.Namespace(state_dir=str(self.state_dir), file=str(source), json=False)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = run_import(args)
        return code, out.getvalue()

    def _valid_payload(self) -> dict:
        return {
            "snapshot_id": "ctx-1",
            "engine": "ollama",
            "model": "model-a",
            "created_at": 1.0,
            "size_bytes": 0,
            "num_entries": 2,
            "ttl_seconds": 3600,
            "metadata": {},
            "status": "saved",
        }

    def test_non_string_identity_fields_are_rejected_before_saving(self):
        payload = self._valid_payload()
        payload["snapshot_id"] = 123
        payload["engine"] = 456

        code, output = self._import_payload(payload)

        self.assertEqual(code, 1)
        self.assertIn("snapshot_id must be a string", output)
        self.assertIn("engine must be a string", output)
        self.assertFalse((self.state_dir / "contexts" / "index.json").exists())

    def test_loader_checked_optional_field_types_are_rejected_before_saving(self):
        mutations = [
            ("created_at", "1.0"),
            ("size_bytes", True),
            ("num_entries", "2"),
            ("ttl_seconds", {}),
            ("metadata", []),
            ("status", 7),
        ]
        for field_name, value in mutations:
            with self.subTest(field_name=field_name):
                payload = self._valid_payload()
                payload[field_name] = value

                code, output = self._import_payload(payload)

                self.assertEqual(code, 1)
                self.assertIn(field_name, output)
                self.assertFalse((self.state_dir / "contexts" / "index.json").exists())

    def test_missing_model_is_a_clean_validation_error(self):
        payload = self._valid_payload()
        del payload["model"]

        code, output = self._import_payload(payload)

        self.assertEqual(code, 1)
        self.assertIn("missing required field: model", output)
        self.assertNotIn("report", output.lower())
        self.assertFalse((self.state_dir / "contexts" / "index.json").exists())

    def test_correctly_typed_import_roundtrips_into_listing(self):
        from aictl.runtime.continuity import ContextContinuityEngine

        code, _ = self._import_payload(self._valid_payload())

        self.assertEqual(code, 0)
        snapshots = ContextContinuityEngine().list_snapshots()
        self.assertEqual(len(snapshots), 1)
        snap = snapshots[0]
        self.assertEqual(snap.snapshot_id, "ctx-1")
        self.assertEqual(snap.engine, "ollama")
        self.assertEqual(snap.model, "model-a")
        self.assertEqual(snap.num_entries, 2)
        self.assertEqual(snap.status, "saved")


if __name__ == "__main__":
    unittest.main()
