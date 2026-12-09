"""Pass wave5-aios32: admission must not trust an incomplete window.

`window_usage()` can tell exactly two things apart:

  * `complete=True` — the bounded tail covers the requested window;
  * `complete=False` — caps or unusable records prevented that coverage
    from being established.

The proxy gate used to key only on whether the partial result was non-empty.
That had two independent failures: an empty but complete window silently fell
back to all-time usage, while a non-empty incomplete window was treated as if
it were an unbiased shorter window. Append order is not timestamp order and is
not interleaved fairly by tenant, so the unexamined tail can hide either the
hog or the victim. These tests drive the real gate with real log files and a
small patched scan cap.
"""

from __future__ import annotations

import json
import time
import unittest
from dataclasses import asdict
from unittest.mock import patch

from aictl.core.config import load_config, save_config
from aictl.core.metering import TokenBucket, TokenMeter
from aictl.core.state import StateStore
from aictl.daemon.proxy import ProxyHandler
from tests.support import IsolatedStateTestCase


def _append_event(path, entity: str, timestamp: float,
                  prompt_tokens: int, completion_tokens: int = 0) -> None:
    event = {
        "timestamp": timestamp,
        "entity_id": entity,
        "model": "m",
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(event) + "\n")


def _write_bucket(state_dir, entity: str, prompt_tokens: int,
                  completion_tokens: int = 0) -> None:
    path = state_dir / "metering.json"
    data = json.loads(path.read_text()) if path.exists() else {}
    data[entity] = asdict(TokenBucket(
        entity_id=entity,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        request_count=1,
    ))
    path.write_text(json.dumps(data))


class TestWindowCompletenessAtTheGate(IsolatedStateTestCase):
    def setUp(self):
        super().setUp()
        self.log_path = self.state_dir / "metering_log.jsonl"
        self.meter = TokenMeter(self.state_dir)

        config = load_config(self.state_dir)
        config.fair_share_policy = "enforce"
        config.fair_share_window_seconds = 3600.0
        save_config(config, self.state_dir)

    def _admits(self, entity: str) -> bool:
        handler = ProxyHandler.__new__(ProxyHandler)
        handler.store = StateStore(self.state_dir)
        ok, _ = handler._check_fair_share(entity)
        return ok

    def test_an_empty_complete_window_does_not_fall_back_to_cumulative(self):
        # Both tenants were active two hours ago and nobody is contending now.
        # The complete empty window is the measurement the gate is configured
        # to use; treating its emptiness as "missing" resurrects the old
        # cumulative punishment.
        now = time.time()
        _write_bucket(self.state_dir, "past-hog", 1_000_000, 1_000_000)
        _write_bucket(self.state_dir, "past-light", 100, 100)
        _append_event(self.log_path, "past-hog", now - 7200, 1_000_000, 1_000_000)
        _append_event(self.log_path, "past-light", now - 7200, 100, 100)

        usage = self.meter.window_usage(3600)

        self.assertTrue(usage.complete)
        self.assertFalse(usage.buckets)
        self.assertTrue(self._admits("past-hog"))

    def test_an_incomplete_window_does_not_open_the_gate_for_a_hidden_hog(self):
        # The hog's large event is appended first. Two newer light-tenant events
        # consume the patched scan cap, so the partial window contains only the
        # light tenant even though both are inside the requested window.
        now = time.time()
        _write_bucket(self.state_dir, "heavy-hog", 1_000_000, 1_000_000)
        _write_bucket(self.state_dir, "light", 3, 3)
        _append_event(self.log_path, "heavy-hog", now - 10, 1_000_000, 1_000_000)
        for _ in range(3):
            _append_event(self.log_path, "light", now - 5, 1, 1)

        with patch("aictl.core.constants.METERING_WINDOW_MAX_EVENTS", 2):
            usage = self.meter.window_usage(3600)
            admitted = self._admits("heavy-hog")

        self.assertFalse(usage.complete)
        self.assertEqual(set(usage.buckets), {"light"})
        self.assertFalse(admitted,
                         "the gate must use cumulative state rather than a "
                         "partial window that hid the hog")

    def test_an_incomplete_window_does_not_overdefer_when_the_victim_is_hidden(self):
        # Most of tenant-c's service is appended first and hidden by the cap.
        # The partial window makes tenant-a look 100x ahead of tenant-c; the
        # full ordering has tenant-a behind tenant-c instead.
        now = time.time()
        _write_bucket(self.state_dir, "tenant-a", 1_000)
        _write_bucket(self.state_dir, "tenant-c", 2_013)
        _append_event(self.log_path, "tenant-c", now - 20, 2_000)
        for _ in range(3):
            _append_event(self.log_path, "tenant-c", now - 10, 1)
        _append_event(self.log_path, "tenant-c", now - 3, 10)
        _append_event(self.log_path, "tenant-a", now - 2, 1_000)

        with patch("aictl.core.constants.METERING_WINDOW_MAX_EVENTS", 3):
            usage = self.meter.window_usage(3600)
            admitted = self._admits("tenant-a")

        self.assertFalse(usage.complete)
        self.assertEqual(usage.buckets["tenant-c"].total_tokens, 11)
        self.assertTrue(admitted,
                        "the gate must not defer on a partial window that hid "
                        "the other tenant's service")

    def test_a_corrupt_in_window_event_does_not_open_the_gate_by_crashing_the_read(self):
        # Before per-event validation, a token count such as "bad" raised out
        # of window_usage(); the proxy's broad fail-open exception wrapper then
        # admitted the heavy tenant. Validation now marks the window incomplete
        # instead, so the existing cumulative fallback remains authoritative.
        now = time.time()
        _write_bucket(self.state_dir, "heavy-hog", 1_000_000, 1_000_000)
        _write_bucket(self.state_dir, "light", 3, 3)
        _append_event(self.log_path, "light", now - 5, 1, 1)
        event = {
            "timestamp": now - 2,
            "entity_id": "heavy-hog",
            "model": "m",
            "prompt_tokens": "bad",
            "completion_tokens": 1,
            "total_tokens": 2,
        }
        with open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")

        usage = self.meter.window_usage(3600)
        admitted = self._admits("heavy-hog")

        self.assertFalse(usage.complete)
        self.assertNotIn("heavy-hog", usage.buckets)
        self.assertFalse(admitted)

if __name__ == "__main__":
    unittest.main()
