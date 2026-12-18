"""Regression tests for the 6 spec-decision items:
  1. Tenant audit_level runtime enforcement
  2. Opt-in FairQueue (least-service-first bounded queue + timeout + release)
  3. Opt-in Partial KV cache reuse (chunk fingerprinting, reordering, router scoring)
  4. Optional MCP session persistence (JSON-RPC session/* + tools/call history)
  5. Unified cost-reduction metrics (core, Prometheus, CLI tco savings, aiosd /v1/metering)
  6. Localhost-only Web UI dashboard in aiosd (GET /, GET /ui, 403 non-loopback)
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch


class TestAuditLevelEnforcement(unittest.TestCase):
    """Verify tenant audit_level (minimal / standard / detailed) filters audit records."""

    def test_get_tenant_audit_level(self) -> None:
        from aictl.core.tenant import get_tenant_audit_level
        self.assertEqual(get_tenant_audit_level(None), "standard")
        self.assertEqual(get_tenant_audit_level({"tenant_class": "regulated"}), "detailed")
        self.assertEqual(get_tenant_audit_level({"tenant_class": "standard"}), "standard")
        self.assertEqual(get_tenant_audit_level({"tenant_class": "dev"}), "minimal")
        self.assertEqual(get_tenant_audit_level({"tenant_class": "unknown"}), "standard")

    def test_should_audit_event_matrix(self) -> None:
        from aictl.core.tenant import should_audit_event
        # detailed audits everything
        self.assertTrue(should_audit_event("detailed", "proxy.request", "success"))
        self.assertTrue(should_audit_event("detailed", "proxy.completion", "success"))
        # standard audits proxy.request & security events, skips verbose proxy.completion
        self.assertTrue(should_audit_event("standard", "proxy.request", "success"))
        self.assertFalse(should_audit_event("standard", "proxy.completion", "success"))
        self.assertTrue(should_audit_event("standard", "guard.block", "denied"))
        # minimal suppresses routine success events, keeps security/failures
        self.assertFalse(should_audit_event("minimal", "proxy.request", "success"))
        self.assertFalse(should_audit_event("minimal", "proxy.completion", "success"))
        self.assertTrue(should_audit_event("minimal", "trust.blocked", "denied"))
        self.assertTrue(should_audit_event("minimal", "guard.blocked", "denied"))
        self.assertTrue(should_audit_event("minimal", "fairshare.deferred", "denied"))
        self.assertTrue(should_audit_event("minimal", "proxy.request", "failure"))

    def test_tenant_classes_enforcement_lists_audit_level_as_proxy_enforced(self) -> None:
        from aictl.cmd.tenant import _GENERATION_ONLY_FIELDS, _PROXY_ENFORCED_FIELDS
        self.assertIn("audit_level", _PROXY_ENFORCED_FIELDS)
        self.assertNotIn("audit_level", _GENERATION_ONLY_FIELDS)


class TestFairQueue(unittest.TestCase):
    """Verify opt-in FairQueue concurrency limiting, ordering, timeout, and release."""

    def test_acquire_and_release_basic(self) -> None:
        from aictl.core.fair_scheduler import FairQueue
        q = FairQueue(max_concurrent=2, max_depth=4)
        t1 = q.acquire("alice", service=10.0, timeout=1.0)
        t2 = q.acquire("bob", service=20.0, timeout=1.0)
        self.assertTrue(t1.admitted)
        self.assertTrue(t2.admitted)
        self.assertEqual(q.stats()["active"], 2)
        q.release(t1)
        q.release(t2)
        self.assertEqual(q.stats()["active"], 0)

    def test_least_service_first_ordering(self) -> None:
        from aictl.core.fair_scheduler import FairQueue
        q = FairQueue(max_concurrent=1, max_depth=8)
        holder = q.acquire("holder", service=0.0, timeout=2.0)
        self.assertTrue(holder.admitted)

        order: list[str] = []
        ready = threading.Barrier(3)

        def waiter(name: str, svc: float) -> None:
            ready.wait()
            ticket = q.acquire(name, service=svc, timeout=2.0)
            if ticket.admitted:
                order.append(name)
                time.sleep(0.02)
                q.release(ticket)

        t_heavy = threading.Thread(target=waiter, args=("heavy", 1000.0))
        t_light = threading.Thread(target=waiter, args=("light", 10.0))
        t_heavy.start()
        t_light.start()
        ready.wait()
        time.sleep(0.05)  # allow both waiters to enqueue
        q.release(holder)
        t_heavy.join(timeout=3.0)
        t_light.join(timeout=3.0)
        self.assertEqual(order, ["light", "heavy"])

    def test_queue_full_and_timeout(self) -> None:
        from aictl.core.fair_scheduler import FairQueue
        q = FairQueue(max_concurrent=1, max_depth=1)
        holder = q.acquire("holder", service=0.0, timeout=1.0)
        self.assertTrue(holder.admitted)

        res1: list[tuple[bool, str]] = []

        def w1() -> None:
            t = q.acquire("w1", service=1.0, timeout=0.5)
            res1.append((t.admitted, t.reason))
            if t.admitted:
                q.release(t)

        th = threading.Thread(target=w1)
        th.start()
        # Wait until w1 is actually queued instead of assuming a fixed sleep
        # is enough; under CPU load the thread may not have run yet, which
        # made this test fail intermittently with a "timeout" reason for w2.
        for _ in range(200):
            if q.stats()["waiting"] == 1:
                break
            time.sleep(0.0005)
        self.assertEqual(q.stats()["waiting"], 1)
        # While w1 is queued, queue depth is 1 == max_depth -> w2 rejected immediately
        t2 = q.acquire("w2", service=2.0, timeout=0.05)
        self.assertFalse(t2.admitted)
        self.assertIn("full", t2.reason)
        th.join(timeout=1.0)
        self.assertEqual(len(res1), 1)
        self.assertFalse(res1[0][0])
        self.assertIn("timeout", res1[0][1])
        q.release(holder)

    def test_expired_waiter_is_not_admitted_when_slot_opens(self) -> None:
        from aictl.core.fair_scheduler import FairQueue
        now = [1000.0]
        results = []

        with patch("time.monotonic", lambda: now[0]):
            q = FairQueue(max_concurrent=1, max_depth=1)
            holder = q.acquire("holder", service=0.0, timeout=1.0)
            self.assertTrue(holder.admitted)

            def waiter() -> None:
                ticket = q.acquire("waiter", service=1.0, timeout=0.05)
                results.append(ticket)
                if ticket.admitted:
                    q.release(ticket)

            th = threading.Thread(target=waiter)
            th.start()
            for _ in range(200):
                if q.stats()["waiting"] == 1:
                    break
                time.sleep(0.0005)
            self.assertEqual(q.stats()["waiting"], 1)

            now[0] += 0.05
            q.release(holder)
            th.join(timeout=1.0)

        self.assertFalse(th.is_alive())
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].admitted)
        self.assertIn("timeout", results[0].reason)

    def test_config_defaults_and_validation(self) -> None:
        from aictl.core.config import Config
        cfg = Config()
        self.assertFalse(cfg.fair_share_queue_enabled)
        self.assertEqual(cfg.fair_share_queue_max_depth, 32)
        self.assertEqual(cfg.fair_share_queue_timeout_seconds, 10.0)
        self.assertEqual(cfg.fair_share_max_concurrent, 8)
        self.assertFalse(cfg.partial_kv_reuse_enabled)


class TestPartialKVCache(unittest.TestCase):
    """Verify chunk-level partial KV cache reuse, reordering, and stats."""

    def test_cold_and_warm_reuse(self) -> None:
        from aictl.runtime.partial_kv import PartialKVCache
        cache = PartialKVCache(ttl_seconds=60, capacity=100)
        c1 = "Chunk A: detailed architecture specification for AIOS runtime."
        c2 = "Chunk B: tenant isolation and audit logging guarantees."
        c3 = "Chunk C: new document chunk not previously cached."

        # Cold: zero hits
        m0 = cache.score_endpoint("http://vllm:8000", [c1, c2], model="llama3")
        self.assertEqual(m0.warm_chunks, 0)
        self.assertEqual(m0.reuse_ratio, 0.0)

        # Warm c1 and c2
        cache.record_chunks("http://vllm:8000", [c1, c2], model="llama3")
        m1 = cache.score_endpoint("http://vllm:8000", [c1, c3, c2], model="llama3")
        self.assertEqual(m1.warm_chunks, 2)
        self.assertGreater(m1.reusable_tokens, 0)
        self.assertGreater(m1.reuse_ratio, 0.5)

    def test_reorder_for_reuse_places_warm_chunks_first(self) -> None:
        from aictl.runtime.partial_kv import PartialKVCache
        cache = PartialKVCache()
        c_warm = "Warm chunk: previously retrieved context block."
        c_cold = "Cold chunk: brand new context block."
        cache.record_chunks("local", [c_warm])
        ordered, warm_count = cache.reorder_for_reuse([c_cold, c_warm])
        self.assertEqual(warm_count, 1)
        self.assertEqual(ordered[0], c_warm)
        self.assertEqual(ordered[1], c_cold)

    def test_save_and_load_stats(self) -> None:
        from aictl.runtime.partial_kv import PartialKVCache, load_partial_kv_stats
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            cache = PartialKVCache()
            chunk = "Repeated RAG context chunk with enough tokens to count."
            cache.record_chunks("ep1", [chunk])
            cache.best_endpoint(["ep1"], [chunk], count=True)
            cache.save_stats(td)
            loaded = load_partial_kv_stats(td)
            self.assertEqual(loaded["lookups"], 1)
            self.assertEqual(loaded["hits"], 1)
            self.assertGreater(loaded["reused_tokens"], 0)


class TestMCPSessionPersistence(unittest.TestCase):
    """Verify optional MCP session lifecycle and stateless default."""

    def test_stateless_initialize_creates_no_session_file(self) -> None:
        from aictl.mcp_server import handle_request
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"AIOS_STATE_DIR": tmp}):
                resp = handle_request({
                    "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {},
                })
                assert resp is not None
                self.assertNotIn("sessionId", resp["result"])
                self.assertFalse((Path(tmp) / "mcp_sessions").exists())

    def test_session_create_set_get_resume_history_close(self) -> None:
        from aictl.mcp_server import handle_request
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"AIOS_STATE_DIR": tmp}):
                created = handle_request({
                    "jsonrpc": "2.0", "id": 1, "method": "session/create",
                    "params": {"context": {"step": 1}},
                })
                assert created is not None
                sid = created["result"]["sessionId"]
                self.assertTrue(sid.startswith("mcp-"))

                # Set & get context
                handle_request({
                    "jsonrpc": "2.0", "id": 2, "method": "session/set",
                    "params": {"sessionId": sid, "key": "model", "value": "llama3"},
                })
                got = handle_request({
                    "jsonrpc": "2.0", "id": 3, "method": "session/get",
                    "params": {"sessionId": sid, "key": "model"},
                })
                assert got is not None
                self.assertEqual(got["result"]["value"], "llama3")

                # Tool call with _meta.sessionId records history
                handle_request({
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {
                        "name": "aios_list_recipes",
                        "arguments": {},
                        "_meta": {"sessionId": sid},
                    },
                })
                resumed = handle_request({
                    "jsonrpc": "2.0", "id": 5, "method": "session/resume",
                    "params": {"sessionId": sid},
                })
                assert resumed is not None
                self.assertEqual(resumed["result"]["context"]["step"], 1)
                self.assertEqual(len(resumed["result"]["history"]), 1)
                self.assertEqual(resumed["result"]["history"][0]["tool"], "aios_list_recipes")

                # List & close
                listed = handle_request({
                    "jsonrpc": "2.0", "id": 6, "method": "session/list", "params": {},
                })
                assert listed is not None
                self.assertEqual(listed["result"]["count"], 1)

                closed = handle_request({
                    "jsonrpc": "2.0", "id": 7, "method": "session/close",
                    "params": {"sessionId": sid},
                })
                assert closed is not None
                self.assertTrue(closed["result"]["closed"])

                # Resume after close returns error -32001
                missing = handle_request({
                    "jsonrpc": "2.0", "id": 8, "method": "session/resume",
                    "params": {"sessionId": sid},
                })
                assert missing is not None
                self.assertEqual(missing["error"]["code"], -32001)

    def test_invalid_session_id_rejected(self) -> None:
        from aictl.core.mcp_session import validate_session_id
        with self.assertRaises(ValueError):
            validate_session_id("../etc/passwd")
        with self.assertRaises(ValueError):
            validate_session_id("")


class TestUnifiedCostReductionMetrics(unittest.TestCase):
    """Verify unified cost-reduction aggregation, Prometheus export, and CLI."""

    def test_empty_state_returns_zeros(self) -> None:
        from aictl.core.cost_metrics import compute_cost_reduction
        with tempfile.TemporaryDirectory() as tmp:
            cr = compute_cost_reduction(Path(tmp))
            self.assertEqual(cr.total_cost_saved_usd, 0.0)
            self.assertEqual(cr.cost_reduction_pct, 0.0)

    def test_mixed_sources_aggregation(self) -> None:
        from aictl.core.cost_metrics import compute_cost_reduction
        from aictl.core.metering import TokenMeter
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            # Partial KV stats
            (td / "partial_kv_stats.json").write_text(json.dumps({
                "reused_tokens": 1_000_000,
            }))
            # Cascade stats: 10 runs, 2 escalations -> 8 avoided
            (td / "cascade_stats.json").write_text(json.dumps({
                "total_runs": 10, "escalations": 2,
            }))
            # Metered local usage
            TokenMeter(td).record("team-a", "llama3", prompt_tokens=100_000, completion_tokens=50_000)

            cr = compute_cost_reduction(td)
            self.assertGreater(cr.partial_kv_saved_usd, 0.0)
            self.assertEqual(cr.cascade_avoided_escalations, 8)
            self.assertGreater(cr.cascade_saved_usd, 0.0)
            self.assertGreater(cr.local_vs_cloud_saved_usd, 0.0)
            self.assertGreater(cr.cost_reduction_pct, 0.0)
            d = cr.to_dict()
            self.assertIn("levers", d)
            self.assertEqual(set(d["levers"].keys()), {
                "semantic_cache", "partial_kv_reuse", "cascade_routing", "local_vs_cloud",
            })

    def test_prometheus_emits_cost_reduction_metrics(self) -> None:
        from aictl.core.state import StateStore
        from aictl.metrics.prometheus import generate_metrics_text
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"AIOS_STATE_DIR": tmp}):
                text = generate_metrics_text(StateStore(Path(tmp)))
                self.assertIn("aios_cost_saved_usd_total", text)
                self.assertIn("aios_cost_reduction_ratio", text)
                self.assertIn("aios_partial_kv_reused_tokens_total", text)
                self.assertIn('aios_cost_saved_by_lever_usd_total{lever="partial_kv_reuse"}', text)


class TestWebUI(unittest.TestCase):
    """Verify zero-dependency localhost Web UI HTML and aiosd routing."""

    def test_render_dashboard_html_is_self_contained(self) -> None:
        from aictl.daemon.webui import render_dashboard_html
        html = render_dashboard_html("1.7.0")
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("AIOS Local Inference Dashboard", html)
        self.assertIn("/v1/health", html)
        self.assertIn("/v1/metering", html)
        self.assertIn("audit.entries.slice(0, 10)", html)
        self.assertIn("e.reachable", html)
        self.assertIn("slo.slo", html)
        # Zero external CDN references (only SVG XML namespace in inline data URI)
        self.assertNotIn("https://", html)
        self.assertNotIn("http://cdn", html)

    def test_aiosd_serves_webui_on_localhost_and_blocks_remote(self) -> None:
        import io
        from aictl.daemon.aiosd import AIOSHandler

        def make_handler(path: str, client_ip: str) -> tuple[int, dict[str, str], bytes]:
            status_holder: list[int] = []
            headers: dict[str, str] = {}
            out = io.BytesIO()

            h = AIOSHandler.__new__(AIOSHandler)
            h.path = path
            h.client_address = (client_ip, 54321)
            h.wfile = out
            h.send_response = lambda code, msg=None: status_holder.append(code)  # type: ignore[method-assign]
            h.send_header = lambda k, v: headers.__setitem__(k, v)  # type: ignore[method-assign]
            h.end_headers = lambda: None  # type: ignore[method-assign]
            h.do_GET()
            return status_holder[0], headers, out.getvalue()

        code, hdrs, body = make_handler("/", "127.0.0.1")
        self.assertEqual(code, 200)
        self.assertIn("text/html", hdrs.get("Content-Type", ""))
        self.assertIn("Content-Security-Policy", hdrs)
        self.assertIn(b"AIOS Local Inference Dashboard", body)

        code_ui, _, _ = make_handler("/ui", "::1")
        self.assertEqual(code_ui, 200)

        code_remote, _, body_remote = make_handler("/ui", "203.0.113.10")
        self.assertEqual(code_remote, 403)
        self.assertIn(b"localhost", body_remote)


if __name__ == "__main__":
    unittest.main()
