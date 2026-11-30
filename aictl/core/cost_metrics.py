"""Unified cost-reduction metrics across all AIOS optimization levers.

Aggregates estimated USD savings from four independent local state sources
(all read-only, zero network I/O, best-effort when any store is absent):
  1. Semantic cache hits (`sem_cache.db` lifetime_tokens_saved)
  2. Partial KV / prefix cache reuse (`partial_kv_stats.json` reused_tokens)
  3. Cascade routing non-escalated runs (`cascade_stats.json`)
  4. Local vs equivalent cloud inference cost (`metering` store)

Consumed by:
  - Prometheus `/metrics` (`aios_cost_saved_*` and `aios_cost_reduction_ratio`)
  - `aictl tco savings` (human + `--json`)
  - `aiosd` REST API (`/v1/metering` and Web UI dashboard)
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aictl.core.constants import PRICE_PER_MILLION_INPUT, PRICE_PER_MILLION_OUTPUT
from aictl.core.state import resolve_state_dir

# Conservative engineering estimate for local on-prem energy + amortized hardware
# cost per 1M tokens (~$0.15/1M vs ~$2.25/1M blended cloud API rate).
LOCAL_ESTIMATED_USD_PER_MILLION = 0.15

# Estimated USD avoided each time cascade routing answers on the small tier
# without escalating to the complex model (~1,500 blended tokens avoided at
# complex-vs-simple differential).
CASCADE_ESTIMATED_SAVING_PER_AVOIDED_USD = 0.003


@dataclass
class CostReductionSummary:
    """Unified breakdown of estimated cost savings across all AIOS levers."""
    semantic_cache_tokens_saved: int = 0
    semantic_cache_saved_usd: float = 0.0
    partial_kv_tokens_saved: int = 0
    partial_kv_saved_usd: float = 0.0
    cascade_runs_total: int = 0
    cascade_avoided_escalations: int = 0
    cascade_saved_usd: float = 0.0
    metered_tokens_total: int = 0
    cloud_equivalent_usd: float = 0.0
    actual_cost_usd: float = 0.0
    local_vs_cloud_saved_usd: float = 0.0
    total_cost_saved_usd: float = 0.0
    baseline_cost_usd: float = 0.0
    cost_reduction_pct: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_cost_saved_usd": round(self.total_cost_saved_usd, 6),
            "actual_cost_usd": round(self.actual_cost_usd, 6),
            "baseline_cost_usd": round(self.baseline_cost_usd, 6),
            "cost_reduction_pct": round(self.cost_reduction_pct, 2),
            "cost_reduction_ratio": round(self.cost_reduction_pct / 100.0, 4),
            "levers": {
                "semantic_cache": {
                    "tokens_saved": self.semantic_cache_tokens_saved,
                    "saved_usd": round(self.semantic_cache_saved_usd, 6),
                },
                "partial_kv_reuse": {
                    "tokens_saved": self.partial_kv_tokens_saved,
                    "saved_usd": round(self.partial_kv_saved_usd, 6),
                },
                "cascade_routing": {
                    "runs_total": self.cascade_runs_total,
                    "avoided_escalations": self.cascade_avoided_escalations,
                    "saved_usd": round(self.cascade_saved_usd, 6),
                },
                "local_vs_cloud": {
                    "metered_tokens": self.metered_tokens_total,
                    "cloud_equivalent_usd": round(self.cloud_equivalent_usd, 6),
                    "local_estimated_usd": round(self.actual_cost_usd, 6),
                    "saved_usd": round(self.local_vs_cloud_saved_usd, 6),
                },
            },
        }


def compute_cost_reduction(state_dir: Path | None = None) -> CostReductionSummary:
    """Compute unified cost-reduction metrics from local state (read-only, never raises)."""
    resolved = resolve_state_dir(state_dir)
    blended_price = (PRICE_PER_MILLION_INPUT + PRICE_PER_MILLION_OUTPUT) / 2.0
    summary = CostReductionSummary()

    # 1. Semantic cache savings (read-only: skip if DB does not exist yet)
    sem_db = resolved / "sem_cache.db"
    if sem_db.is_file():
        try:
            from aictl.core.sem_cache import SemanticCache
            stats = SemanticCache(db_path=sem_db).stats()
            tokens_saved = int(stats.get("lifetime_tokens_saved", 0) or 0)
            summary.semantic_cache_tokens_saved = tokens_saved
            summary.semantic_cache_saved_usd = (
                tokens_saved / 1_000_000.0 * blended_price
            )
        except Exception:
            pass

    # 2. Partial KV / prefix cache reuse savings
    try:
        from aictl.runtime.partial_kv import load_partial_kv_stats
        pkv = load_partial_kv_stats(resolved)
        reused = int(pkv.get("reused_tokens", 0) or 0)
        summary.partial_kv_tokens_saved = reused
        summary.partial_kv_saved_usd = (
            reused / 1_000_000.0 * PRICE_PER_MILLION_INPUT
        )
    except Exception:
        pass

    # 3. Cascade routing savings (runs served on cheap tier without escalating)
    cascade_path = resolved / "cascade_stats.json"
    if cascade_path.is_file():
        try:
            cdata = json.loads(cascade_path.read_text(encoding="utf-8"))
            if isinstance(cdata, dict):
                runs = max(0, int(cdata.get("total_runs", 0) or 0))
                escalations = max(0, int(cdata.get("escalations", 0) or 0))
                avoided = max(0, runs - escalations)
                summary.cascade_runs_total = runs
                summary.cascade_avoided_escalations = avoided
                summary.cascade_saved_usd = (
                    avoided * CASCADE_ESTIMATED_SAVING_PER_AVOIDED_USD
                )
        except Exception:
            pass

    # 4. Local vs cloud inference delta from metering store
    try:
        from aictl.core.metering import TokenMeter
        buckets = TokenMeter(resolved).list_usage()
        total_prompt = sum(b.prompt_tokens for b in buckets)
        total_completion = sum(b.completion_tokens for b in buckets)
        total_tokens = total_prompt + total_completion
        cloud_usd = (
            total_prompt / 1_000_000.0 * PRICE_PER_MILLION_INPUT
            + total_completion / 1_000_000.0 * PRICE_PER_MILLION_OUTPUT
        )
        local_usd = total_tokens / 1_000_000.0 * LOCAL_ESTIMATED_USD_PER_MILLION
        summary.metered_tokens_total = total_tokens
        summary.cloud_equivalent_usd = cloud_usd
        summary.actual_cost_usd = local_usd
        summary.local_vs_cloud_saved_usd = max(0.0, cloud_usd - local_usd)
    except Exception:
        pass

    summary.total_cost_saved_usd = (
        summary.semantic_cache_saved_usd
        + summary.partial_kv_saved_usd
        + summary.cascade_saved_usd
        + summary.local_vs_cloud_saved_usd
    )
    summary.baseline_cost_usd = summary.actual_cost_usd + summary.total_cost_saved_usd
    if summary.baseline_cost_usd > 0:
        summary.cost_reduction_pct = (
            summary.total_cost_saved_usd / summary.baseline_cost_usd * 100.0
        )
    return summary
