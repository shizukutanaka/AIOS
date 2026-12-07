"""Regression tests: snapshot bundles are validated before they are trusted.

The snapshot subsystem had several readers for the same untrusted JSON, but only
`snapshot validate` performed even partial shape checks. `snapshot import`
accepted malformed bundles, `restore` applied node state before discovering bad
stack/model shapes and crashed halfway through, and list/validate/export crashed
on non-object roots. The tests below pin the shared boundary: malformed input is
rejected before state is written, while valid snapshots still round-trip.
"""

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

from aictl.core.state import StateStore  # noqa: E402
from aictl.core.snapshots import SnapshotManager  # noqa: E402


def _valid_payload(**overrides):
    payload = {
        "snapshot_id": "snap_test",
        "created_at": 1.0,
        "version": "test",
        "node_state": {},
        "stacks": [],
        "models": [],
        "cluster": {},
        "config": {},
    }
    payload.update(overrides)
    return payload


def _manager(state_dir: Path) -> SnapshotManager:
    return SnapshotManager(StateStore(state_dir))


def _run_silently(fn, args):
    out, errbuf = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errbuf):
        rc = fn(args)
    return rc, out.getvalue(), errbuf.getvalue()


class TestSnapshotImportValidation(unittest.TestCase):
    def test_malformed_bundle_rejected_and_not_written(self):
        from aictl.cmd.snapshot import run_import
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            source = state_dir / "bad-import.json"
            source.write_text(json.dumps(_valid_payload(
                snapshot_id="badshape",
                node_state=[],
                stacks={"not": "a list"},
                models=[42],
            )))

            rc, _, err = _run_silently(run_import, argparse.Namespace(
                file=str(source), state_dir=str(state_dir), restore=False, json=False))

            self.assertEqual(rc, 1)
            self.assertIn("Invalid snapshot", err)
            self.assertFalse((state_dir / "snapshots" / "badshape.json").exists())

    def test_deeply_nested_bundle_is_a_clean_rejection_not_a_crash(self):
        from aictl.cmd.snapshot import run_import
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            source = state_dir / "deep.json"
            nested = "[" * 50000 + "]" * 50000
            source.write_text(
                '{"snapshot_id":"deep","created_at":1,"version":"test",'
                '"stacks":[],"models":[],"config":' + nested + "}"
            )

            rc, _, err = _run_silently(run_import, argparse.Namespace(
                file=str(source), state_dir=str(state_dir), restore=False, json=False))

            self.assertEqual(rc, 1)
            self.assertTrue(err.strip())
            self.assertFalse((state_dir / "snapshots" / "deep.json").exists())


class TestSnapshotRestoreValidation(unittest.TestCase):
    def test_malformed_restore_is_rejected_before_any_state_write(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            mgr = _manager(state_dir)
            (mgr.snap_dir / "bad.json").write_text(json.dumps(_valid_payload(
                snapshot_id="bad",
                node_state={"node_id": "partially-applied"},
                stacks={"not": "a list"},
            )))

            success, msg = mgr.restore("bad")

            self.assertFalse(success)
            self.assertIn("Invalid snapshot", msg)
            self.assertEqual(mgr.store.load_node().node_id, "")
            self.assertEqual(mgr.store.load_stacks(), [])

    def test_bad_model_conversion_is_rejected_before_any_state_write(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            mgr = _manager(state_dir)
            (mgr.snap_dir / "badmodel.json").write_text(json.dumps(_valid_payload(
                snapshot_id="badmodel",
                node_state={"node_id": "partially-applied"},
                models=[{"id": "m", "size_bytes": {"not": "numeric"}}],
            )))

            success, msg = mgr.restore("badmodel")

            self.assertFalse(success)
            self.assertIn("Invalid snapshot", msg)
            self.assertEqual(mgr.store.load_node().node_id, "")
            self.assertEqual(mgr.store.list_models(), [])

    def test_sqlite_overflowing_model_size_is_rejected_before_any_state_write(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            mgr = _manager(state_dir)
            (mgr.snap_dir / "huge.json").write_text(json.dumps(_valid_payload(
                snapshot_id="huge",
                node_state={"node_id": "partially-applied"},
                models=[{"id": "m", "size_bytes": 2**63}],
            )))

            success, msg = mgr.restore("huge")

            self.assertFalse(success)
            self.assertIn("Invalid snapshot", msg)
            self.assertEqual(mgr.store.load_node().node_id, "")
            self.assertEqual(mgr.store.list_models(), [])

    def test_non_object_service_entries_are_rejected(self):
        from aictl.core.snapshots import validate_snapshot_data
        problems = validate_snapshot_data(_valid_payload(
            stacks=[{"name": "s", "services": ["not-an-object"]}]))
        self.assertTrue(any("services entries" in p for p in problems))

    def test_non_boolean_signed_flags_are_rejected(self):
        from aictl.core.snapshots import validate_snapshot_data
        problems = validate_snapshot_data(_valid_payload(
            models=[{"id": "m", "signed": 2**63}]))
        self.assertTrue(any("signed must be 0 or 1" in p for p in problems))

    def test_mistyped_peer_fields_are_rejected(self):
        from aictl.core.snapshots import validate_snapshot_data
        problems = validate_snapshot_data(_valid_payload(
            cluster={"peers": [{"address": "node", "last_seen": "never"}]}))
        self.assertTrue(any("last_seen" in p for p in problems))

    def test_valid_snapshot_still_restores(self):
        from aictl.core.state import NodeState, StackEntry
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            mgr = _manager(state_dir)
            mgr.store.save_node(NodeState(node_id="original", hostname="host"))
            mgr.store.save_stacks([StackEntry(name="stack", file="stack.json")])
            mgr.store.register_model("m1", "model", "digest")
            snap = mgr.create(label="roundtrip")
            mgr.store.save_node(NodeState(node_id="changed", hostname="host"))

            success, _ = mgr.restore(snap.snapshot_id)

            self.assertTrue(success)
            self.assertEqual(mgr.store.load_node().node_id, "original")
            self.assertEqual(len(mgr.store.load_stacks()), 1)
            self.assertEqual(len(mgr.store.list_models()), 1)


class TestSnapshotReadersAreDefensive(unittest.TestCase):
    def test_list_survives_non_object_roots(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            mgr = _manager(state_dir)
            (mgr.snap_dir / "list.json").write_text("[]")
            (mgr.snap_dir / "scalar.json").write_text("42")
            (mgr.snap_dir / "good.json").write_text(json.dumps(_valid_payload(
                snapshot_id="good")))
            (mgr.snap_dir / "weird.json").write_text(json.dumps({
                "snapshot_id": [], "created_at": "not-a-time", "version": 3,
                "stacks": {}, "models": 12,
            }))

            rows = mgr.list_snapshots()

            self.assertIn("good", [r["id"] for r in rows])
            weird = next(r for r in rows if r["id"] == "weird")
            self.assertEqual(weird["created_at"], 0)
            self.assertEqual(weird["stacks"], 0)
            self.assertEqual(weird["models"], 0)

    def test_validate_non_object_root_returns_error(self):
        from aictl.cmd.snapshot import run_validate
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            mgr = _manager(state_dir)
            (mgr.snap_dir / "bad.json").write_text("[]")

            captured = []
            with contextlib.redirect_stderr(io.StringIO()):
                from unittest.mock import patch
                with patch("aictl.cmd.snapshot.print_json", side_effect=captured.append):
                    rc = run_validate(argparse.Namespace(
                        id="bad", state_dir=str(state_dir), json=True))

            self.assertEqual(rc, 1)
            self.assertFalse(captured[0]["valid"])
            self.assertTrue(captured[0]["problems"])

    def test_export_non_object_root_returns_error(self):
        from aictl.cmd.snapshot import run_export
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            mgr = _manager(state_dir)
            (mgr.snap_dir / "bad.json").write_text("[]")

            rc, _, err = _run_silently(run_export, argparse.Namespace(
                id="bad", state_dir=str(state_dir), output="", json=False))

            self.assertEqual(rc, 1)
            self.assertTrue(err.strip())

    def test_diff_tolerates_malformed_stack_entries(self):
        from aictl.cmd.snapshot import _compute_diff
        a = {"version": "1", "stacks": ["broken"], "models": {}}
        b = {"version": "1", "stacks": [{"name": "good"}], "models": []}
        self.assertEqual(_compute_diff(a, b), ["Stack added: good"])


class TestSnapshotLookupContainment(unittest.TestCase):
    def test_restore_id_cannot_escape_snapshot_directory(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            mgr = _manager(state_dir)
            outside = state_dir / "outside.json"
            outside.write_text(json.dumps(_valid_payload(
                snapshot_id="outside",
                node_state={"node_id": "attacker"},
            )))

            success, _ = mgr.restore("../outside")

            self.assertFalse(success)
            self.assertEqual(mgr.store.load_node().node_id, "")

    def test_delete_id_cannot_escape_snapshot_directory(self):
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            mgr = _manager(state_dir)
            outside = state_dir / "outside.json"
            outside.write_text(json.dumps(_valid_payload(snapshot_id="outside")))

            self.assertFalse(mgr.delete("../outside"))
            self.assertTrue(outside.exists())


if __name__ == "__main__":
    unittest.main()
