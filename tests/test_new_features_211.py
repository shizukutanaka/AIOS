"""Pass 211: load_config must type-guard nested values against field defaults.

`load_config` previously accepted values of any type from config.json — a
string where a number belongs (e.g. `"ttft_p95_ms": "500"`, `"port": "8080"`,
`"max_tokens": "1000"`, `"enabled": "yes"`, `"vllm": 123`) was stored
verbatim, so downstream numeric comparisons/arithmetic raised TypeError on
a perfectly parseable config. NaN in a float field (Python's json module
accepts bare `NaN`) also passed straight through.

Fix: `_coerce` validates each value against the type of its dataclass field
default — a mistyped value degrades to the default for that field only;
correctly-typed siblings are preserved. A non-dict section degrades to
defaults for that section only, not the whole config.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from aictl.core.config import Config, load_config


def load(payload) -> "Config":
    d = Path(tempfile.mkdtemp())
    (d / "config.json").write_text(
        payload if isinstance(payload, str) else json.dumps(payload))
    return load_config(d)


class TestStringValuesDegrade(unittest.TestCase):
    def test_string_slo_float_falls_back(self):
        c = load({"slo": {"ttft_p95_ms": "500"}})
        self.assertEqual(c.slo.ttft_p95_ms, Config().slo.ttft_p95_ms)

    def test_string_daemon_port_falls_back(self):
        c = load({"daemon": {"port": "8080"}})
        self.assertEqual(c.daemon.port, Config().daemon.port)

    def test_string_fallback_max_tokens_falls_back(self):
        c = load({"fallback": {"max_tokens": "1000"}})
        self.assertEqual(c.fallback.max_tokens, Config().fallback.max_tokens)

    def test_bool_string_enabled_falls_back(self):
        c = load({"fallback": {"enabled": "yes"}})
        self.assertIs(c.fallback.enabled, Config().fallback.enabled)

    def test_int_engine_url_falls_back(self):
        c = load({"engines": {"vllm": 123}})
        self.assertEqual(c.engines.vllm, Config().engines.vllm)

    def test_string_top_level_scalars_fall_back(self):
        c = load({"trust_policy": 7, "route_knn_margin": "5",
                  "fair_share_yield_ratio": "2.0",
                  "quadlet_rootless": "true"})
        d = Config()
        self.assertEqual(c.trust_policy, d.trust_policy)
        self.assertEqual(c.route_knn_margin, d.route_knn_margin)
        self.assertEqual(c.fair_share_yield_ratio, d.fair_share_yield_ratio)
        self.assertEqual(c.quadlet_rootless, d.quadlet_rootless)


class TestValidValuesPreserved(unittest.TestCase):
    def test_valid_numeric_and_string_values_kept(self):
        c = load({
            "slo": {"ttft_p95_ms": 250.0, "queue_depth_max": 50},
            "daemon": {"port": 9999, "host": "0.0.0.0"},
            "fallback": {"enabled": True, "max_tokens": 2000,
                          "provider": "openai"},
            "engines": {"vllm": "http://gpu-box:8000"},
            "trust_policy": "enforce",
            "route_knn_k": 7,
        })
        self.assertEqual(c.slo.ttft_p95_ms, 250.0)
        self.assertEqual(c.slo.queue_depth_max, 50)
        self.assertEqual(c.daemon.port, 9999)
        self.assertEqual(c.daemon.host, "0.0.0.0")
        self.assertIs(c.fallback.enabled, True)
        self.assertEqual(c.fallback.max_tokens, 2000)
        self.assertEqual(c.fallback.provider, "openai")
        self.assertEqual(c.engines.vllm, "http://gpu-box:8000")
        self.assertEqual(c.trust_policy, "enforce")
        self.assertEqual(c.route_knn_k, 7)

    def test_int_accepted_for_float_field(self):
        c = load({"slo": {"ttft_p95_ms": 300}})
        self.assertEqual(c.slo.ttft_p95_ms, 300.0)
        self.assertIsInstance(c.slo.ttft_p95_ms, float)

    def test_arithmetic_on_loaded_values_no_typeerror(self):
        c = load({"slo": {"ttft_p95_ms": "500"}, "daemon": {"port": "8080"}})
        self.assertGreater(c.slo.ttft_p95_ms, 100)
        self.assertIsInstance(c.daemon.port + 1, int)


class TestNonFiniteFloatsDegrade(unittest.TestCase):
    def test_nan_float_falls_back(self):
        c = load('{"slo": {"ttft_p95_ms": NaN}}')
        self.assertEqual(c.slo.ttft_p95_ms, Config().slo.ttft_p95_ms)

    def test_infinity_float_falls_back(self):
        c = load('{"slo": {"kv_cache_max": Infinity}}')
        self.assertEqual(c.slo.kv_cache_max, Config().slo.kv_cache_max)

    def test_nan_top_level_float_falls_back(self):
        c = load('{"cache_similarity_floor": NaN, "trust_policy": "enforce"}')
        self.assertEqual(c.cache_similarity_floor, Config().cache_similarity_floor)
        self.assertEqual(c.trust_policy, "enforce")


class TestBoolIntDisambiguation(unittest.TestCase):
    def test_bool_true_in_int_field_falls_back(self):
        c = load({"daemon": {"port": True}, "route_knn_k": True})
        self.assertEqual(c.daemon.port, Config().daemon.port)
        self.assertEqual(c.route_knn_k, Config().route_knn_k)

    def test_int_in_bool_field_falls_back(self):
        c = load({"fallback": {"enabled": 1}, "quadlet_rootless": 0})
        self.assertIs(c.fallback.enabled, Config().fallback.enabled)
        self.assertIs(c.quadlet_rootless, Config().quadlet_rootless)

    def test_bool_in_float_field_falls_back(self):
        c = load({"slo": {"ttft_p95_ms": True}})
        self.assertEqual(c.slo.ttft_p95_ms, Config().slo.ttft_p95_ms)

    def test_real_bool_kept(self):
        c = load({"fallback": {"enabled": True}, "route_knn_enabled": True})
        self.assertIs(c.fallback.enabled, True)
        self.assertIs(c.route_knn_enabled, True)


class TestNonDictSections(unittest.TestCase):
    def test_string_section_degrades_only_that_section(self):
        c = load({"slo": "x", "trust_policy": "enforce",
                  "daemon": {"port": 9999}})
        self.assertEqual(c.slo, Config().slo)
        self.assertEqual(c.trust_policy, "enforce")
        self.assertEqual(c.daemon.port, 9999)

    def test_list_and_scalar_sections_degrade(self):
        c = load({"engines": [1, 2], "fallback": 5,
                  "daemon": {"host": "1.2.3.4"}})
        self.assertEqual(c.engines, Config().engines)
        self.assertEqual(c.fallback, Config().fallback)
        self.assertEqual(c.daemon.host, "1.2.3.4")

    def test_partially_bad_section_keeps_good_fields(self):
        c = load({"slo": {"ttft_p95_ms": "bad", "itl_p95_ms": 25.0}})
        self.assertEqual(c.slo.ttft_p95_ms, Config().slo.ttft_p95_ms)
        self.assertEqual(c.slo.itl_p95_ms, 25.0)


if __name__ == "__main__":
    unittest.main()
