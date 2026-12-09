"""Prometheus /metrics endpoint for aiosd.

Exposes AI OS metrics in Prometheus text format so that:
  1. OTel Collector can scrape aiosd directly
  2. Prometheus can scrape without OTel
  3. Grafana Agent/Alloy can scrape

Metric naming follows OTel GenAI SemConv where applicable.
"""

from __future__ import annotations

import time
from typing import Any

from aictl.metrics.slo import read_psi
from aictl.runtime.adapters import get_adapter
from aictl.core.config import load_config
from aictl.core.state import StateStore


def generate_metrics_text(store: StateStore) -> str:
    """Generate Prometheus text format metrics."""
    lines: list[str] = []

    config = load_config(store.dir)
    node = store.load_node()
    stacks = store.load_stacks()

    # Node info
    _gauge(lines, "aios_node_info", "Node information",
           1, {"node_id": node.node_id, "profile": node.profile,
               "hostname": node.hostname, "version": node.version})
    _gauge(lines, "aios_node_gpu_count", "Number of GPUs", node.gpu_count)
    _gauge(lines, "aios_node_vram_total_mb", "Total VRAM in MB", node.vram_total_mb)
    _gauge(lines, "aios_node_ram_total_mb", "Total RAM in MB", node.ram_total_mb)
    _gauge(lines, "aios_stacks_active", "Active stacks", len(stacks))

    # PSI
    psi = read_psi()
    _gauge(lines, "aios_psi_memory_some_avg10", "Memory pressure some avg10 percent", psi.memory_some_avg10)
    _gauge(lines, "aios_psi_memory_full_avg10", "Memory pressure full avg10 percent", psi.memory_full_avg10)
    _gauge(lines, "aios_psi_memory_some_avg60", "Memory pressure some avg60 percent", psi.memory_some_avg60)
    _gauge(lines, "aios_psi_cpu_some_avg10", "CPU pressure some avg10 percent", psi.cpu_some_avg10)
    _gauge(lines, "aios_psi_io_some_avg10", "IO pressure some avg10 percent", psi.io_some_avg10)

    # Engine metrics
    endpoints = config.engines.to_dict()
    for engine_name, endpoint in endpoints.items():
        adapter = get_adapter(engine_name, endpoint)
        if not adapter:
            continue

        try:
            health = adapter.health()
            reachable = 1 if health.reachable else 0
            _gauge(lines, "aios_engine_reachable", "Engine reachable",
                   reachable, {"engine": engine_name})
            _gauge(lines, "aios_engine_health_latency_ms", "Health check latency ms",
                   round(health.latency_ms, 1), {"engine": engine_name})

            if health.reachable:
                ready = 1 if health.status == "READY" else 0
                _gauge(lines, "aios_engine_ready", "Engine ready state",
                       ready, {"engine": engine_name})

                metrics = adapter.scrape_metrics()
                labels = {"engine": engine_name}

                _gauge(lines, "gen_ai_server_time_to_first_token_p95_ms",
                       "TTFT p95 in milliseconds", metrics.ttft_ms_p95, labels)
                _gauge(lines, "gen_ai_server_time_per_output_token_p95_ms",
                       "ITL p95 in milliseconds", metrics.itl_ms_p95, labels)
                _gauge(lines, "aios_inference_throughput_tokens_per_sec",
                       "Token generation throughput", metrics.tokens_per_sec, labels)
                _gauge(lines, "aios_inference_queue_depth",
                       "Pending requests", metrics.queue_depth, labels)
                _gauge(lines, "aios_inference_active_requests",
                       "Active requests", metrics.active_requests, labels)
                _gauge(lines, "aios_inference_error_rate",
                       "Error rate", metrics.error_rate, labels)
                _gauge(lines, "aios_inference_kv_cache_utilization",
                       "KV cache utilization ratio", metrics.kv_cache_utilization, labels)
                _gauge(lines, "aios_inference_vram_used_mb",
                       "VRAM used in MB", metrics.vram_used_mb, labels)

        except Exception:
            _gauge(lines, "aios_engine_reachable", "Engine reachable",
                   0, {"engine": engine_name})

    # Models
    models = store.list_models()
    _gauge(lines, "aios_models_registered", "Number of registered models", len(models))

    # ── Value-prop metrics ────────────────────────────────────────────
    # The headline claims (cache savings, cost avoided, tokens metered) that
    # peers (LiteLLM/Portkey/Helicone) expose as counters — emitted here so
    # dashboards can *prove* the ROI instead of asserting it. All best-effort:
    # a failure in any block must not break the /metrics endpoint.
    _emit_value_prop_metrics(lines, store.dir)

    return "\n".join(lines) + "\n"


def _emit_value_prop_metrics(lines: list[str], state_dir: Any = None) -> None:
    """Emit cache-savings, cost-avoided, and metering counters (best-effort)."""
    from aictl.core.constants import PRICE_PER_MILLION_INPUT, PRICE_PER_MILLION_OUTPUT
    # Cache responses avoid both prompt re-send and generation; blend the two.
    blended_price_per_million = (PRICE_PER_MILLION_INPUT + PRICE_PER_MILLION_OUTPUT) / 2

    # Semantic cache: lifetime savings (the core "30-50% cost cut" claim).
    try:
        from aictl.core.sem_cache import get_default_cache
        stats = get_default_cache().stats()
        tokens_saved = int(stats.get("lifetime_tokens_saved", 0) or 0)
        cost_saved_usd = tokens_saved / 1_000_000 * blended_price_per_million
        _gauge(lines, "aios_cache_entries",
               "Semantic cache entries", int(stats.get("entries", 0) or 0))
        _counter(lines, "aios_cache_hits_total",
                 "Lifetime semantic cache hits", int(stats.get("lifetime_hits", 0) or 0))
        _counter(lines, "aios_cache_tokens_saved_total",
                 "Lifetime tokens served from cache (not re-inferred)", tokens_saved)
        _counter(lines, "aios_cache_cost_saved_usd_total",
                 "Estimated USD saved by cache hits", round(cost_saved_usd, 6))
        _gauge(lines, "aios_cache_hit_rate",
               "Session cache hit rate (0-1)", stats.get("session_hit_rate", 0.0))
    except Exception:
        pass  # cache DB may be absent; skip silently

    # Metering: tokens and cost attributed across tenants/keys.
    try:
        from aictl.core.metering import TokenMeter
        meter = TokenMeter(state_dir)
        buckets = meter.list_usage()
        total_tokens = sum(b.total_tokens for b in buckets)
        total_prompt = sum(b.prompt_tokens for b in buckets)
        total_completion = sum(b.completion_tokens for b in buckets)
        metered_cost = (total_prompt / 1_000_000 * PRICE_PER_MILLION_INPUT
                        + total_completion / 1_000_000 * PRICE_PER_MILLION_OUTPUT)
        _counter(lines, "aios_tokens_metered_total",
                 "Total tokens metered across all entities", total_tokens)
        _counter(lines, "aios_cost_metered_usd_total",
                 "Estimated USD cost of metered tokens", round(metered_cost, 6))
        _gauge(lines, "aios_metered_entities",
               "Number of metered tenants/keys", len(buckets))

        rejections = meter.rejection_stats()
        _counter(lines, "aios_metering_record_rejections_total",
                 "Total metering records rejected before writing",
                 rejections["total"])
        by_reason = "aios_metering_record_rejections_by_reason_total"
        help_text = "Metering records rejected before writing by validation reason"
        lines.append(f"# HELP {by_reason} {help_text}")
        lines.append(f"# TYPE {by_reason} counter")
        for reason, count in sorted(rejections["reasons"].items()):
            lines.append(f'{by_reason}{{reason="{_escape_label(reason)}"}} {count}')

        # Legacy minute-window evidence: how many entities are currently
        # enforcing against an incomplete rebuilt window, and how many log
        # events quarantine charged against those windows. Counts only —
        # no entity identifiers, like the rejection aggregate above.
        _gauge(lines, "aios_metering_legacy_minute_windows_incomplete",
               "Entities whose current per-minute window is incomplete legacy evidence",
               sum(1 for b in buckets if not b.minute_window_complete))
        _gauge(lines, "aios_metering_legacy_minute_quarantined_events",
               "Log events quarantined in entities' current legacy minute windows",
               sum(b.minute_window_quarantined_events for b in buckets))
        # The same quarantined events broken down by the validation each
        # failed, aggregated across entities like the total above. Labels
        # come from the closed _QUARANTINE_REASONS set in metering, so
        # cardinality is bounded and no event value can leak into a label.
        by_reason = "aios_metering_legacy_minute_quarantined_events_by_reason"
        lines.append(f"# HELP {by_reason} "
                     "Log events quarantined in legacy minute windows by validation failed")
        lines.append(f"# TYPE {by_reason} gauge")
        reason_totals: dict[str, int] = {}
        for b in buckets:
            for reason, count in b.minute_window_quarantine_reasons.items():
                reason_totals[reason] = reason_totals.get(reason, 0) + count
        for reason, count in sorted(reason_totals.items()):
            lines.append(f'{by_reason}{{reason="{_escape_label(reason)}"}} {count}')
    except Exception:
        pass  # metering store may be empty; skip silently

    # Guard: scan/block counts derived from perf records.
    try:
        from aictl.core.perf import summary as perf_summary
        g = perf_summary().get("guard", {})
        if g:
            _counter(lines, "aios_guard_scans_total",
                     "Total aictl guard scan invocations", int(g.get("count", 0)))
            _counter(lines, "aios_guard_blocks_total",
                     "Guard scans that detected PII or violated policy (non-zero exit)",
                     int(g.get("failures", 0)))
    except Exception:
        pass

    # Guard: lifetime PII redaction count (IMPROVEMENTS.md item J — the last
    # value-prop counter that wasn't emitted yet). Only tallies `aictl guard
    # scan --redact` invocations today (the CLI is the only call site with a
    # resolvable state dir); the MCP guard tool doesn't thread one through.
    try:
        import json as _json
        from aictl.core.guard import _guard_stats_path
        _gs = _json.loads(_guard_stats_path().read_text())
        _counter(lines, "aios_guard_redactions_total",
                 "Lifetime count of PII items redacted by `aictl guard scan --redact`",
                 int(_gs.get("total_redactions", 0) or 0))
    except Exception:
        pass  # stats file absent until the first --redact scan

    # Cascade routing: escalation counters from persistent stats file.
    try:
        import json as _json

        from aictl.core.state import resolve_state_dir
        _cs = _json.loads((resolve_state_dir() / "cascade_stats.json").read_text())
        _counter(lines, "aios_route_cascade_runs_total",
                 "Total cascade routing invocations", int(_cs.get("total_runs", 0)))
        _counter(lines, "aios_route_cascade_escalations_total",
                 "Cascade routes that escalated from simple to complex model",
                 int(_cs.get("escalations", 0)))
    except Exception:
        pass  # stats file absent until first cascade run

    # Unified cost-reduction metrics across semantic cache, partial KV, cascade, and local-vs-cloud.
    try:
        from aictl.core.cost_metrics import compute_cost_reduction
        cr = compute_cost_reduction()
        _counter(lines, "aios_cost_saved_usd_total",
                 "Total estimated USD saved across all AIOS optimization levers",
                 round(cr.total_cost_saved_usd, 6))
        _gauge(lines, "aios_cost_reduction_ratio",
               "Estimated fraction of baseline inference cost saved (0.0-1.0)",
               round(cr.cost_reduction_pct / 100.0, 4))
        _counter(lines, "aios_partial_kv_reused_tokens_total",
                 "Estimated input tokens reused via partial KV cache chunk matching",
                 cr.partial_kv_tokens_saved)
        lines.append("# HELP aios_cost_saved_by_lever_usd_total Estimated USD saved broken down by optimization lever")
        lines.append("# TYPE aios_cost_saved_by_lever_usd_total counter")
        for lever_name, lever_val in (
            ("semantic_cache", cr.semantic_cache_saved_usd),
            ("partial_kv_reuse", cr.partial_kv_saved_usd),
            ("cascade_routing", cr.cascade_saved_usd),
            ("local_vs_cloud", cr.local_vs_cloud_saved_usd),
        ):
            lines.append(
                f'aios_cost_saved_by_lever_usd_total{{lever="{lever_name}"}} {round(lever_val, 6)}'
            )
    except Exception:
        pass

    # Fair-share queue stats (only emitted when opt-in FairQueue has activity).
    try:
        from aictl.core.fair_scheduler import get_default_fair_queue
        fq = get_default_fair_queue().stats()
        if fq.get("queued_total", 0) > 0 or fq.get("active", 0) > 0:
            _gauge(lines, "aios_fair_queue_waiting",
                   "Current requests waiting in the fair-share queue",
                   fq["waiting"])
            _gauge(lines, "aios_fair_queue_active",
                   "Current in-flight requests holding a fair-share queue slot",
                   fq["active"])
            _counter(lines, "aios_fair_queue_timeouts_total",
                     "Total requests timed out in the fair-share queue",
                     fq["timed_out_total"])
    except Exception:
        pass


def _escape_label(v: Any) -> str:
    """Escape a Prometheus label value (\\, ", and newline) per the text format."""
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _gauge(lines: list[str], name: str, help_text: str,
           value: Any, labels: dict[str, str] | None = None) -> None:
    """Execute gauge."""
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} gauge")
    if labels:
        label_str = ",".join(f'{k}="{_escape_label(v)}"' for k, v in labels.items())
        lines.append(f"{name}{{{label_str}}} {value}")
    else:
        lines.append(f"{name} {value}")


def _counter(lines: list[str], name: str, help_text: str,
             value: Any, labels: dict[str, str] | None = None) -> None:
    """Emit a Prometheus counter (monotonic; convention: _total suffix)."""
    lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} counter")
    if labels:
        label_str = ",".join(f'{k}="{_escape_label(v)}"' for k, v in labels.items())
        lines.append(f"{name}{{{label_str}}} {value}")
    else:
        lines.append(f"{name} {value}")
