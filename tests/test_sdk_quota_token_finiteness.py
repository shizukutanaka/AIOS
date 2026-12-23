"""Regression tests for non-finite token counts entering SDK quota accounting."""

import json
import math
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


class _CompletionHandler(BaseHTTPRequestHandler):
    payload = b"{}"

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.payload)))
        self.end_headers()
        self.wfile.write(self.payload)

    def log_message(self, *args):
        pass


def _start_completion_server(total_tokens_literal: str) -> HTTPServer:
    payload = (
        '{"choices":[{"message":{"content":"{\\"ok\\":true}"}}],'
        '"usage":{"total_tokens":' + total_tokens_literal + '}}'
    ).encode("utf-8")
    handler = type("PayloadHandler", (_CompletionHandler,), {"payload": payload})
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.01), daemon=True,
    )
    thread.start()
    return server


def _seed_quota(state_dir: str) -> None:
    Path(state_dir, "quotas.json").write_text(json.dumps({
        "teams": {
            "eng": {
                "tokens_per_month": 1_000_000,
                "priority": "normal",
                "used_tokens": 0,
            },
        },
    }), encoding="utf-8")


class TestUpstreamTokenFiniteness(unittest.TestCase):
    def tearDown(self):
        from aictl.sdk import _AmbientContext
        _AmbientContext.reset_for_testing()

    def _run_public_entry(self, method: str, total_tokens_literal: str):
        from aictl.sdk import _AmbientContext

        server = _start_completion_server(total_tokens_literal)
        try:
            with tempfile.TemporaryDirectory() as td:
                _seed_quota(td)
                env = {
                    "AIOS_STATE_DIR": td,
                    "AICTL_TEAM": "eng",
                    "AICTL_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
                    "AICTL_MODEL": "probe-model",
                }
                with patch.dict(os.environ, env):
                    _AmbientContext.reset_for_testing()
                    import aictl
                    try:
                        if method == "ask":
                            result = aictl.ai.ask("quota token probe", private=True)
                        elif method == "chat":
                            result = aictl.ai.chat(
                                [{"role": "user", "content": "quota token probe"}],
                                private=True,
                            )
                        else:
                            result = aictl.ai.structured(
                                "quota token probe", {"type": "object"}, private=True,
                            )
                        error = None
                    except Exception as exc:
                        result = None
                        error = exc
                    usage = dict(_AmbientContext()._usage)
                    raw = Path(td, "quotas.json").read_text(encoding="utf-8")
                    return result, error, usage, raw
        finally:
            server.shutdown()
            server.server_close()

    def _assert_nonfinite_upstream_rejected(self, method: str):
        for literal in ("1e999", "Infinity", "NaN", "-Infinity"):
            with self.subTest(method=method, literal=literal):
                result, error, usage, raw = self._run_public_entry(method, literal)
                self.assertIsNone(result)
                self.assertIsInstance(error, RuntimeError)
                self.assertIn("total_tokens", str(error))
                self.assertEqual(usage["tokens"], 0)
                saved = json.loads(raw)
                self.assertEqual(saved["teams"]["eng"]["used_tokens"], 0)
                self.assertNotIn("Infinity", raw)
                self.assertNotIn("NaN", raw)

    def test_ask_rejects_nonfinite_upstream_total_tokens(self):
        self._assert_nonfinite_upstream_rejected("ask")

    def test_chat_rejects_nonfinite_upstream_total_tokens(self):
        self._assert_nonfinite_upstream_rejected("chat")

    def test_structured_rejects_nonfinite_upstream_total_tokens(self):
        self._assert_nonfinite_upstream_rejected("structured")


class TestInternalTokenFiniteness(unittest.TestCase):
    def test_note_usage_rejects_nonfinite_tokens_before_aggregating(self):
        from aictl.sdk import _AmbientContext

        for value in (math.inf, math.nan, -math.inf):
            with self.subTest(value=value):
                ctx = _AmbientContext.__new__(_AmbientContext)
                ctx._init()
                with self.assertRaises(ValueError):
                    ctx.note_usage(value)
                self.assertEqual(ctx._usage["calls"], 0)
                self.assertEqual(ctx._usage["tokens"], 0)

    def test_update_team_quota_does_not_persist_nonfinite_tokens(self):
        from aictl.sdk import _update_team_quota

        for value in (math.inf, math.nan, -math.inf):
            with self.subTest(value=value):
                with tempfile.TemporaryDirectory() as td:
                    _seed_quota(td)
                    env = {"AIOS_STATE_DIR": td, "AICTL_TEAM": "eng"}
                    with patch.dict(os.environ, env):
                        _update_team_quota(value)
                    raw = Path(td, "quotas.json").read_text(encoding="utf-8")
                    saved = json.loads(raw)
                    self.assertEqual(saved["teams"]["eng"]["used_tokens"], 0)
                    self.assertNotIn("Infinity", raw)
                    self.assertNotIn("NaN", raw)

    def test_finite_negative_tokens_keep_existing_note_usage_semantics(self):
        from aictl.sdk import _AmbientContext

        ctx = _AmbientContext.__new__(_AmbientContext)
        ctx._init()
        ctx.note_usage(-5)
        self.assertEqual(ctx._usage["calls"], 1)
        self.assertEqual(ctx._usage["tokens"], -5)


if __name__ == "__main__":
    unittest.main()
