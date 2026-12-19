"""Optional MCP session persistence for multi-step agent workflows (IMPROVEMENTS.md item N-3).

The MCP server (`aictl/mcp_server.py`) remains completely stateless by default:
clients that never pass a `sessionId` or call `session/*` methods cause zero
disk I/O and see byte-identical behavior.

When a client opts in via `session/create`, `session/resume`, `session/get`,
`session/set`, `session/close`, `session/list`, or passes
`params._meta.sessionId` on `tools/call`:
  - Sessions are persisted atomically as JSON files under
    `<state_dir>/mcp_sessions/<session_id>.json` with mode `0o600`.
  - Session IDs are strictly validated (`^[a-zA-Z0-9_-]{1,64}$`) to prevent path
    traversal.
  - Each session carries a bounded tool-call history (last 50 calls, metadata
    only — never raw arguments or secret payloads) and an arbitrary `context`
    dict for multi-step agent state.
  - Sessions expire after `ttl_seconds` (default 24h) and expired sessions are
    treated as missing and pruned on list/load.
"""

from __future__ import annotations

import json
import math
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from aictl.core.atomicio import atomic_write_text
from aictl.core.state import resolve_state_dir

DEFAULT_MCP_SESSION_TTL = 86_400  # 24 hours
MAX_MCP_SESSION_HISTORY = 50
_VALID_SESSION_ID = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def validate_session_id(session_id: str) -> str:
    """Validate and return a safe session ID; raises ValueError if invalid."""
    if not isinstance(session_id, str) or not _VALID_SESSION_ID.match(session_id):
        raise ValueError(
            "Invalid sessionId: must be 1-64 ASCII letters, digits, '_' or '-'"
        )
    return session_id


@dataclass
class MCPSession:
    """Persisted state for one MCP client session."""
    session_id: str
    created_at: float = 0.0
    updated_at: float = 0.0
    ttl_seconds: int = DEFAULT_MCP_SESSION_TTL
    protocol_version: str = ""
    client_info: dict[str, Any] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        now = time.time()
        if self.created_at <= 0:
            self.created_at = now
        if self.updated_at <= 0:
            self.updated_at = self.created_at

    def is_expired(self, now: float | None = None) -> bool:
        if self.ttl_seconds <= 0:
            return False
        ref = time.time() if now is None else now
        return (ref - self.updated_at) > self.ttl_seconds

    def to_summary(self) -> dict[str, Any]:
        return {
            "sessionId": self.session_id,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "ttlSeconds": self.ttl_seconds,
            "protocolVersion": self.protocol_version,
            "contextKeys": sorted(self.context.keys()),
            "historyCount": len(self.history),
        }


class MCPSessionStore:
    """Atomic JSON-file store for MCP sessions under `<state_dir>/mcp_sessions/`."""

    def __init__(self, state_dir: Path | None = None) -> None:
        self._state_dir = state_dir

    @property
    def dir(self) -> Path:
        return resolve_state_dir(self._state_dir) / "mcp_sessions"

    def _path(self, session_id: str) -> Path:
        safe = validate_session_id(session_id)
        return self.dir / f"{safe}.json"

    def create(
        self,
        *,
        session_id: str | None = None,
        protocol_version: str = "",
        client_info: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
        ttl_seconds: int = DEFAULT_MCP_SESSION_TTL,
    ) -> MCPSession:
        sid = validate_session_id(session_id) if session_id else f"mcp-{secrets.token_hex(12)}"
        ttl = max(1, int(ttl_seconds))
        session = MCPSession(
            session_id=sid,
            ttl_seconds=ttl,
            protocol_version=protocol_version,
            client_info=dict(client_info) if isinstance(client_info, dict) else {},
            context=dict(context) if isinstance(context, dict) else {},
        )
        self.save(session)
        return session

    def save(self, session: MCPSession) -> None:
        validate_session_id(session.session_id)
        session.updated_at = time.time()
        if len(session.history) > MAX_MCP_SESSION_HISTORY:
            session.history = session.history[-MAX_MCP_SESSION_HISTORY:]
        self.dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            self._path(session.session_id),
            json.dumps(asdict(session), indent=2, default=str),
            mode=0o600,
        )

    def load(self, session_id: str) -> MCPSession | None:
        try:
            path = self._path(session_id)
        except ValueError:
            return None
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None

            # asdict(MCPSession) writes exact JSON types. Coercing strings with
            # float()/int() would silently turn a malformed persisted value
            # into a valid one, and NaN timestamps make every expiry comparison
            # false — which re-opens the expiry guard forever. Treat those
            # records as unusable instead of repairing them in memory.
            def finite_time(value: Any) -> bool:
                if (isinstance(value, bool)
                        or not isinstance(value, (int, float)) or value <= 0):
                    return False
                try:
                    # Epoch timestamps are floating-point values. An integer so
                    # large that it cannot enter that domain is corrupt input,
                    # not a valid historical writer shape.
                    return math.isfinite(float(value))
                except OverflowError:
                    return False

            stored_id = data.get("session_id", session_id)
            created_at = data.get("created_at", 0.0)
            updated_at = data.get("updated_at", 0.0)
            ttl_seconds = data.get("ttl_seconds", DEFAULT_MCP_SESSION_TTL)
            protocol_version = data.get("protocol_version", "")
            if (not isinstance(stored_id, str)
                    or not finite_time(created_at)
                    or not finite_time(updated_at)
                    or isinstance(ttl_seconds, bool)
                    or not isinstance(ttl_seconds, int)
                    or ttl_seconds <= 0
                    or not isinstance(protocol_version, str)):
                return None
            validate_session_id(stored_id)

            session = MCPSession(
                session_id=stored_id,
                created_at=created_at,
                updated_at=updated_at,
                ttl_seconds=ttl_seconds,
                protocol_version=protocol_version,
                client_info=data.get("client_info", {}) if isinstance(data.get("client_info"), dict) else {},
                context=data.get("context", {}) if isinstance(data.get("context"), dict) else {},
                history=data.get("history", []) if isinstance(data.get("history"), list) else [],
            )
        except Exception:
            return None

        if session.is_expired():
            self.delete(session_id)
            return None
        return session

    def set_context(self, session_id: str, updates: dict[str, Any]) -> MCPSession | None:
        session = self.load(session_id)
        if session is None:
            return None
        for k, v in updates.items():
            if v is None:
                session.context.pop(str(k), None)
            else:
                session.context[str(k)] = v
        self.save(session)
        return session

    def record_tool_call(
        self,
        session_id: str,
        tool_name: str,
        *,
        is_error: bool = False,
        duration_ms: float = 0.0,
    ) -> bool:
        """Append a tool-call summary to an existing session (best-effort)."""
        session = self.load(session_id)
        if session is None:
            return False
        session.history.append({
            "tool": tool_name,
            "timestamp": time.time(),
            "isError": bool(is_error),
            "durationMs": round(duration_ms, 2),
        })
        self.save(session)
        return True

    def delete(self, session_id: str) -> bool:
        try:
            path = self._path(session_id)
        except ValueError:
            return False
        if path.is_file():
            try:
                path.unlink()
                return True
            except OSError:
                return False
        return False

    def list_sessions(self) -> list[MCPSession]:
        """Return all non-expired sessions, pruning expired ones."""
        if not self.dir.is_dir():
            return []
        sessions: list[MCPSession] = []
        for path in sorted(self.dir.glob("*.json")):
            sid = path.stem
            sess = self.load(sid)
            if sess is not None:
                sessions.append(sess)
        sessions.sort(key=lambda s: s.updated_at, reverse=True)
        return sessions
