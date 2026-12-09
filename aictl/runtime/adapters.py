"""Engine adapters: scrape metrics and health from inference engines.

Each adapter knows how to:
  1. Check health of the engine
  2. List loaded models
  3. Scrape inference metrics (TTFT, TPOT, queue, KV cache)
  4. Report engine state (READY, DEGRADED, etc.)

vLLM exposes Prometheus metrics at /metrics.
Ollama exposes a REST API at /api/*.
SGLang exposes OpenAI-compatible /v1/* and /metrics.
LMDeploy, TensorRT-LLM (trtllm-serve), and LM Studio expose OpenAI-compatible
/v1/* only (no Prometheus metrics contract) — opt-in engines, never probed
unless a user configures a URL (IMPROVEMENTS.md item D).
"""

from __future__ import annotations

from typing import Any

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from aictl.core.constants import (
    OLLAMA_DEFAULT_URL, SGLANG_DEFAULT_URL, VLLM_DEFAULT_URL,
    LMDEPLOY_DEFAULT_URL, TRT_LLM_DEFAULT_URL, LM_STUDIO_DEFAULT_URL,
)
from aictl.metrics.slo import InferenceMetrics

# Probe failure counter — silent errors during engine discovery.
# Check via: adapters.probe_failures
_probe_failures: list[str] = []
_MAX_PROBE_LOG = 50


def _note_probe_error(engine: str, endpoint: str, error: Exception) -> None:
    """Record a probe failure for later diagnosis (e.g., doctor --deep)."""
    msg = f"{engine}:{endpoint}: {type(error).__name__}"
    _probe_failures.append(msg)
    if len(_probe_failures) > _MAX_PROBE_LOG:
        del _probe_failures[: len(_probe_failures) - _MAX_PROBE_LOG]


@dataclass
class EngineHealth:
    engine: str             # vllm | sglang | ollama | trt-llm
    endpoint: str
    reachable: bool = False
    status: str = "OFFLINE"  # PENDING | WARMING | READY | DEGRADED | DRAINING | OFFLINE | BLOCKED
    models: list[str] = field(default_factory=list)
    version: str = ""
    error: str = ""
    latency_ms: float = 0.0  # health check latency


def _http_get(url: str, timeout: int = 5) -> tuple[int, str]:
    """Simple HTTP GET, returns (status_code, body)."""
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode()
            return resp.status, body
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:
        return 0, str(e)


# ══════════════════════════════════════════════════════════
#  vLLM adapter
# ══════════════════════════════════════════════════════════

class VLLMAdapter:
    """Adapter for vLLM OpenAI-compatible server."""

    def __init__(self, endpoint: str = VLLM_DEFAULT_URL):
        """Initialize vLLM adapter."""
        self.endpoint = endpoint.rstrip("/")

    def health(self) -> EngineHealth:
        """Health."""
        h = EngineHealth(engine="vllm", endpoint=self.endpoint)
        t0 = time.monotonic()
        code, body = _http_get(f"{self.endpoint}/health")
        h.latency_ms = (time.monotonic() - t0) * 1000

        if code == 200:
            h.reachable = True
            h.status = "READY"
        elif code > 0:
            h.reachable = True
            h.status = "DEGRADED"
            h.error = f"HTTP {code}"
        else:
            h.error = body[:200]
            return h

        # Get models. The except is deliberately wider than JSONDecodeError:
        # a body that is valid JSON of the wrong shape (top-level array,
        # non-object items) raises AttributeError/TypeError on .get — that is
        # the same "unusable probe response" class and must be noted, not
        # raised, or one engine's odd response aborts discovery for all.
        code, body = _http_get(f"{self.endpoint}/v1/models")
        if code == 200:
            try:
                data = json.loads(body)
                h.models = [m.get("id", "") for m in data.get("data", [])]
            except (json.JSONDecodeError, KeyError, AttributeError, TypeError) as _e:
                _note_probe_error("probe", "", _e)  # logged, not raised

        # Get version
        code, body = _http_get(f"{self.endpoint}/version")
        if code == 200:
            try:
                h.version = json.loads(body).get("version", "")
            except (json.JSONDecodeError, KeyError, AttributeError, TypeError) as _e:
                _note_probe_error("probe", "", _e)  # logged, not raised

        return h

    def scrape_metrics(self) -> InferenceMetrics:
        """Scrape Prometheus metrics from vLLM /metrics endpoint."""
        m = InferenceMetrics(engine="vllm", timestamp=time.time())
        code, body = _http_get(f"{self.endpoint}/metrics")
        if code != 200:
            return m

        m.ttft_ms_p50 = _prom_histogram_quantile(body, "vllm:time_to_first_token_seconds", 0.5) * 1000
        m.ttft_ms_p95 = _prom_histogram_quantile(body, "vllm:time_to_first_token_seconds", 0.95) * 1000
        m.ttft_ms_p99 = _prom_histogram_quantile(body, "vllm:time_to_first_token_seconds", 0.99) * 1000
        m.itl_ms_p50 = _prom_histogram_quantile(body, "vllm:time_per_output_token_seconds", 0.5) * 1000
        m.itl_ms_p95 = _prom_histogram_quantile(body, "vllm:time_per_output_token_seconds", 0.95) * 1000
        m.tpot_ms = m.itl_ms_p50

        m.queue_depth = int(_prom_gauge(body, "vllm:num_requests_waiting"))
        m.active_requests = int(_prom_gauge(body, "vllm:num_requests_running"))

        gpu_used = _prom_gauge(body, "vllm:kv_cache_usage_perc")
        m.kv_cache_utilization = gpu_used

        # tokens/sec from generation throughput
        m.tokens_per_sec = _prom_gauge(body, "vllm:avg_generation_throughput_toks_per_s")

        # Prefix cache (v1 engine, v0.18+): record the hit rate in its own
        # field — must NOT clobber m.model (the model name used for telemetry).
        cache_queries = _prom_gauge(body, "vllm:prefix_cache_queries")
        cache_hits = _prom_gauge(body, "vllm:prefix_cache_hits")
        if cache_queries > 0:
            m.prefix_cache_hit_rate = cache_hits / cache_queries

        return m


# ══════════════════════════════════════════════════════════
#  Ollama adapter
# ══════════════════════════════════════════════════════════

class OllamaAdapter:
    """Adapter for Ollama local inference server."""

    def __init__(self, endpoint: str = OLLAMA_DEFAULT_URL):
        """Initialize Ollama adapter."""
        self.endpoint = endpoint.rstrip("/")

    def health(self) -> EngineHealth:
        """Health."""
        h = EngineHealth(engine="ollama", endpoint=self.endpoint)
        t0 = time.monotonic()
        code, body = _http_get(f"{self.endpoint}/api/tags")
        h.latency_ms = (time.monotonic() - t0) * 1000

        if code == 200:
            h.reachable = True
            h.status = "READY"
            try:
                data = json.loads(body)
                h.models = [m.get("name", "") for m in data.get("models", [])]
            except (json.JSONDecodeError, KeyError, AttributeError, TypeError) as _e:
                _note_probe_error("probe", "", _e)  # logged, not raised
        elif code > 0:
            h.reachable = True
            h.status = "DEGRADED"
            h.error = f"HTTP {code}"
        else:
            h.error = body[:200]

        # Ollama version
        code, body = _http_get(f"{self.endpoint}/api/version")
        if code == 200:
            try:
                h.version = json.loads(body).get("version", "")
            except (json.JSONDecodeError, KeyError, AttributeError, TypeError) as _e:
                _note_probe_error("probe", "", _e)  # logged, not raised

        return h

    def scrape_metrics(self) -> InferenceMetrics:
        """Ollama doesn't expose Prometheus metrics — return basic status."""
        m = InferenceMetrics(engine="ollama", timestamp=time.time())

        # Check running models via /api/ps
        code, body = _http_get(f"{self.endpoint}/api/ps")
        if code == 200:
            try:
                data = json.loads(body)
                models = data.get("models", [])
                m.active_requests = len(models)
                for model in models:
                    vram = model.get("size_vram", 0)
                    m.vram_used_mb += vram // (1024 * 1024)
            except (json.JSONDecodeError, KeyError, AttributeError, TypeError) as _e:
                _note_probe_error("probe", "", _e)  # logged, not raised

        return m


# ══════════════════════════════════════════════════════════
#  SGLang adapter
# ══════════════════════════════════════════════════════════

class SGLangAdapter:
    """Adapter for SGLang server."""

    def __init__(self, endpoint: str = SGLANG_DEFAULT_URL):
        """Initialize SGLang adapter."""
        self.endpoint = endpoint.rstrip("/")

    def health(self) -> EngineHealth:
        """Health."""
        h = EngineHealth(engine="sglang", endpoint=self.endpoint)
        t0 = time.monotonic()
        code, body = _http_get(f"{self.endpoint}/health")
        h.latency_ms = (time.monotonic() - t0) * 1000

        if code == 200:
            h.reachable = True
            h.status = "READY"
        elif code > 0:
            h.reachable = True
            h.status = "DEGRADED"
            h.error = f"HTTP {code}"
        else:
            h.error = body[:200]
            return h

        # Models
        code, body = _http_get(f"{self.endpoint}/v1/models")
        if code == 200:
            try:
                data = json.loads(body)
                h.models = [m.get("id", "") for m in data.get("data", [])]
            except (json.JSONDecodeError, KeyError, AttributeError, TypeError) as _e:
                _note_probe_error("probe", "", _e)  # logged, not raised

        return h

    def scrape_metrics(self) -> InferenceMetrics:
        """Scrape metrics."""
        m = InferenceMetrics(engine="sglang", timestamp=time.time())
        code, body = _http_get(f"{self.endpoint}/metrics")
        if code != 200:
            return m

        # The prefix has varied by version (see SGLANG_METRIC_PREFIXES), so each
        # metric is looked up under whichever one this engine actually emits.
        def name(suffix: str) -> str:
            return _sglang_metric(body, suffix)

        def seen(suffix: str) -> bool:
            return _metric_present(body, name(suffix))

        for suffix in ("time_to_first_token_seconds", "time_per_output_token_seconds",
                       "num_requests_waiting", "num_requests_running"):
            if not seen(suffix):
                m.missing_metrics.append(f"sglang_{suffix}")

        m.ttft_ms_p95 = _prom_histogram_quantile(body, name("time_to_first_token_seconds"), 0.95) * 1000
        m.itl_ms_p95 = _prom_histogram_quantile(body, name("time_per_output_token_seconds"), 0.95) * 1000
        m.queue_depth = int(_prom_gauge(body, name("num_requests_waiting")))
        m.active_requests = int(_prom_gauge(body, name("num_requests_running")))
        # sglang_cache_hit_rate is a prefix-cache HIT RATE. It used to be stored
        # in kv_cache_utilization, which the router reads as "how full is the
        # cache": a healthy 95% hit rate looked like a 95%-full cache and got the
        # engine flagged kv_cache_exhausted. SGLang's own utilization metric is
        # left unread rather than guessed, so kv_cache_utilization stays 0.0.
        m.prefix_cache_hit_rate = _prom_gauge(body, name("cache_hit_rate"))

        return m


# ══════════════════════════════════════════════════════════
#  LMDeploy adapter (IMPROVEMENTS.md item D)
# ══════════════════════════════════════════════════════════

class LMDeployAdapter:
    """Adapter for LMDeploy's (TurboMind) OpenAI-compatible api_server.

    Opt-in only: never probed unless a user sets engines.lmdeploy (see
    constants.LMDEPLOY_DEFAULT_URL / EngineEndpoints.to_dict()).
    """

    def __init__(self, endpoint: str = LMDEPLOY_DEFAULT_URL):
        """Initialize LMDeploy adapter."""
        self.endpoint = endpoint.rstrip("/")

    def health(self) -> EngineHealth:
        """Health."""
        h = EngineHealth(engine="lmdeploy", endpoint=self.endpoint)
        t0 = time.monotonic()
        code, body = _http_get(f"{self.endpoint}/health")
        h.latency_ms = (time.monotonic() - t0) * 1000

        if code == 200:
            h.reachable = True
            h.status = "READY"
        elif code > 0:
            h.reachable = True
            h.status = "DEGRADED"
            h.error = f"HTTP {code}"
        else:
            h.error = body[:200]
            return h

        code, body = _http_get(f"{self.endpoint}/v1/models")
        if code == 200:
            try:
                data = json.loads(body)
                h.models = [m.get("id", "") for m in data.get("data", [])]
            except (json.JSONDecodeError, KeyError, AttributeError, TypeError) as _e:
                _note_probe_error("probe", "", _e)  # logged, not raised

        return h

    def scrape_metrics(self) -> InferenceMetrics:
        """LMDeploy's api_server has no documented Prometheus endpoint —
        return basic status, matching OllamaAdapter's honest fallback rather
        than guessing at metric names."""
        return InferenceMetrics(engine="lmdeploy", timestamp=time.time())


# ══════════════════════════════════════════════════════════
#  TensorRT-LLM adapter (IMPROVEMENTS.md item D)
# ══════════════════════════════════════════════════════════

class TensorRTLLMAdapter:
    """Adapter for NVIDIA TensorRT-LLM's `trtllm-serve` OpenAI-compatible
    endpoint. Opt-in only (see LMDeployAdapter docstring)."""

    def __init__(self, endpoint: str = TRT_LLM_DEFAULT_URL):
        """Initialize TensorRT-LLM adapter."""
        self.endpoint = endpoint.rstrip("/")

    def health(self) -> EngineHealth:
        """Health."""
        h = EngineHealth(engine="tensorrt_llm", endpoint=self.endpoint)
        t0 = time.monotonic()
        code, body = _http_get(f"{self.endpoint}/health")
        h.latency_ms = (time.monotonic() - t0) * 1000

        if code == 200:
            h.reachable = True
            h.status = "READY"
        elif code > 0:
            h.reachable = True
            h.status = "DEGRADED"
            h.error = f"HTTP {code}"
        else:
            h.error = body[:200]
            return h

        code, body = _http_get(f"{self.endpoint}/v1/models")
        if code == 200:
            try:
                data = json.loads(body)
                h.models = [m.get("id", "") for m in data.get("data", [])]
            except (json.JSONDecodeError, KeyError, AttributeError, TypeError) as _e:
                _note_probe_error("probe", "", _e)  # logged, not raised

        return h

    def scrape_metrics(self) -> InferenceMetrics:
        """`trtllm-serve` has no stable public Prometheus contract across
        versions — return basic status rather than guessing at metric
        names (same honest-fallback rationale as LMDeployAdapter)."""
        return InferenceMetrics(engine="tensorrt_llm", timestamp=time.time())


# ══════════════════════════════════════════════════════════
#  LM Studio adapter (IMPROVEMENTS.md item D)
# ══════════════════════════════════════════════════════════

class LMStudioAdapter:
    """Adapter for LM Studio's local OpenAI-compatible server. Opt-in only
    (see LMDeployAdapter docstring)."""

    def __init__(self, endpoint: str = LM_STUDIO_DEFAULT_URL):
        """Initialize LM Studio adapter."""
        self.endpoint = endpoint.rstrip("/")

    def health(self) -> EngineHealth:
        """Health. LM Studio has no dedicated /health route — /v1/models
        responding is itself the readiness signal."""
        h = EngineHealth(engine="lm_studio", endpoint=self.endpoint)
        t0 = time.monotonic()
        code, body = _http_get(f"{self.endpoint}/v1/models")
        h.latency_ms = (time.monotonic() - t0) * 1000

        if code == 200:
            h.reachable = True
            h.status = "READY"
            try:
                data = json.loads(body)
                h.models = [m.get("id", "") for m in data.get("data", [])]
            except (json.JSONDecodeError, KeyError, AttributeError, TypeError) as _e:
                _note_probe_error("probe", "", _e)  # logged, not raised
        elif code > 0:
            h.reachable = True
            h.status = "DEGRADED"
            h.error = f"HTTP {code}"
        else:
            h.error = body[:200]

        return h

    def scrape_metrics(self) -> InferenceMetrics:
        """LM Studio's local server has no metrics endpoint — return basic
        status (same honest-fallback rationale as LMDeployAdapter)."""
        return InferenceMetrics(engine="lm_studio", timestamp=time.time())


# ══════════════════════════════════════════════════════════
#  Prometheus text format parsing (minimal)
# ══════════════════════════════════════════════════════════

def _metric_present(text: str, metric_name: str) -> bool:
    """True if the metric appears at all, with or without labels."""
    return re.search(rf'^{re.escape(metric_name)}(?:{{|\s|_bucket|_sum|_count)',
                     text, re.MULTILINE) is not None


def _sglang_metric(text: str, suffix: str) -> str:
    """The name under which this engine exposes `suffix`, else the first prefix."""
    from aictl.core.constants import SGLANG_METRIC_PREFIXES

    for prefix in SGLANG_METRIC_PREFIXES:
        if _metric_present(text, prefix + suffix):
            return prefix + suffix
    return SGLANG_METRIC_PREFIXES[0] + suffix


def _prom_gauge(text: str, metric_name: str) -> float:
    """Extract a gauge value from Prometheus text format."""
    pattern = re.compile(rf'^{re.escape(metric_name)}\s+([\d.eE+-]+)', re.MULTILINE)
    match = pattern.search(text)
    if match:
        try:
            return float(match.group(1))
        except ValueError as _e:
            _note_probe_error("parse", "", _e)  # logged, not raised

    # Try with labels
    pattern2 = re.compile(rf'^{re.escape(metric_name)}{{[^}}]*}}\s+([\d.eE+-]+)', re.MULTILINE)
    match2 = pattern2.search(text)
    if match2:
        try:
            return float(match2.group(1))
        except ValueError as _e:
            _note_probe_error("parse", "", _e)  # logged, not raised

    return 0.0


def _prom_histogram_quantile(text: str, metric_name: str, quantile: float) -> float:
    """Estimate a quantile from histogram buckets in Prometheus text format.

    This is a simplified estimation — for production, use Prometheus queries.
    Falls back to the _sum/_count average if histogram parsing fails.
    """
    # Try to find pre-computed quantile (some exporters provide these)
    q_str = f'{quantile}'
    pattern = re.compile(
        rf'^{re.escape(metric_name)}{{quantile="{re.escape(q_str)}"[^}}]*}}\s+([\d.eE+-]+)',
        re.MULTILINE,
    )
    match = pattern.search(text)
    if match:
        try:
            return float(match.group(1))
        except ValueError as _e:
            _note_probe_error("parse", "", _e)  # logged, not raised

    # Fallback: _sum / _count = average
    sum_val = _prom_gauge(text, f"{metric_name}_sum")
    count_val = _prom_gauge(text, f"{metric_name}_count")
    if count_val > 0:
        return sum_val / count_val

    return 0.0


# ══════════════════════════════════════════════════════════
#  Multi-engine discovery
# ══════════════════════════════════════════════════════════

def discover_engines(endpoints: dict[str, str] | None = None) -> list[EngineHealth]:
    """Discover and health-check all known engine endpoints.

    Default endpoints:
      vllm:   http://localhost:8000
      ollama: http://localhost:11434
      sglang: http://localhost:30000
    """
    if endpoints is None:
        endpoints = {
            "vllm": VLLM_DEFAULT_URL,
            "ollama": OLLAMA_DEFAULT_URL,
            "sglang": SGLANG_DEFAULT_URL,
        }

    adapters = {
        "vllm": VLLMAdapter,
        "ollama": OllamaAdapter,
        "sglang": SGLangAdapter,
        "lmdeploy": LMDeployAdapter,
        "tensorrt_llm": TensorRTLLMAdapter,
        "lm_studio": LMStudioAdapter,
    }

    results: list[EngineHealth] = []
    for name, url in endpoints.items():
        cls = adapters.get(name)
        if cls:
            adapter = cls(url)
            results.append(adapter.health())

    return results


def get_adapter(engine: str, endpoint: str) -> Any:
    """Get the appropriate adapter for an engine type. Return type is one of
    VLLMAdapter | OllamaAdapter | SGLangAdapter | LMDeployAdapter |
    TensorRTLLMAdapter | LMStudioAdapter | None."""
    adapters: dict[str, Any] = {
        "vllm": VLLMAdapter,
        "ollama": OllamaAdapter,
        "sglang": SGLangAdapter,
        "lmdeploy": LMDeployAdapter,
        "tensorrt_llm": TensorRTLLMAdapter,
        "lm_studio": LMStudioAdapter,
    }
    cls = adapters.get(engine)
    if cls:
        return cls(endpoint)
    return None
