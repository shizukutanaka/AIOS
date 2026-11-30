"""Partial KV cache reuse — CacheBlend-style chunk-level warm tracking & ordering.

Closes IMPROVEMENTS.md item B's remaining gap (partial-prefix / cache-aware RAG
reuse) without external dependencies or engine-internal modifications.

How it works:
  1. Tracks per-endpoint, model-scoped warm chunk fingerprints in a bounded,
     TTL'd LRU (same lifecycle model as `prefix_route.PrefixRouteTracker`).
  2. `reorder_for_reuse()` orders retrieved RAG chunks so that already-warm
     chunks appear *first* in deterministic canonical order, maximizing the
     contiguous KV prefix that vLLM / SGLang can reuse across queries that
     share subsets of retrieved documents.
  3. `score_endpoint()` / `best_endpoint()` score partial chunk overlap across
     endpoints, computing reusable tokens and estimated avoided prefill cost.
  4. Persists lightweight lifetime counters (`partial_kv_stats.json`) so
     Prometheus and `aictl tco savings` can report partial KV reuse savings.

Opt-in via `Config.partial_kv_reuse_enabled` (default False = true no-op).
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aictl.core.atomicio import atomic_write_text
from aictl.core.constants import PRICE_PER_MILLION_INPUT
from aictl.core.state import resolve_state_dir

PARTIAL_KV_TTL_SECONDS = 300
PARTIAL_KV_LRU_CAPACITY = 2000
PARTIAL_KV_STATS_FILE = "partial_kv_stats.json"


def _estimate_tokens(text: str) -> int:
    """Rough char-to-token estimate (~4 chars/token) for stdlib-only accounting."""
    stripped = text.strip()
    if not stripped:
        return 0
    return max(1, (len(stripped) + 3) // 4)


def chunk_fingerprint(chunk: str, model: str = "") -> str:
    """Stable model-scoped SHA-256 prefix for a normalized text chunk."""
    normalized = " ".join(chunk.split())
    payload = f"{model}\x00{normalized}".encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()[:16]


def split_prompt_chunks(prompt: str, min_chunk_chars: int = 48) -> list[str]:
    """Split a multi-section prompt (e.g. RAG context joined by `---` or blank lines)
    into candidate chunks for partial KV overlap scoring."""
    if not prompt or len(prompt) < min_chunk_chars:
        return []
    raw_parts = [p.strip() for p in prompt.split("\n\n---\n\n")]
    if len(raw_parts) == 1:
        raw_parts = [p.strip() for p in prompt.split("\n\n")]
    return [p for p in raw_parts if len(p) >= min_chunk_chars]


@dataclass(frozen=True)
class PartialKVMatch:
    """Partial KV cache reuse evaluation for one endpoint."""
    endpoint: str
    reuse_ratio: float
    warm_chunks: int
    total_chunks: int
    reusable_tokens: int
    total_tokens: int
    prefix_contiguous_tokens: int
    estimated_saved_usd: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "endpoint": self.endpoint,
            "reuse_ratio": round(self.reuse_ratio, 4),
            "warm_chunks": self.warm_chunks,
            "total_chunks": self.total_chunks,
            "reusable_tokens": self.reusable_tokens,
            "total_tokens": self.total_tokens,
            "prefix_contiguous_tokens": self.prefix_contiguous_tokens,
            "estimated_saved_usd": round(self.estimated_saved_usd, 6),
        }


class PartialKVCache:
    """Thread-safe per-endpoint TTL'd chunk tracker for partial KV cache reuse."""

    def __init__(
        self,
        ttl_seconds: int = PARTIAL_KV_TTL_SECONDS,
        capacity: int = PARTIAL_KV_LRU_CAPACITY,
    ) -> None:
        self._ttl = max(1, int(ttl_seconds))
        self._capacity = max(1, int(capacity))
        self._lock = threading.RLock()
        self._endpoints: dict[str, OrderedDict[str, float]] = {}
        self._lookups = 0
        self._hits = 0
        self._reused_tokens = 0
        self._total_tokens = 0
        self._reordered_requests = 0

    def _evict_expired_locked(self, bucket: OrderedDict[str, float], now: float) -> None:
        cutoff = now - self._ttl
        while bucket:
            first_key = next(iter(bucket))
            if bucket[first_key] < cutoff:
                bucket.popitem(last=False)
            else:
                break

    def record_chunks(
        self,
        endpoint: str,
        chunks: list[str],
        *,
        model: str = "",
        state_dir: Path | None = None,
        persist: bool = False,
    ) -> int:
        """Record chunks as warm in `endpoint`'s KV cache. Returns count recorded."""
        if not endpoint or not chunks:
            return 0
        now = time.time()
        recorded = 0
        with self._lock:
            bucket = self._endpoints.setdefault(endpoint, OrderedDict())
            self._evict_expired_locked(bucket, now)
            for chunk in chunks:
                if not chunk or not chunk.strip():
                    continue
                fp = chunk_fingerprint(chunk, model)
                bucket[fp] = now
                bucket.move_to_end(fp)
                recorded += 1
            while len(bucket) > self._capacity:
                bucket.popitem(last=False)
        if persist and recorded > 0:
            self.save_stats(state_dir)
        return recorded

    def _is_warm_locked(self, endpoint: str, fp: str, now: float) -> bool:
        bucket = self._endpoints.get(endpoint)
        if not bucket:
            return False
        ts = bucket.get(fp)
        if ts is None or (now - ts) > self._ttl:
            return False
        return True

    def _is_warm_anywhere_locked(self, fp: str, now: float) -> bool:
        for ep in self._endpoints:
            if self._is_warm_locked(ep, fp, now):
                return True
        return False

    def score_endpoint(
        self,
        endpoint: str,
        chunks: list[str],
        *,
        model: str = "",
    ) -> PartialKVMatch:
        """Compute partial KV cache reuse ratio for `chunks` on `endpoint`."""
        valid_chunks = [c for c in chunks if c and c.strip()]
        if not endpoint or not valid_chunks:
            return PartialKVMatch(
                endpoint=endpoint, reuse_ratio=0.0, warm_chunks=0,
                total_chunks=len(valid_chunks), reusable_tokens=0,
                total_tokens=0, prefix_contiguous_tokens=0,
                estimated_saved_usd=0.0,
            )

        now = time.time()
        warm_chunks = 0
        reusable_tokens = 0
        total_tokens = 0
        prefix_contiguous_tokens = 0
        still_prefix = True

        with self._lock:
            bucket = self._endpoints.get(endpoint)
            if bucket is not None:
                self._evict_expired_locked(bucket, now)
            for chunk in valid_chunks:
                tok = _estimate_tokens(chunk)
                total_tokens += tok
                fp = chunk_fingerprint(chunk, model)
                if self._is_warm_locked(endpoint, fp, now):
                    warm_chunks += 1
                    reusable_tokens += tok
                    if still_prefix:
                        prefix_contiguous_tokens += tok
                else:
                    still_prefix = False

        reuse_ratio = (reusable_tokens / total_tokens) if total_tokens > 0 else 0.0
        saved_usd = (reusable_tokens / 1_000_000.0) * PRICE_PER_MILLION_INPUT
        return PartialKVMatch(
            endpoint=endpoint,
            reuse_ratio=reuse_ratio,
            warm_chunks=warm_chunks,
            total_chunks=len(valid_chunks),
            reusable_tokens=reusable_tokens,
            total_tokens=total_tokens,
            prefix_contiguous_tokens=prefix_contiguous_tokens,
            estimated_saved_usd=saved_usd,
        )

    def best_endpoint(
        self,
        endpoints: list[str],
        chunks: list[str],
        *,
        model: str = "",
        count: bool = True,
        state_dir: Path | None = None,
        persist: bool = False,
    ) -> PartialKVMatch | None:
        """Return the endpoint with highest partial KV reuse (> 0), or None."""
        valid_chunks = [c for c in chunks if c and c.strip()]
        if not endpoints or not valid_chunks:
            return None

        best: PartialKVMatch | None = None
        for ep in endpoints:
            match = self.score_endpoint(ep, valid_chunks, model=model)
            if match.reuse_ratio > 0 and (
                best is None or match.reuse_ratio > best.reuse_ratio
            ):
                best = match

        if count:
            total_tok = sum(_estimate_tokens(c) for c in valid_chunks)
            with self._lock:
                self._lookups += 1
                self._total_tokens += total_tok
                if best is not None:
                    self._hits += 1
                    self._reused_tokens += best.reusable_tokens
            if persist:
                self.save_stats(state_dir)

        return best

    def reorder_for_reuse(
        self,
        chunks: list[str],
        *,
        model: str = "",
        endpoint: str = "",
        preserve_first: bool = False,
    ) -> tuple[list[str], int]:
        """CacheBlend-style canonical ordering: place warm chunks first in
        deterministic fingerprint order so repeated RAG queries share the
        longest contiguous KV prefix.

        Returns `(reordered_chunks, warm_chunk_count)`.
        """
        if len(chunks) <= 1:
            return list(chunks), 0

        head: list[str] = []
        working = list(chunks)
        if preserve_first:
            head = [working[0]]
            working = working[1:]

        now = time.time()
        warm: list[tuple[str, str]] = []
        cold: list[str] = []

        with self._lock:
            for chunk in working:
                fp = chunk_fingerprint(chunk, model)
                is_warm = (
                    self._is_warm_locked(endpoint, fp, now)
                    if endpoint
                    else self._is_warm_anywhere_locked(fp, now)
                )
                if is_warm:
                    warm.append((fp, chunk))
                else:
                    cold.append(chunk)
            if warm:
                self._reordered_requests += 1

        # Canonical order for warm chunks maximizes shared prefix across queries
        warm.sort(key=lambda item: item[0])
        reordered = head + [c for _, c in warm] + cold
        return reordered, len(warm)

    def stats(self) -> dict[str, Any]:
        """Return in-process partial KV reuse statistics."""
        with self._lock:
            hit_rate = (self._hits / self._lookups) if self._lookups > 0 else 0.0
            reuse_ratio = (
                self._reused_tokens / self._total_tokens
                if self._total_tokens > 0
                else 0.0
            )
            saved_usd = (
                self._reused_tokens / 1_000_000.0
            ) * PRICE_PER_MILLION_INPUT
            return {
                "lookups": self._lookups,
                "hits": self._hits,
                "hit_rate": round(hit_rate, 4),
                "reused_tokens": self._reused_tokens,
                "total_tokens": self._total_tokens,
                "reuse_ratio": round(reuse_ratio, 4),
                "reordered_requests": self._reordered_requests,
                "estimated_saved_usd": round(saved_usd, 6),
                "endpoints_tracked": len(self._endpoints),
            }

    def save_stats(self, state_dir: Path | None = None) -> None:
        """Persist cumulative partial KV reuse stats atomically (best-effort)."""
        try:
            path = resolve_state_dir(state_dir) / PARTIAL_KV_STATS_FILE
            existing = load_partial_kv_stats(state_dir)
            current = self.stats()
            merged = {
                "lookups": max(int(existing.get("lookups", 0)), int(current["lookups"])),
                "hits": max(int(existing.get("hits", 0)), int(current["hits"])),
                "reused_tokens": max(
                    int(existing.get("reused_tokens", 0)),
                    int(current["reused_tokens"]),
                ),
                "total_tokens": max(
                    int(existing.get("total_tokens", 0)),
                    int(current["total_tokens"]),
                ),
                "reordered_requests": max(
                    int(existing.get("reordered_requests", 0)),
                    int(current["reordered_requests"]),
                ),
                "updated_at": time.time(),
            }
            merged["estimated_saved_usd"] = round(
                (merged["reused_tokens"] / 1_000_000.0) * PRICE_PER_MILLION_INPUT,
                6,
            )
            atomic_write_text(path, json.dumps(merged, indent=2))
        except Exception:
            pass

    def clear(self) -> None:
        """Reset all in-memory state."""
        with self._lock:
            self._endpoints.clear()
            self._lookups = 0
            self._hits = 0
            self._reused_tokens = 0
            self._total_tokens = 0
            self._reordered_requests = 0


def load_partial_kv_stats(state_dir: Path | None = None) -> dict[str, Any]:
    """Read persisted partial KV reuse stats, or return zeroes if absent/corrupt."""
    path = resolve_state_dir(state_dir) / PARTIAL_KV_STATS_FILE
    if not path.is_file():
        return {
            "lookups": 0,
            "hits": 0,
            "reused_tokens": 0,
            "total_tokens": 0,
            "reordered_requests": 0,
            "estimated_saved_usd": 0.0,
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {
                "lookups": 0,
                "hits": 0,
                "reused_tokens": 0,
                "total_tokens": 0,
                "reordered_requests": 0,
                "estimated_saved_usd": 0.0,
            }
        reused = int(data.get("reused_tokens", 0) or 0)
        return {
            "lookups": int(data.get("lookups", 0) or 0),
            "hits": int(data.get("hits", 0) or 0),
            "reused_tokens": reused,
            "total_tokens": int(data.get("total_tokens", 0) or 0),
            "reordered_requests": int(data.get("reordered_requests", 0) or 0),
            "estimated_saved_usd": round(
                (reused / 1_000_000.0) * PRICE_PER_MILLION_INPUT, 6
            ),
        }
    except Exception:
        return {
            "lookups": 0,
            "hits": 0,
            "reused_tokens": 0,
            "total_tokens": 0,
            "reordered_requests": 0,
            "estimated_saved_usd": 0.0,
        }


_default_partial_kv: PartialKVCache | None = None
_default_partial_kv_lock = threading.Lock()


def get_default_partial_kv() -> PartialKVCache:
    """Return the process-wide default PartialKVCache instance."""
    global _default_partial_kv
    with _default_partial_kv_lock:
        if _default_partial_kv is None:
            _default_partial_kv = PartialKVCache()
        return _default_partial_kv


def reset_default_partial_kv() -> None:
    """Reset the default PartialKVCache (for test isolation)."""
    global _default_partial_kv
    with _default_partial_kv_lock:
        _default_partial_kv = None
