"""Shared validation primitives for persisted JSON values."""

from __future__ import annotations

import math
from typing import Any


def finite_number(value: Any) -> bool:
    """True for a bool-excluded JSON number representable as a finite float.

    Python's JSON decoder admits arbitrarily large integers. They are numbers,
    but they are outside the floating-point domain used by timestamps and
    measurements; float(10**1000) raises OverflowError rather than producing a
    usable value.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False
