"""Regression tests: guided schema inputs reject excessive nesting cleanly."""

from __future__ import annotations

import argparse
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aictl.cmd.guided import run_lint, run_validate
from aictl.core.constants import MAX_INPUT_DEPTH
from aictl.core.json_depth import json_depth_error, measure_json_depth
from aictl.runtime.guided import validate_json_schema
from aictl.runtime.schema_lint import lint_schema


def _nested_containers(depth):
    value = None
    for _ in range(depth):
        value = [value]
    return value


def _object_schema(wrapper_count, leaf=None):
    schema = {"type": "string"} if leaf is None else leaf
    for _ in range(wrapper_count):
        schema = {"type": "object", "required": ["n"],
                  "properties": {"n": schema}}
    return schema


def _schema_at_input_depth_limit():
    leaf = {"type": "string", "padding": []}
    return _object_schema((MAX_INPUT_DEPTH - 2) // 2, leaf)


def _schema_above_input_depth_limit():
    return _object_schema((MAX_INPUT_DEPTH + 1) // 2)


def _object_instance(wrapper_count):
    instance = "x"
    for _ in range(wrapper_count):
        instance = {"n": instance}
    return instance


def _array_schema(depth):
    schema = {"type": "string"}
    for _ in range(depth - 1):
        schema = {"type": "array", "items": schema}
    return schema


def _array_instance(depth):
    instance = "x"
    for _ in range(depth - 1):
        instance = [instance]
    return instance


class TestJsonDepthMeasurement(unittest.TestCase):
    def test_container_depth_is_measured_iteratively(self):
        self.assertEqual(measure_json_depth(None), 0)
        self.assertEqual(measure_json_depth({}), 1)
        self.assertEqual(measure_json_depth(_nested_containers(100)), 100)

    def test_scalar_leaves_do_not_count_as_container_depth(self):
        self.assertEqual(measure_json_depth({"a": ["x"]}), 2)

    def test_shared_container_graph_does_not_rewalk_every_path(self):
        value = []
        for _ in range(MAX_INPUT_DEPTH - 1):
            value = [value, value]
        self.assertEqual(measure_json_depth(value), MAX_INPUT_DEPTH)

    def test_depth_at_limit_is_accepted(self):
        self.assertIsNone(json_depth_error(_nested_containers(MAX_INPUT_DEPTH), "input"))

    def test_depth_above_limit_explains_the_limit(self):
        message = json_depth_error(_nested_containers(MAX_INPUT_DEPTH + 1), "input")
        self.assertIsNotNone(message)
        self.assertIn("maximum nesting depth", message)
        self.assertIn(str(MAX_INPUT_DEPTH), message)


class TestGuidedValidateDepthGuard(unittest.TestCase):
    def test_schema_at_limit_still_validates_normally(self):
        schema = _schema_at_input_depth_limit()
        instance = _object_instance((MAX_INPUT_DEPTH - 2) // 2)
        self.assertEqual(measure_json_depth(schema), MAX_INPUT_DEPTH)
        self.assertEqual(validate_json_schema(instance, schema), [])

    def test_array_validation_at_limit_still_recurses_normally(self):
        schema = _array_schema(MAX_INPUT_DEPTH)
        instance = _array_instance(MAX_INPUT_DEPTH)
        self.assertEqual(measure_json_depth(schema), MAX_INPUT_DEPTH)
        self.assertEqual(validate_json_schema(instance, schema), [])

    def test_schema_above_limit_is_a_validation_error(self):
        errors = validate_json_schema({}, _schema_above_input_depth_limit())
        self.assertEqual(len(errors), 1)
        self.assertIn("schema exceeds maximum nesting depth", errors[0])
        self.assertIn(str(MAX_INPUT_DEPTH), errors[0])

    def test_instance_above_limit_is_a_validation_error(self):
        errors = validate_json_schema(
            _nested_containers(MAX_INPUT_DEPTH + 1), {"type": "array"})
        self.assertEqual(len(errors), 1)
        self.assertIn("instance exceeds maximum nesting depth", errors[0])

    def test_validate_command_returns_invalid_not_recursion_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_p = Path(tmp) / "data.json"
            schema_p = Path(tmp) / "schema.json"
            data_p.write_text(json.dumps({}))
            schema_p.write_text(json.dumps(_schema_above_input_depth_limit()))
            out, errout = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(errout):
                rc = run_validate(argparse.Namespace(
                    data=str(data_p), schema=str(schema_p), json=True))
            self.assertEqual(rc, 2)
            payload = json.loads(out.getvalue())
            self.assertFalse(payload["valid"])
            self.assertIn("maximum nesting depth", payload["errors"][0])
            self.assertNotIn("RecursionError", errout.getvalue())


class TestJsonParseDepthBoundary(unittest.TestCase):
    def test_lint_parser_recursion_is_a_clean_input_error(self):
        schema_text = ('{"type":"object","properties":{"n":' * 5000
                       + '{"type":"string"}' + '}}' * 5000)
        with tempfile.TemporaryDirectory() as tmp:
            schema_p = Path(tmp) / "schema.json"
            schema_p.write_text(schema_text)
            out, errout = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(errout):
                rc = run_lint(argparse.Namespace(
                    schema=str(schema_p), strict=False, json=False))
            self.assertEqual(rc, 1)
            self.assertIn("too deeply nested", errout.getvalue())
            self.assertNotIn("Unexpected error", errout.getvalue())

    def test_validate_parser_recursion_is_a_clean_input_error(self):
        schema_text = ('{"type":"object","properties":{"n":' * 5000
                       + '{"type":"string"}' + '}}' * 5000)
        with tempfile.TemporaryDirectory() as tmp:
            data_p = Path(tmp) / "data.json"
            schema_p = Path(tmp) / "schema.json"
            data_p.write_text('{}')
            schema_p.write_text(schema_text)
            out, errout = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(errout):
                rc = run_validate(argparse.Namespace(
                    data=str(data_p), schema=str(schema_p), json=True))
            self.assertEqual(rc, 1)
            self.assertIn("too deeply nested", errout.getvalue())
            self.assertNotIn("Unexpected error", errout.getvalue())


class TestSchemaLintDepthGuard(unittest.TestCase):
    def test_schema_at_limit_is_still_linted(self):
        rules = [f.rule for f in lint_schema(_schema_at_input_depth_limit())]
        self.assertNotIn("input_too_deep", rules)
        self.assertIn("deep_nesting", rules)

    def test_schema_above_limit_yields_depth_finding_not_recursion(self):
        findings = lint_schema(_schema_above_input_depth_limit())
        self.assertEqual([f.rule for f in findings], ["input_too_deep"])
        self.assertIn("maximum nesting depth", findings[0].message)

    def test_lint_command_rejects_schema_above_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            schema_p = Path(tmp) / "schema.json"
            schema_p.write_text(json.dumps(_schema_above_input_depth_limit()))
            out, errout = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(errout):
                rc = run_lint(argparse.Namespace(
                    schema=str(schema_p), strict=False, json=False))
            self.assertEqual(rc, 1)
            self.assertIn("maximum nesting depth", errout.getvalue())
            self.assertNotIn("RecursionError", errout.getvalue())

    def test_lint_command_accepts_schema_at_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            schema_p = Path(tmp) / "schema.json"
            schema_p.write_text(json.dumps(_schema_at_input_depth_limit()))
            out, errout = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(errout):
                rc = run_lint(argparse.Namespace(
                    schema=str(schema_p), strict=False, json=False))
            self.assertEqual(rc, 0)
            self.assertNotIn("RecursionError", errout.getvalue())


if __name__ == "__main__":
    unittest.main()
