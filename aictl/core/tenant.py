"""Multi-tenant isolation: workload classes with resource limits.

Provides tenant-level isolation for enterprise deployments:
  - Tenant classes (regulated, standard, dev) with different resource limits
  - cgroup-based CPU/memory/GPU isolation
  - Network namespace separation (future: NetworkPolicy generation)
  - Audit logging per tenant
  - Rate limiting per tenant via API keys

Based on enterprise spec section 5 (tenant-class.regulated.yaml).
"""

from __future__ import annotations

import collections
import json
import threading
import time

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aictl.core.validation import finite_number


@dataclass
class TenantClass:
    name: str                    # regulated | standard | dev
    max_gpu_slices: int = 1      # Max MIG slices or full GPUs
    max_memory_gb: int = 32      # Max RAM allocation
    max_vram_gb: int = 24        # Max VRAM allocation
    max_models: int = 3          # Max concurrent models
    max_requests_per_min: int = 60
    max_tokens_per_min: int = 100000
    allow_internet: bool = True  # Network egress
    require_signed_models: bool = False
    audit_level: str = "standard"  # minimal | standard | detailed
    namespace: str = ""          # K8s namespace (empty = default)
    priority: int = 1            # Scheduling priority (higher = more important)


# Pre-defined tenant classes
TENANT_CLASSES: dict[str, TenantClass] = {
    "regulated": TenantClass(
        name="regulated",
        max_gpu_slices=2,
        max_memory_gb=64,
        max_vram_gb=80,
        max_models=5,
        max_requests_per_min=1000,
        max_tokens_per_min=500000,
        allow_internet=False,
        require_signed_models=True,
        audit_level="detailed",
        namespace="regulated",
        priority=10,
    ),
    "standard": TenantClass(
        name="standard",
        max_gpu_slices=1,
        max_memory_gb=32,
        max_vram_gb=24,
        max_models=3,
        max_requests_per_min=120,
        max_tokens_per_min=200000,
        allow_internet=True,
        require_signed_models=False,
        audit_level="standard",
        namespace="default",
        priority=5,
    ),
    "dev": TenantClass(
        name="dev",
        max_gpu_slices=1,
        max_memory_gb=16,
        max_vram_gb=8,
        max_models=1,
        max_requests_per_min=30,
        max_tokens_per_min=50000,
        allow_internet=True,
        require_signed_models=False,
        audit_level="minimal",
        namespace="dev",
        priority=1,
    ),
}


@dataclass
class Tenant:
    id: str
    name: str
    tenant_class: str = "standard"
    api_key_ids: list[str] = field(default_factory=list)
    active_models: list[str] = field(default_factory=list)
    total_requests: int = 0
    total_tokens: int = 0


VALID_AUDIT_LEVELS = ("minimal", "standard", "detailed")

# Events that represent security/policy/egress decisions and must be recorded
# even when a tenant's audit_level is "minimal".
_SECURITY_AUDIT_PREFIXES = (
    "trust.", "guard.", "fairshare.", "proxy.cloud_fallback",
)


def get_tenant_class(name: str) -> TenantClass:
    """Get tenant class."""
    return TENANT_CLASSES.get(name, TENANT_CLASSES["standard"])


def get_tenant_audit_level(tenant: dict[str, Any] | None) -> str:
    """Resolve the effective audit_level for a tenant record (or None -> standard)."""
    if tenant is None:
        return "standard"
    tc = get_tenant_class(tenant.get("tenant_class", "standard"))
    return tc.audit_level if tc.audit_level in VALID_AUDIT_LEVELS else "standard"


def should_audit_event(audit_level: str, event: str,
                       outcome: str = "success") -> bool:
    """Decide whether an event should be written at the given tenant audit_level.

    - minimal  (dev):       security/policy/egress events and failures/warnings only;
                            suppresses routine successful proxy.request entries.
    - standard (standard):  routine proxy.request + all security/policy events;
                            suppresses verbose per-completion detail records.
    - detailed (regulated): everything, including per-completion/embedding metadata.
    """
    level = audit_level if audit_level in VALID_AUDIT_LEVELS else "standard"
    if level == "detailed":
        return True
    if outcome != "success" or event.startswith(_SECURITY_AUDIT_PREFIXES):
        return True
    if level == "minimal":
        return False
    # standard: log routine request auth, skip verbose completion/embedding records
    return event not in ("proxy.completion", "proxy.embedding")


class TenantRateLimiter:
    """Per-tenant sliding-window rate limiter (requests/min and tokens/min).

    Thread-safe. Uses a deque to track timestamps within the last 60 seconds.
    Call check() before routing a request; call record() after the request
    completes to track tokens consumed.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # tenant_id → deque of (timestamp, tokens) for the sliding window
        self._windows: dict[str, collections.deque] = collections.defaultdict(
            lambda: collections.deque()
        )

    def _evict(self, window: collections.deque, now: float) -> None:
        """Remove entries older than 60 seconds."""
        cutoff = now - 60.0
        while window and window[0][0] < cutoff:
            window.popleft()

    def check(self, tenant_id: str, tenant_class: str, tokens_requested: int = 0) -> bool:
        """Return True if the request is within quota, False if it should be rejected."""
        tc = get_tenant_class(tenant_class)
        now = time.monotonic()
        with self._lock:
            window = self._windows[tenant_id]
            self._evict(window, now)
            req_count = len(window)
            token_count = sum(t for _, t in window)
            if req_count >= tc.max_requests_per_min:
                return False
            if tokens_requested and token_count + tokens_requested > tc.max_tokens_per_min:
                return False
            return True

    def record(self, tenant_id: str, tokens_used: int = 0) -> None:
        """Record a completed request and its token usage."""
        now = time.monotonic()
        with self._lock:
            window = self._windows[tenant_id]
            self._evict(window, now)
            window.append((now, tokens_used))


# Module-level singleton, consulted by the proxy's _check_auth/_meter_tokens
# (see registry_path/load_registry/find_tenant_by_key_id below for how a
# request's API key resolves to a tenant in the first place).
_default_limiter: TenantRateLimiter | None = None


def get_rate_limiter() -> TenantRateLimiter:
    """Return the module-level TenantRateLimiter singleton."""
    global _default_limiter
    if _default_limiter is None:
        _default_limiter = TenantRateLimiter()
    return _default_limiter


def registry_path(state_dir: Path | None = None) -> Path:
    """Path to the tenant registry JSON. Single source of truth for both the
    `aictl tenant` CLI and the proxy's tenant-lookup-by-API-key path — they
    must agree on where tenants live."""
    if state_dir:
        return Path(state_dir) / "tenants.json"
    from aictl.core.state import resolve_state_dir
    return resolve_state_dir() / "tenants.json"


def load_registry(path: Path) -> dict[str, Any]:
    """Load the tenant registry, degrading to {} on any corruption.

    Guards a non-object root (list/scalar): a corrupt or hand-edited registry
    must never crash a live request in the proxy's hot path — the same V7
    "persisted-state must load defensively" invariant applied everywhere else.
    """
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}

    registry: dict[str, Any] = {}
    for tenant_id, record in data.items():
        if not isinstance(record, dict) or not isinstance(record.get("id"), str) or not record["id"]:
            continue
        clean = dict(record)
        if not isinstance(clean.get("name"), str):
            clean["name"] = clean["id"]
        if not isinstance(clean.get("tenant_class"), str):
            clean["tenant_class"] = "standard"
        created_at = clean.get("created_at", 0)
        if not finite_number(created_at):
            clean["created_at"] = 0
        if "api_key_ids" in clean:
            key_ids = clean.get("api_key_ids")
            clean["api_key_ids"] = (
                [key_id for key_id in key_ids if isinstance(key_id, str)]
                if isinstance(key_ids, list) else []
            )
        registry[tenant_id] = clean
    return registry


def find_tenant_by_key_id(state_dir: Path | None, key_id: str) -> dict[str, Any] | None:
    """Find the tenant record (if any) that has `key_id` in its api_key_ids.

    Returns None when the key isn't linked to any tenant — the proxy then
    falls back to per-API-key limiting only (unchanged pre-existing behavior),
    since tenant-class limiting is an additional, opt-in layer on top.
    """
    if not key_id:
        return None
    for record in load_registry(registry_path(state_dir)).values():
        if not isinstance(record, dict):
            continue
        if key_id in record.get("api_key_ids", []):
            return record
    return None


def generate_k8s_namespace(tenant: Tenant) -> dict[str, Any]:
    """Generate K8s Namespace with resource quotas for a tenant."""
    tc = get_tenant_class(tenant.tenant_class)

    ns = {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": tc.namespace or f"aios-{tenant.id}",
            "labels": {
                "aios.tenant": tenant.id,
                "aios.tenant-class": tc.name,
            },
        },
    }

    quota = {
        "apiVersion": "v1",
        "kind": "ResourceQuota",
        "metadata": {
            "name": f"aios-quota-{tenant.id}",
            "namespace": tc.namespace or f"aios-{tenant.id}",
        },
        "spec": {
            "hard": {
                "requests.cpu": str(tc.max_gpu_slices * 8),
                "requests.memory": f"{tc.max_memory_gb}Gi",
                "limits.cpu": str(tc.max_gpu_slices * 16),
                "limits.memory": f"{tc.max_memory_gb * 2}Gi",
                "requests.nvidia.com/gpu": str(tc.max_gpu_slices),
            },
        },
    }

    resources = [ns, quota]

    # Network policy for regulated tenants
    if not tc.allow_internet:
        resources.append({
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {
                "name": f"aios-deny-egress-{tenant.id}",
                "namespace": tc.namespace or f"aios-{tenant.id}",
            },
            "spec": {
                "podSelector": {},
                "policyTypes": ["Egress"],
                "egress": [
                    {
                        "to": [{"namespaceSelector": {"matchLabels": {"aios.tenant": tenant.id}}}],
                    },
                    {
                        "to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}}}],
                        "ports": [{"port": 53, "protocol": "UDP"}, {"port": 53, "protocol": "TCP"}],
                    },
                ],
            },
        })

    return {"apiVersion": "v1", "kind": "List", "items": resources}


def generate_cgroup_limits(tenant: Tenant) -> dict[str, str]:
    """Generate cgroup v2 resource limits for local (non-K8s) mode."""
    tc = get_tenant_class(tenant.tenant_class)
    return {
        "MemoryMax": f"{tc.max_memory_gb}G",
        "CPUQuota": f"{tc.max_gpu_slices * 400}%",
        "IOWeight": str(min(tc.priority * 20, 100)),
        "TasksMax": str(tc.max_models * 100 + 200),
    }
