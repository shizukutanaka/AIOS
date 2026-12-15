"""Reusable argparse ``type=`` callables for input validation at parse time.

Idiomatic argparse validation puts the check in a ``type=`` conversion function
that raises ``argparse.ArgumentTypeError`` — the parser then rejects bad input
*before* the handler runs, with argparse's standard usage error (exit 2) and a
clean one-line message. This is the canonical pattern recommended across the
Python community (see docs/INPUT_VALIDATION_SPEC.md §5, improvement #2) and
makes the V1 invariant (physical quantities >= their minimum) a reusable *type*
instead of per-handler boilerplate.

Handlers keep their own guards as defense-in-depth for programmatic/SDK callers
that construct a Namespace directly and never pass through the parser.

  p.add_argument("--top", type=positive_int, default=5)
  p.add_argument("--per-day", type=nonneg_int, default=0)   # 0 = unlimited
"""

from __future__ import annotations

import argparse
import math

from aictl.core.constants import TCP_PORT_MAX, TCP_PORT_MIN


def validate_port(value: object, *, flag: str = "--port") -> int:
    """Validate a TCP listener/connect port as an integer in the bindable range.

    ``type=int`` accepts values the kernel can never bind (negative or
    >65535); those then surface deep inside ``HTTPServer`` as an
    ``OverflowError`` that the top-level handler misclassifies as an internal
    bug. This validator is shared by argparse and by handlers that receive a
    programmatically constructed Namespace.
    """
    if isinstance(value, bool):
        raise ValueError(
            f"{flag} must be an integer from {TCP_PORT_MIN} to {TCP_PORT_MAX}, got {value}")
    if isinstance(value, int):
        n = value
    elif isinstance(value, str):
        try:
            n = int(value.strip())
        except ValueError:
            raise ValueError(
                f"{flag} must be an integer from {TCP_PORT_MIN} to {TCP_PORT_MAX}, got {value!r}")
    else:
        raise ValueError(
            f"{flag} must be an integer from {TCP_PORT_MIN} to {TCP_PORT_MAX}, got {value!r}")
    if not TCP_PORT_MIN <= n <= TCP_PORT_MAX:
        raise ValueError(
            f"{flag} must be an integer from {TCP_PORT_MIN} to {TCP_PORT_MAX}, got {n}")
    return n


def port_number(value: str, *, flag: str = "--port") -> int:
    """argparse type: a TCP port in the valid user range 1-65535."""
    try:
        return validate_port(value, flag=flag)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))


def positive_int(value: str) -> int:
    """argparse type: a strictly positive integer (>= 1).

    For counts and physical sizes (--top, -n, -k, --context, --vram, ...): a
    value < 1 is meaningless and risks the negative-slice / negative-math traps.
    """
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}")
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {n}")
    return n


def nonneg_int(value: str) -> int:
    """argparse type: a non-negative integer (>= 0).

    For quantities where 0 is a meaningful sentinel (e.g. a token quota where
    0 = unlimited): only a negative value is invalid.
    """
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"expected an integer, got {value!r}")
    if n < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {n}")
    return n


def finite_float(value: str) -> float:
    """argparse type: a finite float.

    For physical quantities and thresholds (--hours, --monthly-max,
    --size, ...). ``float`` itself accepts the spellings 'nan' and 'inf',
    and overflowing literals such as '1e999' become inf — and those are
    not numbers downstream: every comparison against NaN is False, and
    everything is <= inf, so a budget or threshold check against one
    silently answers whichever way the comparison happened to be
    written, forever (``cost budget --monthly-max inf`` passed every
    projection). Sign and range stay each consumer's own business (the
    core validators already own those); finiteness is the parse layer's,
    the same contract the config layer enforces with "must be a finite
    number" for the values it stores.
    """
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"expected a number, got {value!r}")
    if not math.isfinite(n):
        raise argparse.ArgumentTypeError(
            f"must be a finite number, got {value!r}")
    return n


# Canonical inference engine identifiers (matches aictl/runtime/adapters.py).
ENGINE_TYPES = ("ollama", "vllm", "sglang")


class OptionalChoice:
    """An argparse ``choices`` container that also accepts an empty sentinel.

    argparse validates ``value in action.choices`` and formats the usage error
    by *iterating* ``choices`` — and it accepts any object supporting the ``in``
    operator (dict, set, custom container). We exploit that so a **filter** flag
    can keep its ``default=""`` ("no filter" / "all") *and* reject a typo:

        --engine ""      → accepted (no filter)
        --engine vllm    → accepted
        --engine vlim    → error: invalid choice: 'vlim' (choose from
                           'ollama', 'vllm', 'sglang')

    Without this, a misspelled filter value silently means "match nothing /
    everything" instead of failing — the V2/improvement-#3 gap.
    """

    def __init__(self, options, *, allow_empty: bool = True):
        self._options = tuple(options)
        self._allow_empty = allow_empty

    def __contains__(self, value: object) -> bool:
        if self._allow_empty and value == "":
            return True
        return value in self._options

    def __iter__(self):
        # argparse renders the usage error / metavar from this iteration — list
        # only the real options, not the empty sentinel.
        return iter(self._options)


def engine_filter_choices() -> OptionalChoice:
    """`choices=` container for an optional engine-type *filter* (empty = all)."""
    return OptionalChoice(ENGINE_TYPES)

