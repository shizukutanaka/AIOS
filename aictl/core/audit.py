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


class AuditLog:
    """Append-only audit log."""

    MAX_SIZE = 10 * 1024 * 1024  # 10MB per file

    def __init__(self, state_dir: Path | None = None):
        """Initialize audit log."""
        self.dir = resolve_state_dir(state_dir) / "audit"
        self.dir.mkdir(parents=True, exist_ok=True)

    def write(self, entry: AuditEntry) -> None:
        """Write."""
        path = self._current_file()
        line = json.dumps(asdict(entry), default=str) + "\n"

        data = line.encode("utf-8")
        with file_lock(self.dir), open(path, "a+b", buffering=0) as f:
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
        for path in sorted(self.dir.glob("audit-*.jsonl"), reverse=True):
            try:
                lines = path.read_text().strip().splitlines()
                for line in reversed(lines):
                    try:
                        data = json.loads(line)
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
        if path.exists() and path.stat().st_size > self.MAX_SIZE:
            ts = int(time.time())
            path = self.dir / f"audit-{date}-{ts}.jsonl"

        return path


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
