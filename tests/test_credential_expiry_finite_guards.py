"""Regression tests: non-finite persisted expiry evidence must fail closed.

Python's json module accepts NaN/Infinity literals. A NaN expiry timestamp
satisfies none of the expiry comparisons, so one malformed stored value makes
an expire-able credential/session behave as if it never expired.
"""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.support import IsolatedStateTestCase


class TestAPIKeyExpiryFiniteGuard(IsolatedStateTestCase):
    def test_nan_expires_at_does_not_reopen_expiry_guard(self):
        from aictl.core.apikeys import KeyManager

        manager = KeyManager(self.state_dir)
        raw, key = manager.generate_key("expiring", expires_days=1)
        path = self.state_dir / "api_keys.json"
        stored = json.loads(path.read_text())
        stored[key.key_id]["expires_at"] = float("nan")
        path.write_text(json.dumps(stored))

        valid, reason, loaded = manager.validate(raw)
        self.assertFalse(valid)
        self.assertIn("Key", reason)
        self.assertIsNone(loaded)

    def test_valid_unexpired_key_still_validates(self):
        from aictl.core.apikeys import KeyManager

        manager = KeyManager(self.state_dir)
        raw, key = manager.generate_key("valid", expires_days=1)
        valid, reason, loaded = manager.validate(raw)
        self.assertTrue(valid)
        self.assertEqual(reason, "Valid")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.key_id, key.key_id)

    def test_huge_integer_usage_counter_still_loads(self):
        from aictl.core.apikeys import KeyManager

        manager = KeyManager(self.state_dir)
        raw, key = manager.generate_key("large-counter", expires_days=1)
        path = self.state_dir / "api_keys.json"
        stored = json.loads(path.read_text())
        stored[key.key_id]["total_tokens"] = 10 ** 1000
        path.write_text(json.dumps(stored))

        valid, _, loaded = manager.validate(raw)
        self.assertTrue(valid)
        self.assertIsNotNone(loaded)


class TestMCPSessionExpiryFiniteGuard(IsolatedStateTestCase):
    def test_nan_updated_at_does_not_make_session_immortal(self):
        from aictl.core.mcp_session import MCPSessionStore

        store = MCPSessionStore(self.state_dir)
        session = store.create(session_id="finite-test", ttl_seconds=1)
        path = self.state_dir / "mcp_sessions" / f"{session.session_id}.json"
        stored = json.loads(path.read_text())
        stored["updated_at"] = float("nan")
        path.write_text(json.dumps(stored))

        self.assertIsNone(store.load(session.session_id))

    def test_numeric_strings_do_not_change_persisted_session_types(self):
        from aictl.core.mcp_session import MCPSessionStore

        store = MCPSessionStore(self.state_dir)
        session = store.create(session_id="typed-test", ttl_seconds=60)
        path = self.state_dir / "mcp_sessions" / f"{session.session_id}.json"
        stored = json.loads(path.read_text())
        stored["updated_at"] = str(time.time())
        stored["ttl_seconds"] = "60"
        path.write_text(json.dumps(stored))

        self.assertIsNone(store.load(session.session_id))

    def test_zero_timestamps_are_not_rewritten_to_now(self):
        from aictl.core.mcp_session import MCPSessionStore

        store = MCPSessionStore(self.state_dir)
        session = store.create(session_id="zero-test", ttl_seconds=1)
        path = self.state_dir / "mcp_sessions" / f"{session.session_id}.json"
        stored = json.loads(path.read_text())
        stored["created_at"] = 0
        stored["updated_at"] = 0
        path.write_text(json.dumps(stored))

        self.assertIsNone(store.load(session.session_id))

    def test_zero_ttl_does_not_reopen_expiry_guard(self):
        from aictl.core.mcp_session import MCPSessionStore

        store = MCPSessionStore(self.state_dir)
        session = store.create(session_id="ttl-zero-test", ttl_seconds=1)
        path = self.state_dir / "mcp_sessions" / f"{session.session_id}.json"
        stored = json.loads(path.read_text())
        stored["ttl_seconds"] = 0
        stored["updated_at"] = time.time() - 999_999
        path.write_text(json.dumps(stored))

        self.assertIsNone(store.load(session.session_id))

    def test_valid_session_still_loads(self):
        from aictl.core.mcp_session import MCPSessionStore

        store = MCPSessionStore(self.state_dir)
        session = store.create(session_id="valid-test", ttl_seconds=60)
        loaded = store.load(session.session_id)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.session_id, session.session_id)
        self.assertEqual(loaded.ttl_seconds, 60)

    def test_out_of_domain_integer_timestamp_is_rejected(self):
        from aictl.core.mcp_session import MCPSessionStore

        store = MCPSessionStore(self.state_dir)
        session = store.create(session_id="large-test", ttl_seconds=60)
        path = self.state_dir / "mcp_sessions" / f"{session.session_id}.json"
        stored = json.loads(path.read_text())
        stored["created_at"] = 10 ** 1000
        stored["updated_at"] = 10 ** 1000
        path.write_text(json.dumps(stored))

        self.assertIsNone(store.load(session.session_id))


if __name__ == "__main__":
    unittest.main()
