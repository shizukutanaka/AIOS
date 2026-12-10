"""Pass 238: MCP numeric arguments the pass-141 boundary missed.

Pass 141 introduced `_int_arg`/`_float_arg` for max_results / gpu_count /
model_size_b / period_days, but the same family of holes remained on the
paths that bypass those helpers or swallow the consumer's verdict:

1. `_int_arg` let `OverflowError` escape: a JSON number like 1e999 parses
   to float inf, and `int(inf)` raises OverflowError — surfaced as the raw
   "cannot convert float infinity to integer", naming no key. In
   `session/create`, `int(params["ttlSeconds"])` had the same hole and the
   OverflowError escaped `handle_request` entirely, so the stdio loop
   answered -32603 with the request id lost instead of -32602.
2. `_float_arg` returned NaN/inf verbatim ("nan", "inf", 1e999 all pass
   float()). The CLI parse layer's `finite_float` type makes finiteness
   the boundary's business; the MCP boundary now matches it.
3. `aictl_rag_ask` read `k` with a bare `args.get`, so k="5" reached
   rag.search()'s `k <= 0` guard and died with the exact cryptic TypeError
   pass 141 was created to eliminate, k=True silently meant 1 result, and
   k=2.5 / k=nan travelled deep into retrieval before failing.
4. `aictl_tco` read `carbon_intensity` raw (a numeric string died inside
   the consumer with "must be real number, not str") and — worse — dropped
   run_summary's exit code: when the consumer rejected period_days < 1 or
   a non-finite intensity, the tool returned an empty *successful* result.
5. One malformed numeric assertion value in one aictl_eval case
   (max_length: "abc", latency_ms: inf) raised out of _check_assertion and
   killed the whole tool call, losing every other case. A malformed
   assertion is now a failed assertion for that case only, and a
   cost_usd threshold of inf/nan — which float() accepts without raising —
   is rejected instead of silently passing/failing every cost.
"""

from __future__ import annotations

import json
import unittest


class TestIntArgOverflow(unittest.TestCase):
    def test_int_arg_rejects_infinity_with_key_name(self):
        from aictl.mcp_server import _int_arg
        for bad in (float("inf"), float("-inf")):
            with self.assertRaises(ValueError) as cm:
                _int_arg({"n": bad}, "n", 5)
            self.assertIn("n", str(cm.exception))

    def test_session_create_infinite_ttl_is_invalid_params(self):
        from aictl.mcp_server import handle_request
        res = handle_request({"jsonrpc": "2.0", "id": 7,
                              "method": "session/create",
                              "params": {"ttlSeconds": float("inf")}})
        self.assertEqual(res["id"], 7)
        self.assertEqual(res["error"]["code"], -32602)


class TestFloatArgFinite(unittest.TestCase):
    def test_float_arg_rejects_non_finite(self):
        from aictl.mcp_server import _float_arg
        for bad in ("nan", "inf", "-inf", float("inf"), float("nan")):
            with self.assertRaises(ValueError, msg=f"value={bad!r}"):
                _float_arg({"x": bad}, "x", None)

    def test_float_arg_still_accepts_numbers_and_strings(self):
        from aictl.mcp_server import _float_arg
        self.assertEqual(_float_arg({"x": "7.5"}, "x", None), 7.5)
        self.assertEqual(_float_arg({"x": -5}, "x", None), -5.0)
        self.assertIsNone(_float_arg({}, "x", None))


class TestRagAskK(unittest.TestCase):
    def test_k_string_coerced_and_bool_rejected(self):
        from aictl.mcp_server import _int_arg
        # The tool now routes k through the same helper as every other
        # numeric argument (direct behavioural checks live in the helper
        # tests of pass 141); here we pin the wiring by capturing what
        # answer() receives.
        import aictl.core.rag as rag
        captured = {}
        orig_answer, orig_store = rag.answer, rag.RagStore

        class FakeStore:
            def stats(self):
                return {"embedded": 1}

        def fake_answer(q, store, k=5, **kw):
            captured["k"] = k
            return ("ans", [])

        rag.answer, rag.RagStore = fake_answer, FakeStore
        try:
            from aictl.mcp_server import handle_tool
            res = handle_tool("aictl_rag_ask", {"question": "q", "k": "5"})
            self.assertNotEqual(res.get("isError"), True)
            self.assertEqual(captured["k"], 5)
            res = handle_tool("aictl_rag_ask", {"question": "q", "k": True})
            self.assertTrue(res.get("isError"))
            self.assertIn("k", res["content"][0]["text"])
            res = handle_tool("aictl_rag_ask", {"question": "q", "k": "abc"})
            self.assertTrue(res.get("isError"))
        finally:
            rag.answer, rag.RagStore = orig_answer, orig_store


class TestTcoSurfacesRejection(unittest.TestCase):
    def test_period_days_below_one_is_tool_error(self):
        from aictl.mcp_server import handle_tool
        for bad in (0, -5):
            res = handle_tool("aictl_tco", {"period_days": bad})
            self.assertTrue(res.get("isError"), msg=f"period_days={bad}")
            self.assertIn("period-days", res["content"][0]["text"])

    def test_carbon_intensity_string_number_accepted(self):
        from aictl.mcp_server import handle_tool
        res = handle_tool("aictl_tco", {"carbon_intensity": "460"})
        self.assertNotEqual(res.get("isError"), True)
        self.assertIn("True Cost of Ownership", res["content"][0]["text"])

    def test_carbon_intensity_non_finite_is_clean_error(self):
        from aictl.mcp_server import handle_tool
        for bad in (float("nan"), float("inf"), "abc"):
            res = handle_tool("aictl_tco", {"carbon_intensity": bad})
            self.assertTrue(res.get("isError"), msg=f"ci={bad!r}")
            self.assertIn("carbon_intensity", res["content"][0]["text"])


class TestEvalMalformedAssertion(unittest.TestCase):
    def test_one_bad_assertion_does_not_kill_the_run(self):
        from aictl.cmd.eval import _run_case
        case = {"id": "bad", "prompt": "hi",
                "assertions": [{"type": "max_length", "value": "abc"},
                               {"type": "latency_ms", "value": float("inf")}]}
        result = _run_case(case, "auto")
        self.assertFalse(result["passed"])
        reasons = [a["reason"] for a in result["assertions"]]
        self.assertTrue(all("malformed" in r for r in reasons), msg=reasons)

    def test_cost_usd_non_finite_threshold_rejected(self):
        from aictl.cmd.eval import _check_assertion
        for bad in (float("inf"), float("nan"), "inf"):
            passed, reason = _check_assertion(
                {"type": "cost_usd", "value": bad},
                output="", latency_ms=0, cost_usd=0.0)
            self.assertFalse(passed, msg=f"value={bad!r}")
            self.assertIn("finite", reason)

    def test_eval_tool_survives_malformed_case(self):
        from aictl.mcp_server import handle_tool
        cases = [
            {"id": "good", "prompt": "hi",
             "assertions": [{"type": "max_length", "value": 100000}]},
            {"id": "bad", "prompt": "hi",
             "assertions": [{"type": "max_length", "value": "abc"}]},
        ]
        res = handle_tool("aictl_eval", {"cases": cases, "model": "auto"})
        self.assertNotEqual(res.get("isError"), True)
        self.assertIn("bad", res["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
