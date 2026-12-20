"""Audit log: structured, append-only log for security and compliance.

Records security-relevant events:
  - Model loading/unloading (with digest)
  - Stack apply/down
  - Node join/leave
  - Trust policy violations
  - API key usage
  - Configuration changes
  - Snapshot create/restore

Format: JSON lines (one JSON object per line) in ~/.aios/audit.jsonl
Rotation: new file per day or when size exceeds 10MB
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from aictl.core.filelock import file_lock
from aictl.core.state import resolve_state_dir


@dataclass
class AuditEntry:
    timestamp: float = 0.0
    event: str = ""          # model.loaded | stack.applied | node.joined | trust.violation | ...
    actor: str = ""          # user | system | daemon
    resource: str = ""       # model name | stack name | node ID
    action: str = ""         # create | delete | verify | reject
    outcome: str = ""        # success | failure | warning
    details: dict[str, Any] = field(default_factory=dict)
    node_id: str = ""

    def __post_init__(self) -> None:
        """Set defaults for audit entry."""
        if self.timestamp == 0:
            self.timestamp = time.time()


def _valid_audit_data(data: Any) -> bool:
    """True when a persisted JSON row has the AuditEntry shape.

    Rows are operator-visible compliance evidence. A scalar/array row, or an
    object whose typed fields were corrupted, must be ignored rather than
    either crashing the reader or becoming a synthetic blank entry.
    """
    if not isinstance(data, dict):
        return False
    timestamp = data.get("timestamp", 0.0)
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)) or timestamp <= 0:
        return False
    try:
        if not math.isfinite(float(timestamp)):
            return False
    except OverflowError:
        return False
    for key in ("event", "actor", "resource", "action", "outcome"):
        if not isinstance(data.get(key), str):
            return False
    if "node_id" in data and not isinstance(data["node_id"], str):
        return False
    if "details" in data and not isinstance(data["details"], dict):
        return False
    return True


class AuditLog:
    """Append-only audit log."""

    MAX_SIZE = 10 * 1024 * 1024  # 10MB per file

    def __init__(self, state_dir: Path | None = None):
        """Initialize audit log."""
        self.dir = resolve_state_dir(state_dir) / "audit"
        self.dir.mkdir(parents=True, exist_ok=True)

    def write(self, entry: AuditEntry) -> None:
        """Write."""
        line = json.dumps(asdict(entry), default=str) + "\n"

        data = line.encode("utf-8")
        with file_lock(self.dir):
            path = self._current_file()
            with open(path, "a+b", buffering=0) as f:
                end = f.seek(0, 2)
                if end:
                    f.seek(-1, 2)
                    if f.read(1) != b"\n":
                        data = b"\n" + data
                try:
                    if f.write(data) != len(data):
                        raise OSError("short audit log write")
                except OSError:
                    f.truncate(end)
                    raise

    def read(self, n: int = 50, event_filter: str = "") -> list[AuditEntry]:
        """Read the last N entries, optionally filtered by event type."""
        entries: list[AuditEntry] = []
        with file_lock(self.dir):
            for path in sorted(self.dir.glob("audit-*.jsonl"),
                               key=self._read_order_key, reverse=True):
                try:
                    lines = path.read_text().strip().splitlines()
                    for line in reversed(lines):
                        try:
                            data = json.loads(line)
                            if not _valid_audit_data(data):
                                continue
                            if event_filter and data.get("event", "") != event_filter:
                                continue
                            entries.append(AuditEntry(**{
                                k: v for k, v in data.items()
                                if k in AuditEntry.__dataclass_fields__
                            }))
                            if len(entries) >= n:
                                return entries
                        except (json.JSONDecodeError, TypeError):
                            pass  # best-effort; failure is non-critical
                except OSError:
                    pass  # best-effort; failure is non-critical
        return entries

    def _current_file(self) -> Path:
        """Execute current file."""
        date = time.strftime("%Y-%m-%d")
        path = self.dir / f"audit-{date}.jsonl"

        # Rotate if too large
        try:
            if path.exists() and path.stat().st_size > self.MAX_SIZE:
                try:
                    path.rename(self._next_rotated_file(date))
                except FileNotFoundError:
                    pass
        except OSError:
            pass

        return path

    def _next_rotated_file(self, date: str) -> Path:
        prefix = f"audit-{date}-"
        highest = 0
        for existing in self.dir.glob(f"{prefix}*.jsonl"):
            sequence = existing.name[len(prefix):-len(".jsonl")]
            if sequence.isdigit():
                highest = max(highest, int(sequence))
        sequence = max(int(time.time()), highest + 1)
        path = self.dir / f"{prefix}{sequence}.jsonl"
        while path.exists():
            sequence += 1
            path = self.dir / f"{prefix}{sequence}.jsonl"
        return path

    @staticmethod
    def _read_order_key(path: Path) -> tuple[int, str, int, int]:
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0
        stem = path.name[len("audit-"):-len(".jsonl")]
        parts = stem.split("-")
        if len(parts) < 3:
            return (mtime_ns, "", 0, 0)
        date = "-".join(parts[:3])
        if len(parts) == 3:
            return (mtime_ns, date, 1, 0)
        sequence = 0
        if len(parts) == 4 and parts[3].isdigit():
            sequence = int(parts[3])
        return (mtime_ns, date, 0, sequence)


# Convenience functions
_log: AuditLog | None = None


def get_audit_log(state_dir: Path | None = None) -> AuditLog:
    """Get audit log, recreating the cached singleton if the caller asks for
    a different directory than it currently points at.

    A call with state_dir=None must resolve to (and cache-check against)
    resolve_state_dir(), not "whatever the cache already happens to hold" --
    the previous `state_dir is not None and ...` guard treated None as "no
    opinion, reuse the cache as-is", so a call with an explicit directory
    followed by a later call with state_dir=None would keep writing to the
    FIRST (possibly since-deleted) directory instead of falling back to the
    default. That silently misdirects/loses audit entries for any process
    that legitimately switches between an explicit state dir and the
    default one (e.g. tests, or a long-lived daemon serving multiple
    --state-dir values).
    """
    global _log
    resolved = resolve_state_dir(state_dir)
    if _log is None or _log.dir.parent != resolved:
        _log = AuditLog(state_dir)
    return _log


def audit(event: str, resource: str = "", action: str = "",
          outcome: str = "success", actor: str = "system",
          state_dir: Path | None = None, **details: Any) -> None:
    """Write an audit entry."""
    log = get_audit_log(state_dir)
    log.write(AuditEntry(
        event=event, resource=resource, action=action,
        outcome=outcome, actor=actor, details=details,
    ))
