"""Regression tests: non-finite cost tuning knobs must not pass as valid (P-13b).

``cost_per_call._env_float`` warned and fell back for non-numeric and negative
values, but ``float("nan") < minimum`` is False, so NaN and infinity sailed
through the range check without a warning. Because these knobs are read at
import time, one bad environment value then turned every local cost estimate
into NaN or infinity — the exact silent bad physical quantity the function's
contract says it rejects.
"""

from __future__ import annotations

import importlib
import io
import math
import os
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _read_env_float(raw: str, default: float = 5.0, minimum: float = 0.0):
    import aictl.core.cost_per_call as c

    with patch.dict(os.environ, {"X_TEST_KNOB": raw}):
        buf = io.StringIO()
        with redirect_stderr(buf):
            value = c._env_float("X_TEST_KNOB", default, minimum=minimum)
    return value, buf.getvalue()


class TestEnvFloatRejectsNonFiniteValues(unittest.TestCase):
    def test_nan_inf_and_overflow_warn_and_fall_back(self):
        for raw in ("nan", "inf", "-inf", "1e999"):
            with self.subTest(raw=raw):
                value, warning = _read_env_float(raw)
                self.assertEqual(value, 5.0)
                self.assertIn("warning", warning)
                self.assertIn("X_TEST_KNOB", warning)
                self.assertIn("not finite", warning)

    def test_finite_values_still_accepted_without_warning(self):
        for raw, expected in (("0", 0.0), ("12.5", 12.5), ("1e3", 1000.0)):
            with self.subTest(raw=raw):
                value, warning = _read_env_float(raw)
                self.assertEqual(value, expected)
                self.assertEqual(warning, "")

    def test_minimum_remains_inclusive(self):
        value, warning = _read_env_float("1", default=28800.0, minimum=1.0)
        self.assertEqual(value, 1.0)
        self.assertEqual(warning, "")


class TestImportTimeConstantStaysFinite(unittest.TestCase):
    def test_nan_gpu_watts_reloads_to_default_and_finite_costs(self):
        import aictl.core.cost_per_call as c

        try:
            with patch.dict(os.environ, {"AICTL_GPU_WATTS": "nan"}):
                buf = io.StringIO()
                with redirect_stderr(buf):
                    importlib.reload(c)
                self.assertEqual(c._LOCAL_WATTS, 450.0)
                self.assertIn("not finite", buf.getvalue())
                self.assertTrue(math.isfinite(c._LOCAL_COST_PER_TOKEN))
                self.assertTrue(math.isfinite(
                    c.compute("local", 100, 50, is_local=True).cost_usd))
        finally:
            with redirect_stderr(io.StringIO()):
                importlib.reload(c)


if __name__ == "__main__":
    unittest.main()
