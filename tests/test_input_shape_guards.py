"""Regression tests: wrong-shaped input at the network boundaries (P-13).

Each surface below parses JSON that comes from outside the process
(MCP clients on stdio, HTTP clients of the two daemons, inference engines
answering adapter probes). A payload that is valid JSON of the wrong shape
used to escape the guards written for malformed JSON:

- MCP: a non-object line (or non-object params) raised AttributeError out
  of handle_request, and the stdio loop only caught JSONDecodeError — one
  bad line killed the whole server process.
- proxy: invalid JSON and non-object bodies dropped the connection with
  no response at all (aiosd already answered 400 for malformed JSON).
- aiosd: non-object bodies dropped the connection with no response.
- adapters: an engine answering with a top-level array (or non-object
  items) raised AttributeError out of health(), aborting discover_engines
  for every engine.

These tests pin the fixed behavior: the boundary answers with an error
scoped to that one request/probe, and everything else keeps working.

The second half pins the same class at the CLI / gate boundary:

- ``aictl``'s hand-rolled argv pre-scan used to swallow a dangling
  ``--state-dir`` (running against a state directory the user never
  chose, exit 0) and to consume a following flag as its value
  (``--state-dir --json`` created a state directory literally named
  ``--json`` in the current directory and wrote state into it).
- argparse ``type=float`` accepted 'nan' / 'inf' / '1e999', and the
  consumers without their own validators let them through:
  ``cost budget --monthly-max inf`` reported every projection as
  under budget (the guard silently open), and 'nan' was emitted as a
  bare ``NaN`` literal into --json output.
- ``gate --jobs`` took a bare ``type=int``; a negative count passed the
  parse layer and killed the gate mid-run inside ThreadPoolExecutor.
"""

import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aictl.mcp_server as mcp_server
from aictl.core.state import StateStore
from aictl.daemon import aiosd, proxy
from aictl.runtime import adapters


class TestMCPRequestShape(unittest.TestCase):
    def test_non_object_request_is_invalid_request_error(self):
        for payload in ([1, 2, 3], 42, "hello", None, True):
            resp = mcp_server.handle_request(payload)
            self.assertIsNotNone(resp)
            self.assertEqual(resp["error"]["code"], -32600, payload)

    def test_non_object_params_is_invalid_params_error(self):
        for params in ([1, 2], "x", 7):
            resp = mcp_server.handle_request(
                {"jsonrpc": "2.0", "id": 9, "method": "initialize",
                 "params": params})
            self.assertEqual(resp["error"]["code"], -32602, params)
            self.assertEqual(resp["id"], 9)

    def test_null_params_behaves_like_no_params(self):
        resp = mcp_server.handle_request(
            {"jsonrpc": "2.0", "id": 3, "method": "initialize",
             "params": None})
        self.assertIn("result", resp)

    def test_stdio_loop_survives_bad_lines(self):
        lines = io.StringIO(
            "[1,2,3]\n"
            '{"jsonrpc": "2.0", "id": 1, "method": "ping"}\n'
            '{"jsonrpc": "2.0", "id": 2, "method": "initialize",'
            ' "params": [1]}\n'
            '{"jsonrpc": "2.0", "id": 3, "method": "ping"}\n'
        )
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", lines), \
                mock.patch.object(sys, "stdout", out):
            mcp_server.main()  # must return, not raise
        responses = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(len(responses), 4)
        self.assertEqual(responses[0]["error"]["code"], -32600)
        self.assertEqual(responses[1]["id"], 1)
        self.assertIn("result", responses[1])
        self.assertEqual(responses[2]["error"]["code"], -32602)
        self.assertEqual(responses[3]["id"], 3)
        self.assertIn("result", responses[3])


def _serve(handler_cls):
    handler_cls.store = StateStore(tempfile.mkdtemp())
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1]


def _post(port, path, body):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=body, method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class TestDaemonBodyShape(unittest.TestCase):
    def test_proxy_bad_bodies_get_400(self):
        server, port = _serve(proxy.ProxyHandler)
        try:
            for body in (b"{not json", b"[1,2]", b"null", b"42"):
                status, payload = _post(port, "/v1/chat/completions", body)
                self.assertEqual(status, 400, body)
                self.assertIn(b"error", payload)
        finally:
            server.shutdown()

    def test_aiosd_bad_bodies_get_400(self):
        server, port = _serve(aiosd.AIOSHandler)
        try:
            for body in (b"{not json", b"[1,2]", b"null", b"42"):
                status, payload = _post(port, "/v1/broker/route", body)
                self.assertEqual(status, 400, body)
                self.assertIn(b"error", payload)
        finally:
            server.shutdown()


_WRONG_SHAPE_BODIES = {
    "/health": (200, "{}"),
    "/v1/models": (200, '["not-a-dict"]'),
    "/version": (200, '["not-a-dict"]'),
    "/api/tags": (200, '{"models": ["x"]}'),
    "/api/version": (200, '["x"]'),
    "/props": (200, '["x"]'),
}


def _fake_get(url, *args, **kwargs):
    for suffix, resp in _WRONG_SHAPE_BODIES.items():
        if url.endswith(suffix):
            return resp
    return (200, "{}")


class TestAdapterResponseShape(unittest.TestCase):
    def test_health_survives_wrong_shape_responses(self):
        names = ["VLLMAdapter", "OllamaAdapter", "SGLangAdapter",
                 "LMDeployAdapter", "TensorRTLLMAdapter", "LMStudioAdapter"]
        with mock.patch.object(adapters, "_http_get", _fake_get):
            for name in names:
                adapter = getattr(adapters, name)("http://127.0.0.1:9")
                health = adapter.health()  # must not raise
                self.assertEqual(health.models, [], name)
                self.assertEqual(health.version, "", name)

    def test_discover_engines_survives_wrong_shape_responses(self):
        endpoints = {"vllm": "http://x", "ollama": "http://x",
                     "sglang": "http://x", "lmdeploy": "http://x",
                     "tensorrt_llm": "http://x", "lm_studio": "http://x"}
        with mock.patch.object(adapters, "_http_get", _fake_get):
            results = adapters.discover_engines(endpoints)
        self.assertEqual(len(results), len(endpoints))


class TestCliStateDirScan(unittest.TestCase):
    """The argv pre-scan in aictl.__main__ must not invent a state dir."""

    def _run_main(self, argv, cwd):
        import aictl.__main__ as main_mod
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.dict(os.environ, {}, clear=False):
            old = os.getcwd()
            os.chdir(cwd)
            try:
                return main_mod.main()
            finally:
                os.chdir(old)

    def test_dangling_state_dir_is_a_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit) as cm:
                self._run_main(["aictl", "status", "--state-dir"], tmp)
            self.assertEqual(cm.exception.code, 2)

    def test_leading_dangling_state_dir_is_a_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit) as cm:
                self._run_main(["aictl", "--state-dir"], tmp)
            self.assertEqual(cm.exception.code, 2)

    def test_flag_is_not_consumed_as_state_dir_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit) as cm:
                self._run_main(["aictl", "status", "--state-dir", "--json"],
                               tmp)
            self.assertEqual(cm.exception.code, 2)
            # The pre-fix scan created a directory literally named --json
            # and wrote perf.jsonl into it.
            self.assertFalse((Path(tmp) / "--json").exists())

    def test_explicit_state_dir_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc = self._run_main(
                ["aictl", "status", "--state-dir", str(Path(tmp) / "state")],
                tmp)
            self.assertEqual(rc, 0)


class TestCliFloatShapes(unittest.TestCase):
    """Non-finite floats and negative gate workers die at parse time."""

    @classmethod
    def setUpClass(cls):
        from aictl.__main__ import build_parser
        cls.parser = build_parser()

    def _rejected(self, argv):
        with self.assertRaises(SystemExit) as cm:
            self.parser.parse_args(argv)
        self.assertEqual(cm.exception.code, 2, argv)

    def test_budget_cap_rejects_non_finite(self):
        for bad in ("inf", "-inf", "nan", "1e999"):
            self._rejected(["cost", "budget", "--monthly-max", bad])

    def test_hours_rejects_non_finite(self):
        self._rejected(["cost", "estimate", "--hours", "nan"])
        self._rejected(["cost", "compare", "--hours", "inf"])

    def test_gate_jobs_rejects_negative(self):
        self._rejected(["gate", "--jobs", "-1"])

    def test_finite_values_still_parse(self):
        ns = self.parser.parse_args(
            ["cost", "budget", "--monthly-max", "100000"])
        self.assertEqual(ns.monthly_max, 100000.0)
        ns = self.parser.parse_args(["gate", "--jobs", "0"])
        self.assertEqual(ns.jobs, 0)


if __name__ == "__main__":
    unittest.main()
