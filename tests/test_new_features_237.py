"""Pass 237: applying a stack must not report success when services fail.

The direct apply and recipe-run paths rendered every per-service error, but
still printed a success headline, persisted the stack as "running", and exited
0. That makes the common partial-deployment case — a web UI starts while the
inference backend did not — indistinguishable from success to scripts and to
`aictl ps`. The outcome is now degraded/error in state and non-zero in both
human and JSON modes when any service fails.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from aictl.stack.orchestrator import RunningService


def _capture(fn, args):
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        rc = fn(args)
    return rc, stdout.getvalue(), stderr.getvalue()


def _manifest(name="partial-stack"):
    return types.SimpleNamespace(name=name, services=[], source_file="<test>")


def _results(*statuses):
    services = []
    for index, status in enumerate(statuses):
        services.append(RunningService(
            name=f"svc{index}",
            stack="partial-stack",
            status=status,
            endpoint=f"http://localhost:{18080 + index}" if status != "error" else "",
            error="cannot start" if status == "error" else "",
        ))
    return services


class TestApplyPartialFailureOutcome(unittest.TestCase):
    def _args(self, state_dir, json_output=False, dry_run=False):
        return argparse.Namespace(
            file="stack.json", validate_only=False, dry_run=dry_run,
            quadlet=False, root=False, json=json_output, state_dir=state_dir,
        )

    def test_apply_partial_failure_exits_nonzero_and_marks_degraded(self):
        from aictl.cmd.apply import run
        from aictl.core.state import StateStore

        with tempfile.TemporaryDirectory() as td:
            with patch("aictl.cmd.apply.parse_file", return_value=_manifest()), \
                    patch("aictl.cmd.apply.apply_stack", return_value=_results("running", "error")):
                rc, stdout, stderr = _capture(run, self._args(td))

            self.assertEqual(rc, 1)
            self.assertNotIn("applied (direct)", stdout)
            self.assertIn("partially applied", stderr)
            self.assertEqual(StateStore(Path(td)).load_stacks()[0].status, "degraded")

    def test_apply_partial_failure_json_is_machine_readable_failure(self):
        from aictl.cmd.apply import run

        with tempfile.TemporaryDirectory() as td, \
                patch("aictl.cmd.apply.parse_file", return_value=_manifest()), \
                patch("aictl.cmd.apply.apply_stack", return_value=_results("running", "error")):
            rc, stdout, _ = _capture(run, self._args(td, json_output=True))

        payload = json.loads(stdout)
        self.assertEqual(rc, 1)
        self.assertFalse(payload["success"])
        self.assertEqual(payload["status"], "degraded")

    def test_apply_all_services_success_still_exits_zero(self):
        from aictl.cmd.apply import run
        from aictl.core.state import StateStore

        with tempfile.TemporaryDirectory() as td:
            with patch("aictl.cmd.apply.parse_file", return_value=_manifest()), \
                    patch("aictl.cmd.apply.apply_stack", return_value=_results("running", "starting")):
                rc, stdout, _ = _capture(run, self._args(td))

            self.assertEqual(rc, 0)
            self.assertIn("applied (direct)", stdout)
            self.assertEqual(StateStore(Path(td)).load_stacks()[0].status, "running")

    def test_recipe_partial_failure_exits_nonzero_and_marks_degraded(self):
        from aictl.cmd.recipe import run_recipe
        from aictl.core.state import StateStore

        args = argparse.Namespace(
            name="local-chat", dry_run=False, json=False, state_dir=None,
        )
        with tempfile.TemporaryDirectory() as td:
            args.state_dir = td
            with patch("aictl.cmd.recipe.get_recipe", return_value=_manifest("local-chat")), \
                    patch("aictl.cmd.recipe.apply_stack", return_value=_results("error", "running")):
                rc, stdout, stderr = _capture(run_recipe, args)

            self.assertEqual(rc, 1)
            self.assertNotIn("started", stdout)
            self.assertIn("partially applied", stderr)
            self.assertEqual(StateStore(Path(td)).load_stacks()[0].status, "degraded")


if __name__ == "__main__":
    unittest.main()
