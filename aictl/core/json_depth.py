"""Iterative depth measurement for JSON-shaped input."""

from __future__ import annotations

from typing import Any

from aictl.core.constants import MAX_INPUT_DEPTH


def measure_json_depth(value: Any, max_depth: int = MAX_INPUT_DEPTH) -> int:
    """Measure container nesting depth, capped at ``max_depth + 1``.

    Objects and arrays count as nesting levels; scalar leaves do not. The cap
    keeps even cyclic programmatic input finite: every traversal step increases
    the depth, so validation never needs to know the exact depth beyond the
    rejection threshold.
    """
    deepest = 0
    stack = [(value, 1)]
    seen_at: dict[int, int] = {}
    while stack:
        node, depth = stack.pop()
        if not isinstance(node, (dict, list)):
            continue
        previous = seen_at.get(id(node))
        if previous is not None and previous >= depth:
            continue
        seen_at[id(node)] = depth
        deepest = max(deepest, depth)
        if deepest > max_depth:
            return deepest
        children = node if isinstance(node, list) else node.values()
        for child in children:
            if isinstance(child, (dict, list)):
                stack.append((child, depth + 1))
    return deepest


def json_depth_error(value: Any, label: str,
                     max_depth: int = MAX_INPUT_DEPTH) -> str | None:
    """Return a validation message when ``value`` exceeds the depth limit."""
    if measure_json_depth(value, max_depth) <= max_depth:
        return None
    return f"{label} exceeds maximum nesting depth of {max_depth} levels"
