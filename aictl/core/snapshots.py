"""Context snapshots: save and restore service state across upgrades.

When upgrading the OS or restarting services, context snapshots preserve:
  - Running stack configurations
  - Model loading state
  - Active endpoint mappings
  - SLO configuration
  - Cluster topology

This enables "upgrade without losing context" from the spec.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from aictl.core.constants import SQLITE_INT64_MAX
from aictl.core.state import StateStore


@dataclass
class Snapshot:
    snapshot_id: str
    created_at: float
    version: str
    node_state: dict[str, Any] = field(default_factory=dict)
    stacks: list[dict[str, Any]] = field(default_factory=list)
    cluster: dict[str, Any] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)
    models: list[dict[str, Any]] = field(default_factory=list)


SNAPSHOT_REQUIRED_FIELDS = ("snapshot_id", "created_at", "version", "stacks", "models")


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, int):
        return True
    return math.isfinite(value)


def _check_field_types(section: dict[str, Any], types: dict[str, Any],
                       label: str, problems: list[str]) -> None:
    for key, expected in types.items():
        if key not in section:
            continue
        value = section[key]
        if expected == "number":
            ok = _is_finite_number(value)
            expected_name = "a number"
        elif expected == "int":
            ok = isinstance(value, int) and not isinstance(value, bool)
            expected_name = "an integer"
        else:
            ok = isinstance(value, expected)
            if isinstance(expected, tuple):
                expected_name = "/".join(t.__name__ for t in expected)
            else:
                expected_name = expected.__name__
        if not ok:
            problems.append(
                f"{label}.{key} must be {expected_name}, got {type(value).__name__}")


def validate_snapshot_data(data: Any) -> list[str]:
    """Structural validation for a snapshot bundle.

    A snapshot is imported and restored, not merely displayed: accepting a
    malformed object here can rewrite node/cluster/config state before the
    restore discovers the bad shape. The checks are deliberately structural —
    unknown keys remain forward-compatible, but known containers and scalar
    fields must have the shapes restore depends on.
    """
    if not isinstance(data, dict):
        return [f"Snapshot root must be a JSON object, got {type(data).__name__}"]

    problems: list[str] = []
    for field_name in SNAPSHOT_REQUIRED_FIELDS:
        if field_name not in data:
            problems.append(f"Missing required field: {field_name!r}")

    if "snapshot_id" in data and (
            not isinstance(data["snapshot_id"], str) or not data["snapshot_id"].strip()):
        problems.append("Field 'snapshot_id' must be a non-empty string")
    if "created_at" in data and not _is_finite_number(data["created_at"]):
        problems.append("Field 'created_at' must be a finite number")
    if "version" in data and not isinstance(data["version"], str):
        problems.append("Field 'version' must be a string")

    for field_name in ("stacks", "models"):
        if field_name not in data:
            continue
        value = data[field_name]
        if not isinstance(value, list):
            problems.append(f"Field '{field_name}' must be a list")
            continue
        bad = [str(i) for i, item in enumerate(value) if not isinstance(item, dict)]
        if bad:
            problems.append(
                f"Field '{field_name}' entries must be objects (bad indices: "
                f"{', '.join(bad[:5])})")

    for field_name in ("node_state", "cluster", "config"):
        if field_name in data and not isinstance(data[field_name], dict):
            problems.append(f"Field '{field_name}' must be an object")

    node_state = data.get("node_state")
    if isinstance(node_state, dict):
        _check_field_types(node_state, {
            "node_id": str, "hostname": str, "profile": str, "version": str,
            "mode": str, "initialized_at": "number",
            "gpu_count": "int", "vram_total_mb": "int", "ram_total_mb": "int",
        }, "node_state", problems)

    if isinstance(data.get("stacks"), list):
        for i, entry in enumerate(data["stacks"]):
            if isinstance(entry, dict):
                _check_field_types(entry, {
                    "name": str, "file": str, "status": str,
                    "applied_at": "number", "services": list,
                }, f"stacks[{i}]", problems)
                services = entry.get("services")
                if isinstance(services, list):
                    bad_services = [str(j) for j, service in enumerate(services)
                                    if not isinstance(service, dict)]
                    if bad_services:
                        problems.append(
                            f"stacks[{i}].services entries must be objects "
                            f"(bad indices: {', '.join(bad_services[:5])})")

    if isinstance(data.get("models"), list):
        for i, entry in enumerate(data["models"]):
            if isinstance(entry, dict):
                _check_field_types(entry, {
                    "id": str, "name": str, "digest": str, "format": str,
                    "signer": str, "status": str, "size_bytes": "int",
                    "registered_at": "number", "signed": (bool, int),
                }, f"models[{i}]", problems)
                signed = entry.get("signed")
                if isinstance(signed, int) and signed not in (0, 1):
                    problems.append(f"models[{i}].signed must be 0 or 1")

    cluster = data.get("cluster")
    if isinstance(cluster, dict):
        _check_field_types(cluster, {
            "mode": str, "leader_id": str, "join_token": str, "peers": list,
        }, "cluster", problems)
        peers = cluster.get("peers")
        if isinstance(peers, list):
            bad_peers = [str(i) for i, peer in enumerate(peers) if not isinstance(peer, dict)]
            if bad_peers:
                problems.append(
                    "cluster.peers entries must be objects (bad indices: "
                    f"{', '.join(bad_peers[:5])}")
            for i, peer in enumerate(peers):
                if isinstance(peer, dict):
                    _check_field_types(peer, {
                        "node_id": str, "hostname": str, "address": str,
                        "role": str, "status": str, "port": "int",
                        "paired_at": "number", "last_seen": "number",
                    }, f"cluster.peers[{i}]", problems)

    return problems


def read_snapshot_file(path: Path) -> tuple[Any | None, list[str]]:
    """Read and structurally validate a snapshot JSON file.

    Returns ``(data, problems)``. Parse/IO failures return ``data=None``; a
    parsed but invalid document is returned alongside its problems so the
    validate command can report them without guessing at the document type.
    """
    try:
        text = path.read_text()
    except OSError as e:
        return None, [f"Cannot read snapshot: {e}"]
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        return None, [f"Snapshot is not valid JSON: {e}"]
    except RecursionError:
        return None, ["Snapshot JSON is too deeply nested"]
    return data, validate_snapshot_data(data)


class SnapshotManager:
    """Manage context snapshots for safe upgrades."""

    def __init__(self, store: StateStore):
        """Initialize snapshot manager."""
        self.store = store
        self.snap_dir = store.dir / "snapshots"
        self.snap_dir.mkdir(parents=True, exist_ok=True)

    def create(self, label: str = "") -> Snapshot:
        """Create a full state snapshot."""
        import re
        import uuid
        snap_id = f"{int(time.time())}_{uuid.uuid4().hex[:6]}"
        if label:
            # The label is prepended to snap_id, which becomes the snapshot's
            # filename. A raw label like "../../etc/passwd" would let the write
            # escape snap_dir (path traversal). Restrict to a safe charset so the
            # id can only ever be a single path component.
            safe_label = re.sub(r"[^A-Za-z0-9_.-]", "_", label).strip("._-") or "snap"
            snap_id = f"{safe_label}_{snap_id}"

        node = self.store.load_node()
        stacks = self.store.load_stacks()
        models = self.store.list_models()

        # Load cluster state if exists
        cluster_path = self.store.dir / "cluster.json"
        cluster = {}
        if cluster_path.exists():
            try:
                loaded_cluster = json.loads(cluster_path.read_text())
                if isinstance(loaded_cluster, dict):
                    cluster = loaded_cluster
            except (json.JSONDecodeError, RecursionError):
                pass  # best-effort; failure is non-critical

        # Load config if exists
        config_path = self.store.dir / "config.json"
        config = {}
        if config_path.exists():
            try:
                loaded_config = json.loads(config_path.read_text())
                if isinstance(loaded_config, dict):
                    config = loaded_config
            except (json.JSONDecodeError, RecursionError):
                pass  # best-effort; failure is non-critical

        snap = Snapshot(
            snapshot_id=snap_id,
            created_at=time.time(),
            version=node.version,
            node_state=asdict(node),
            stacks=[asdict(s) for s in stacks],
            cluster=cluster,
            config=config,
            models=models,
        )

        # Write snapshot
        snap_path = self.snap_dir / f"{snap_id}.json"
        from aictl.core.atomicio import atomic_write_text
        atomic_write_text(snap_path, json.dumps(asdict(snap), indent=2, default=str))

        return snap

    def list_snapshots(self) -> list[dict[str, Any]]:
        """List all available snapshots."""
        snaps: list[dict[str, Any]] = []
        for f in sorted(self.snap_dir.glob("*.json"), reverse=True):
            try:
                data = json.loads(f.read_text())
                if not isinstance(data, dict):
                    continue
                stacks = data.get("stacks", [])
                models = data.get("models", [])
                snap_id = data.get("snapshot_id", f.stem)
                created_at = data.get("created_at", 0)
                version = data.get("version", "")
                snaps.append({
                    "id": snap_id if isinstance(snap_id, str) else f.stem,
                    "created_at": created_at if _is_finite_number(created_at) else 0,
                    "version": version if isinstance(version, str) else "",
                    "stacks": len(stacks) if isinstance(stacks, list) else 0,
                    "models": len(models) if isinstance(models, list) else 0,
                    "size_bytes": f.stat().st_size,
                })
            except (json.JSONDecodeError, OSError, RecursionError):
                pass  # best-effort; failure is non-critical
        return snaps

    def restore(self, snapshot_id: str) -> tuple[bool, str]:
        """Restore state from a snapshot."""
        snap_path = self._find_snapshot(snapshot_id)
        if not snap_path:
            return False, f"Snapshot not found: {snapshot_id}"

        data, problems = read_snapshot_file(snap_path)
        if data is None:
            return False, problems[0] if problems else "Failed to read snapshot"
        if problems:
            return False, "Invalid snapshot: " + "; ".join(problems)

        # Build every dataclass and numeric conversion before touching live
        # state. The previous implementation restored node state first and only
        # then discovered malformed stacks/models, so a bad bundle both crashed
        # and left a partially-restored node behind.
        from aictl.core.state import NodeState, StackEntry
        try:
            ns = None
            if "node_state" in data:
                ns_data = data["node_state"]
                ns = NodeState(**{
                    k: v for k, v in ns_data.items()
                    if k in NodeState.__dataclass_fields__
                })

            entries = []
            for s in data["stacks"]:
                entries.append(StackEntry(**{
                    k: v for k, v in s.items()
                    if k in StackEntry.__dataclass_fields__
                }))

            model_rows = []
            for m in data["models"]:
                size_bytes = int(m.get("size_bytes", 0) or 0)
                if size_bytes < 0 or size_bytes > SQLITE_INT64_MAX:
                    raise ValueError("model size_bytes outside SQLite INTEGER range")
                registered_at = float(m.get("registered_at", 0) or 0)
                if not math.isfinite(registered_at):
                    raise ValueError("model registered_at must be finite")
                model_rows.append({
                    "model_id": m.get("id", ""),
                    "name": m.get("name", ""),
                    "digest": m.get("digest", ""),
                    "size_bytes": size_bytes,
                    "fmt": m.get("format", "gguf"),
                    "signed": bool(m.get("signed", 0)),
                    "signer": m.get("signer", ""),
                    "registered_at": registered_at,
                    "status": m.get("status", "available"),
                })
        except (TypeError, ValueError, OverflowError) as e:
            return False, f"Invalid snapshot: {e}"

        if ns is not None:
            self.store.save_node(ns)
        self.store.save_stacks(entries)

        # Restore cluster/config atomically: these are live state files, not
        # passthrough copies, so a crash mid-restore must not truncate them.
        from aictl.core.atomicio import atomic_write_text
        if data.get("cluster"):
            atomic_write_text(self.store.dir / "cluster.json",
                              json.dumps(data["cluster"], indent=2))
        if data.get("config"):
            atomic_write_text(self.store.dir / "config.json",
                              json.dumps(data["config"], indent=2))

        for row in model_rows:
            self.store.register_model(**row)

        return True, f"Restored from snapshot: {snapshot_id}"

    def delete(self, snapshot_id: str) -> bool:
        """Delete."""
        snap_path = self._find_snapshot(snapshot_id)
        if snap_path:
            snap_path.unlink()
            return True
        return False

    def _find_snapshot(self, snapshot_id: str) -> Path | None:
        """Find snapshot file by ID (exact or prefix match)."""
        # Snapshot IDs are filenames here, so a caller-supplied id must not
        # become a path. Without this, "../x" read (restore) or deleted
        # (delete) a JSON file outside snap_dir.
        if (not isinstance(snapshot_id, str) or not snapshot_id
                or "/" in snapshot_id or "\\" in snapshot_id
                or "\x00" in snapshot_id):
            return None

        try:
            base = self.snap_dir.resolve()
        except (OSError, RuntimeError):
            return None

        def contained(path: Path) -> Path | None:
            try:
                resolved = path.resolve()
                if resolved.is_relative_to(base) and resolved.is_file():
                    return resolved
            except (OSError, RuntimeError):
                pass
            return None

        exact = self.snap_dir / f"{snapshot_id}.json"
        if exact.exists():
            return contained(exact)

        # Prefix match
        for f in self.snap_dir.glob("*.json"):
            if f.stem.startswith(snapshot_id):
                resolved = contained(f)
                if resolved is not None:
                    return resolved
        return None
