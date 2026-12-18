"""aictl snapshot — manage context snapshots for safe upgrades."""

from __future__ import annotations

from typing import Any

import argparse


from aictl.core.output import ok, err, print_json, print_table
from aictl.core.state import StateStore
from aictl.core.snapshots import SnapshotManager, read_snapshot_file
from aictl.core.argtypes import nonneg_int


def register(sub: Any) -> None:
    """Register CLI subcommand and arguments."""
    p = sub.add_parser("snapshot", help="Context snapshot management")
    ssub = p.add_subparsers(dest="snap_cmd")

    create = ssub.add_parser("create", help="Create a snapshot")
    create.add_argument("--label", default="", help="Snapshot label")
    create.set_defaults(func=run_create)

    ls = ssub.add_parser("list", help="List snapshots")
    ls.set_defaults(func=run_list)

    restore = ssub.add_parser("restore", help="Restore from a snapshot")
    restore.add_argument("id", help="Snapshot ID or prefix")
    restore.set_defaults(func=run_restore)

    delete = ssub.add_parser("delete", help="Delete a snapshot")
    delete.add_argument("id", help="Snapshot ID or prefix")
    delete.set_defaults(func=run_delete)

    diff = ssub.add_parser("diff", help="Compare two snapshots")
    diff.add_argument("id_a", help="First snapshot ID")
    diff.add_argument("id_b", help="Second snapshot ID")
    diff.set_defaults(func=run_diff)

    export_p = ssub.add_parser("export", help="Export snapshot to a portable JSON file")
    export_p.add_argument("id", help="Snapshot ID or prefix")
    export_p.add_argument("--output", "-o", default="", help="Output file (default: <id>.json)")
    export_p.set_defaults(func=run_export)

    import_p = ssub.add_parser("import", help="Import snapshot from an exported file")
    import_p.add_argument("file", help="Snapshot JSON file to import")
    import_p.add_argument("--restore", action="store_true",
                          help="Also restore state from the imported snapshot")
    import_p.set_defaults(func=run_import)

    validate_p = ssub.add_parser("validate", help="Validate snapshot integrity")
    validate_p.add_argument("id", help="Snapshot ID or prefix")
    validate_p.set_defaults(func=run_validate)

    purge_p = ssub.add_parser("purge", help="Delete snapshots older than N days")
    # nonneg, not positive: 0 = "purge all older than now" is legitimate, but a
    # negative max-age makes the threshold negative so `(now - created) > -N` is
    # True for every snapshot — deleting all but --keep, the opposite of intent.
    purge_p.add_argument("--max-age", type=nonneg_int, default=7, dest="max_age",
                         help="Delete snapshots older than N days (default: 7, >= 0)")
    purge_p.add_argument("--keep", type=nonneg_int, default=1,
                         help="Minimum number of snapshots to keep (default: 1, >= 0)")
    purge_p.add_argument("--dry-run", action="store_true",
                         help="Show what would be deleted without deleting")
    purge_p.set_defaults(func=run_purge)

    p.set_defaults(func=lambda a: (p.print_help(), 0)[1])


def run_create(args: argparse.Namespace) -> int:
    """Execute the create subcommand."""
    store = StateStore(getattr(args, "state_dir", None))
    mgr = SnapshotManager(store)
    snap = mgr.create(label=getattr(args, "label", ""))

    from aictl.core.hooks import on_snapshot_created
    on_snapshot_created(snap.snapshot_id, label=getattr(args, "label", ""),
                       state_dir=store.dir)

    if getattr(args, "json", False):
        print_json({"id": snap.snapshot_id, "stacks": len(snap.stacks),
                     "models": len(snap.models)})
        return 0

    ok(f"Snapshot created: {snap.snapshot_id}")
    print(f"  Stacks: {len(snap.stacks)}, Models: {len(snap.models)}")
    return 0


def run_list(args: argparse.Namespace) -> int:
    """Execute the list subcommand."""
    store = StateStore(getattr(args, "state_dir", None))
    mgr = SnapshotManager(store)
    snaps = mgr.list_snapshots()

    if getattr(args, "json", False):
        print_json(snaps)
        return 0

    if not snaps:
        print("No snapshots. Create one: aictl snapshot create")
        return 0

    from aictl.runtime.cache import format_bytes
    rows = []
    for s in snaps:
        rows.append({
            "id": s["id"][:30],
            "version": s["version"],
            "stacks": s["stacks"],
            "models": s["models"],
            "size": format_bytes(s["size_bytes"]),
        })
    print_table(rows, ["id", "version", "stacks", "models", "size"])
    return 0


def run_restore(args: argparse.Namespace) -> int:
    """Execute the restore subcommand."""
    store = StateStore(getattr(args, "state_dir", None))
    mgr = SnapshotManager(store)
    success, msg = mgr.restore(args.id)

    if getattr(args, "json", False):
        print_json({"success": success, "message": msg})
        return 0 if success else 1

    if success:
        ok(msg)
    else:
        err(msg)
    return 0 if success else 1


def run_delete(args: argparse.Namespace) -> int:
    """Execute the delete subcommand."""
    store = StateStore(getattr(args, "state_dir", None))
    mgr = SnapshotManager(store)
    if mgr.delete(args.id):
        if getattr(args, "json", False):
            print_json({"deleted": True, "id": args.id})
            return 0
        ok(f"Snapshot deleted: {args.id}")
        return 0
    if getattr(args, "json", False):
        print_json({"deleted": False, "id": args.id,
                    "error": f"Snapshot not found: {args.id}"})
        return 1
    err(f"Snapshot not found: {args.id}")
    return 1


def run_diff(args: argparse.Namespace) -> int:
    """Compare two snapshots."""
    store = StateStore(getattr(args, "state_dir", None))
    mgr = SnapshotManager(store)

    snap_a = mgr._find_snapshot(args.id_a)
    snap_b = mgr._find_snapshot(args.id_b)

    if not snap_a:
        err(f"Snapshot not found: {args.id_a}")
        return 1
    if not snap_b:
        err(f"Snapshot not found: {args.id_b}")
        return 1

    a, a_problems = read_snapshot_file(snap_a)
    b, b_problems = read_snapshot_file(snap_b)
    if a is None or not isinstance(a, dict):
        err(a_problems[0] if a_problems else f"Cannot read snapshot: {args.id_a}")
        return 1
    if b is None or not isinstance(b, dict):
        err(b_problems[0] if b_problems else f"Cannot read snapshot: {args.id_b}")
        return 1

    if getattr(args, "json", False):
        print_json({"a": args.id_a, "b": args.id_b, "diff": _compute_diff(a, b)})
        return 0

    print(f"Diff: {args.id_a[:20]} vs {args.id_b[:20]}")
    print()

    diffs = _compute_diff(a, b)
    if not diffs:
        ok("No differences")
    else:
        for d in diffs:
            print(f"  {d}")

    return 0


def _compute_diff(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    """Compute and return the result."""
    diffs = []
    if a.get("version") != b.get("version"):
        diffs.append(f"Version: {a.get('version')} \u2192 {b.get('version')}")

    def stack_names(doc: dict[str, Any]) -> set[str]:
        stacks = doc.get("stacks", [])
        if not isinstance(stacks, list):
            return set()
        return {s.get("name") for s in stacks
                if isinstance(s, dict) and s.get("name")}

    a_stacks = stack_names(a)
    b_stacks = stack_names(b)
    for s in a_stacks - b_stacks:
        diffs.append(f"Stack removed: {s}")
    for s in b_stacks - a_stacks:
        diffs.append(f"Stack added: {s}")
    a_models_raw = a.get("models", [])
    b_models_raw = b.get("models", [])
    a_models = len(a_models_raw) if isinstance(a_models_raw, list) else 0
    b_models = len(b_models_raw) if isinstance(b_models_raw, list) else 0
    if a_models != b_models:
        diffs.append(f"Models: {a_models} \u2192 {b_models}")
    return diffs


def run_export(args: argparse.Namespace) -> int:
    """Export a snapshot to a portable JSON file."""
    import json as _json
    store = StateStore(getattr(args, "state_dir", None))
    mgr = SnapshotManager(store)
    snap_path = mgr._find_snapshot(args.id)
    if not snap_path:
        if getattr(args, "json", False):
            print_json({"exported": False, "id": args.id,
                        "error": f"Snapshot not found: {args.id}"})
            return 1
        err(f"Snapshot not found: {args.id}")
        return 1

    data, problems = read_snapshot_file(snap_path)
    if data is None or not isinstance(data, dict):
        err(problems[0] if problems else "Cannot read snapshot")
        return 1

    snap_id = data.get("snapshot_id", snap_path.stem)
    out_path = getattr(args, "output", "") or f"{snap_id}.json"

    try:
        from pathlib import Path
        from aictl.core.atomicio import atomic_write_text
        atomic_write_text(Path(out_path), _json.dumps(data, indent=2), mode=0o600)
    except OSError as e:
        err(f"Cannot write to {out_path}: {e}")
        return 1

    if getattr(args, "json", False):
        print_json({"exported": True, "snapshot_id": snap_id, "file": out_path})
        return 0

    ok(f"Snapshot exported to {out_path}")
    stacks = data.get("stacks", [])
    models = data.get("models", [])
    print(f"  stacks : {len(stacks) if isinstance(stacks, list) else 0}")
    print(f"  models : {len(models) if isinstance(models, list) else 0}")
    return 0


def run_validate(args: argparse.Namespace) -> int:
    """Validate a snapshot's integrity and version compatibility."""
    from aictl import __version__
    store = StateStore(getattr(args, "state_dir", None))
    mgr = SnapshotManager(store)
    snap_path = mgr._find_snapshot(args.id)

    if not snap_path:
        if getattr(args, "json", False):
            print_json({"valid": False, "snapshot_id": args.id,
                        "error": f"Snapshot not found: {args.id}"})
            return 1
        err(f"Snapshot not found: {args.id}")
        return 1

    data, problems = read_snapshot_file(snap_path)
    if data is None:
        msg = problems[0] if problems else "Cannot read snapshot"
        if getattr(args, "json", False):
            print_json({"valid": False, "snapshot_id": args.id, "error": msg})
            return 1
        err(msg)
        return 1

    is_object = isinstance(data, dict)
    snap_ver = data.get("version", "") if is_object else ""
    if snap_ver and snap_ver != __version__:
        problems.append(f"Version mismatch: snapshot={snap_ver}, current={__version__}")

    valid = len(problems) == 0
    stacks = data.get("stacks", []) if is_object else []
    models = data.get("models", []) if is_object else []
    stack_count = len(stacks) if isinstance(stacks, list) else 0
    model_count = len(models) if isinstance(models, list) else 0
    snapshot_id = data.get("snapshot_id", args.id) if is_object else args.id

    if getattr(args, "json", False):
        print_json({
            "valid": valid, "snapshot_id": snapshot_id,
            "version": snap_ver, "problems": problems,
            "stacks": stack_count,
            "models": model_count,
        })
        return 0 if valid else 1

    if valid:
        ok(f"Snapshot {args.id} is valid (version={snap_ver})")
        print(f"  stacks: {stack_count}, models: {model_count}")
    else:
        err(f"Snapshot {args.id} has {len(problems)} problem(s):")
        for p in problems:
            print(f"    - {p}")
    return 0 if valid else 1


def run_purge(args: argparse.Namespace) -> int:
    """Delete snapshots older than max_age days, keeping at least --keep newest."""
    import json as _json
    import time as _time
    store = StateStore(getattr(args, "state_dir", None))
    mgr = SnapshotManager(store)
    snaps = mgr.list_snapshots()

    # Defense-in-depth (SDK callers bypass the nonneg_int parser type): a
    # negative max-age makes the threshold negative, matching every snapshot.
    max_age_days = max(0, getattr(args, "max_age", 7))
    max_age_secs = max_age_days * 86400
    keep = max(0, getattr(args, "keep", 1))
    dry_run = getattr(args, "dry_run", False)
    now = _time.time()

    # Sort newest-first, protect the `keep` most recent
    sorted_snaps = sorted(snaps, key=lambda s: s.get("created_at", 0), reverse=True)
    protected = {s["id"] for s in sorted_snaps[:keep]}

    to_delete = [
        s for s in snaps
        if s["id"] not in protected
        and (now - s.get("created_at", now)) > max_age_secs
    ]

    if not to_delete:
        print("No snapshots match purge criteria.")
        if getattr(args, "json", False):
            print_json({"purged": 0, "dry_run": dry_run, "kept": len(snaps)})
        return 0

    if getattr(args, "json", False):
        print_json({
            "purged": 0 if dry_run else len(to_delete),
            "dry_run": dry_run,
            "ids": [s["id"] for s in to_delete],
        })
        if not dry_run:
            for s in to_delete:
                mgr.delete(s["id"])
        return 0

    action = "Would delete" if dry_run else "Deleting"
    ok(f"{action} {len(to_delete)} snapshots (>{max_age_days} days old)")
    for s in to_delete:
        print(f"  - {s['id'][:40]}")
    if not dry_run:
        for s in to_delete:
            mgr.delete(s["id"])
        ok("Purge complete")
    else:
        print("\n  (dry-run — no changes made)")
    return 0


def run_import(args: argparse.Namespace) -> int:
    """Import a snapshot from an exported JSON file."""
    import json as _json
    from pathlib import Path

    file_path = Path(args.file)
    if not file_path.exists():
        err(f"File not found: {args.file}")
        return 1

    data, problems = read_snapshot_file(file_path)
    if data is None:
        err(f"Cannot parse {args.file}: {problems[0] if problems else 'read failed'}")
        return 1
    if problems:
        err("Invalid snapshot: " + "; ".join(problems))
        return 1

    snap_id = data.get("snapshot_id")
    if not snap_id:
        err("File does not look like a snapshot export (missing snapshot_id)")
        return 1

    # snap_id (attacker-controlled in the imported file) becomes the destination
    # filename. Reject anything that isn't a single safe path component, else
    # "../../etc/evil" would let the write escape the snapshot directory.
    import re as _re
    if snap_id in (".", "..") or not _re.fullmatch(r"[A-Za-z0-9_.-]+", str(snap_id)):
        err(f"Refusing to import: unsafe snapshot_id {snap_id!r}")
        return 1

    store = StateStore(getattr(args, "state_dir", None))
    mgr = SnapshotManager(store)
    dest = mgr.snap_dir / f"{snap_id}.json"

    try:
        from aictl.core.atomicio import atomic_write_text
        atomic_write_text(dest, _json.dumps(data, indent=2))
    except OSError as e:
        err(f"Cannot write snapshot: {e}")
        return 1

    if getattr(args, "restore", False):
        success, msg = mgr.restore(snap_id)
        if not success:
            err(f"Import succeeded but restore failed: {msg}")
            if getattr(args, "json", False):
                print_json({"imported": True, "snapshot_id": snap_id, "restored": False,
                             "restore_error": msg})
            return 1

    if getattr(args, "json", False):
        print_json({"imported": True, "snapshot_id": snap_id,
                     "restored": getattr(args, "restore", False)})
        return 0

    ok(f"Snapshot {snap_id!r} imported")
    if getattr(args, "restore", False):
        ok("State restored from snapshot")
    return 0
