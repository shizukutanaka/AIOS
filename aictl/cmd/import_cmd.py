"""aictl import — import a bundle from aictl export bundle."""

from __future__ import annotations

from typing import Any

import argparse
import json
import math

from aictl.core.output import ok, err, warn, print_json
from aictl.core.state import StateStore, StackEntry

# Highest bundle schema this importer fully understands. A bundle declaring a
# newer MAJOR version may carry fields/sections this code silently skips, so we
# warn rather than imply a complete import.
SUPPORTED_EXPORT_VERSION = 1


def _major_version(version: Any) -> int:
    """Major version as an int; unparseable values are treated as v1."""
    try:
        return int(str(version).split(".")[0])
    except (ValueError, TypeError):
        return SUPPORTED_EXPORT_VERSION


def _stack_type_problem(entry: dict[str, Any]) -> str:
    """Return a field-level problem for an imported stack, or empty string."""
    for key in ("name", "file", "status"):
        if key in entry and not isinstance(entry[key], str):
            return f"{key} must be a string"
    applied_at = entry.get("applied_at")
    if applied_at is not None:
        if (isinstance(applied_at, bool)
                or not isinstance(applied_at, (int, float))):
            return "applied_at must be a finite number"
        try:
            finite = math.isfinite(float(applied_at))
        except OverflowError:
            finite = False
        if not finite:
            return "applied_at must be a finite number"
    services = entry.get("services")
    if services is not None and (
            not isinstance(services, list)
            or any(not isinstance(service, dict) for service in services)):
        return "services must be a list of objects"
    return ""


def _model_type_problem(entry: dict[str, Any]) -> str:
    """Return a field-level problem for an imported model, or empty string."""
    for key in ("id", "name", "digest", "format"):
        if key in entry and not isinstance(entry[key], str):
            return f"{key} must be a string"
    signed = entry.get("signed", False)
    if (not isinstance(signed, (bool, int))
            or (not isinstance(signed, bool) and signed not in (0, 1))):
        return "signed must be a boolean or integer 0/1"
    return ""


def register(sub: Any) -> None:
    """Register CLI subcommand and arguments."""
    p = sub.add_parser("import", help="Import a bundle from aictl export")
    p.add_argument("file", help="Bundle file path (JSON from 'aictl export bundle')")
    p.add_argument("--dry-run", action="store_true",
                   help="Show what would be imported without writing state")
    p.add_argument("--skip-models", action="store_true",
                   help="Skip model registry entries")
    p.add_argument("--skip-stacks", action="store_true",
                   help="Skip stack entries")
    p.add_argument("--json", action="store_true", help="JSON output")
    p.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    """Execute the import command."""
    from pathlib import Path

    path = Path(args.file)
    if not path.exists():
        err(f"File not found: {args.file}")
        if getattr(args, "json", False):
            print_json({"success": False, "error": f"file not found: {args.file}"})
        return 1

    try:
        bundle = json.loads(path.read_text())
    except RecursionError:
        msg = "failed to read bundle: JSON is too deeply nested"
        err(msg)
        if getattr(args, "json", False):
            print_json({"success": False, "error": msg})
        return 1
    except (json.JSONDecodeError, OSError) as e:
        err(f"Failed to read bundle: {e}")
        if getattr(args, "json", False):
            print_json({"success": False, "error": str(e)})
        return 1

    if not isinstance(bundle, dict):
        msg = (f"invalid bundle: root must be a JSON object, "
               f"got {type(bundle).__name__}")
        err(msg)
        if getattr(args, "json", False):
            print_json({"success": False, "error": msg})
        return 1

    version = bundle.get("export_version", "1")
    raw_stacks = bundle.get("stacks", [])
    raw_models = bundle.get("models", [])

    dry = getattr(args, "dry_run", False)
    skip_models = getattr(args, "skip_models", False)
    skip_stacks = getattr(args, "skip_stacks", False)

    stacks_imported = 0
    models_imported = 0
    warnings: list[str] = []

    for section, value in (("stacks", raw_stacks), ("models", raw_models)):
        if not isinstance(value, list):
            warnings.append(
                f"section '{section}' is {type(value).__name__}, not a list; skipped")

    if not isinstance(raw_stacks, list):
        raw_stacks = []
    if not isinstance(raw_models, list):
        raw_models = []

    # Forward-compatibility guard: a bundle from a newer aictl may use a schema
    # this version doesn't fully understand. Best-effort import still runs (the
    # v1-compatible subset), but the user must be told it may be incomplete.
    if _major_version(version) > SUPPORTED_EXPORT_VERSION:
        warnings.append(
            f"bundle export_version {version} is newer than supported "
            f"(v{SUPPORTED_EXPORT_VERSION}); fields this version doesn't "
            f"understand were skipped — upgrade aictl to import it fully."
        )

    store = StateStore(getattr(args, "state_dir", None))

    if not skip_stacks:
        for d in raw_stacks:
            if not isinstance(d, dict):
                warnings.append(
                    f"stack entry is {type(d).__name__}, not an object; skipped")
                continue
            type_problem = _stack_type_problem(d)
            if type_problem:
                warnings.append(f"stack {d.get('name', '?')}: {type_problem}; skipped")
                continue
            try:
                entry = StackEntry(**{k: v for k, v in d.items()
                                      if k in StackEntry.__dataclass_fields__})
                if not dry:
                    store.upsert_stack(entry)
                stacks_imported += 1
            except Exception as exc:
                warnings.append(f"stack {d.get('name', '?')}: {exc}")

    if not skip_models:
        for m in raw_models:
            if not isinstance(m, dict):
                warnings.append(
                    f"model entry is {type(m).__name__}, not an object; skipped")
                continue
            type_problem = _model_type_problem(m)
            if type_problem:
                warnings.append(f"model {m.get('name', '?')}: {type_problem}; skipped")
                continue
            try:
                if not dry:
                    store.register_model(
                        model_id=m.get("id", ""),
                        name=m.get("name", ""),
                        digest=m.get("digest", ""),
                        fmt=m.get("format", "gguf"),
                        signed=bool(m.get("signed", False)),
                    )
                models_imported += 1
            except Exception as exc:
                warnings.append(f"model {m.get('name', '?')}: {exc}")

    if getattr(args, "json", False):
        print_json({
            "success": True,
            "dry_run": dry,
            "stacks_imported": stacks_imported,
            "models_imported": models_imported,
            "warnings": warnings,
            "export_version": version,
        })
        return 0

    label = "[DRY RUN] " if dry else ""
    ok(f"{label}Import complete: {stacks_imported} stack(s), {models_imported} model(s)")
    for w in warnings:
        warn(w)
    return 0
