"""Centralized constants for the aictl project.

All magic numbers, default ports, URLs, and configuration values
are defined here. No module should hardcode these values.

Design principle (Rob Pike): "Constants should be defined once,
in one place, and used everywhere."
"""

from __future__ import annotations

# ── Network Defaults ──────────────────────────────────
DAEMON_HOST = "127.0.0.1"
TCP_PORT_MIN = 1
TCP_PORT_MAX = 65535
HTTP_DEFAULT_PORT = 80
HTTPS_DEFAULT_PORT = 443
DAEMON_PORT = 7700
PROXY_PORT = 8080
MOCK_ENGINE_PORT = 9999

# ── Engine Defaults ───────────────────────────────────
VLLM_DEFAULT_PORT = 8000
SGLANG_DEFAULT_PORT = 30000
OLLAMA_DEFAULT_PORT = 11434
VLLM_DEFAULT_URL = f"http://localhost:{VLLM_DEFAULT_PORT}"
SGLANG_DEFAULT_URL = f"http://localhost:{SGLANG_DEFAULT_PORT}"
OLLAMA_DEFAULT_URL = f"http://localhost:{OLLAMA_DEFAULT_PORT}"

# Opt-in engines (IMPROVEMENTS.md item D): unlike vLLM/SGLang/Ollama above,
# these are NEVER probed unless a user explicitly sets a URL via
# `aictl config set engines.<name> <url>` — EngineEndpoints.to_dict() only
# includes them when non-empty, so out-of-the-box discover_engines()/status/
# health behavior is completely unchanged.
LMDEPLOY_DEFAULT_PORT = 23333       # `lmdeploy serve api_server` default
TRT_LLM_DEFAULT_PORT = 8000         # `trtllm-serve` documented default
LM_STUDIO_DEFAULT_PORT = 1234       # LM Studio local server default
LMDEPLOY_DEFAULT_URL = f"http://localhost:{LMDEPLOY_DEFAULT_PORT}"
TRT_LLM_DEFAULT_URL = f"http://localhost:{TRT_LLM_DEFAULT_PORT}"
LM_STUDIO_DEFAULT_URL = f"http://localhost:{LM_STUDIO_DEFAULT_PORT}"

# ── Timeouts (seconds) ───────────────────────────────
ENGINE_HEALTH_TIMEOUT = 5
PROXY_UPSTREAM_TIMEOUT = 120
PROXY_EMBED_TIMEOUT = 60
CLOUD_FALLBACK_TIMEOUT = 30
HOOK_WEBHOOK_TIMEOUT = 5     # aictl.core.hook_dispatch webhook POST
HOOK_SCRIPT_TIMEOUT = 10    # aictl.core.hook_dispatch local script exec
GUARD_MODEL_CHECK_TIMEOUT = 5   # aictl.core.guard.make_llm_content_check
EMBEDDING_MODEL_DETECT_TIMEOUT = 3   # aictl.sdk._detect_embedding_model /v1/models probe
RERANK_TIMEOUT = 5   # aictl.core.rerank.rerank TEI-compatible /rerank POST
CONFORMANCE_PROBE_TIMEOUT = 5   # aictl.runtime.conformance per-probe HTTP timeout

# Minimum number of registered commands the curated help topics must reference
# for the gate's Docs phase to pass. A floor, not a target: the topics cover 33
# today, and they are curated guides, not a per-command reference — the floor
# only catches the help collapsing (deleted topics, mass renames), replacing a
# 10-name list that had been frozen at v1.6.0.
DOCS_MIN_TOPIC_COMMANDS = 25

# How long a fair-share-deferred client should wait before retrying. A 503
# without Retry-After invites an immediate retry storm from exactly the client
# that was just asked to yield, which is the opposite of what deferral is for.
FAIR_SHARE_RETRY_AFTER_SECONDS = 5

# SGLang has emitted its Prometheus metrics under both `sglang_` and `sglang:`
# depending on version, and published guides disagree about which is current.
# Reading only one silently turns every metric into 0 on an engine that uses the
# other, which the governor sees as a healthy idle engine. Tried in this order.
SGLANG_METRIC_PREFIXES = ("sglang_", "sglang:")

# Default rolling window for fair-share admission. The gate measured *all-time*
# cumulative service, so a tenant that was heavy last month kept yielding
# indefinitely — fairness is about who is contending for the GPU now, not who
# ever has. 0 restores the cumulative behaviour for anyone who wants it.
FAIR_SHARE_WINDOW_SECONDS = 3600

# Rolling-window fairness. The admission gate and the fairness report both read
# *cumulative* service, so a tenant that was heavy last month yields forever.
# A real window is computed from metering_log.jsonl, which carries the
# prompt/completion split that TokenBucket's calendar counters do not.
#
# Both bounds exist so the scan cost cannot grow with the log: the tail read is
# capped in bytes, and the walk is capped in inspected events. Append order is
# not necessarily timestamp order, so outside-window events can consume scan
# budget while the reader establishes what the bounded tail contains. If either
# cap is reached before the tail is covered, the window is reported INCOMPLETE.
# A non-empty record that cannot be decoded or validated also makes the
# window incomplete when it leaves in-window usage unknowable; see metering.py.
METERING_WINDOW_TAIL_BYTES = 4 * 1024 * 1024
METERING_WINDOW_MAX_EVENTS = 20_000

# Token counts are integer accounting quantities. This ceiling is not a model
# or context-size policy: it keeps one corrupt event inside signed 64-bit
# arithmetic/export range. Even that ceiling is orders of magnitude beyond a
# legitimate single inference request, so real traffic is unaffected.
METERING_EVENT_TOKENS_MAX = 2**63 - 1

# vLLM OffloadingConnector (KV prefix-cache offload to pinned host memory).
# cpu_bytes_to_use is PINNED (page-locked) host memory: it is unswappable and
# taken away from the OS for the engine's lifetime, so over-allocating it
# destabilizes the whole host, not just the engine. These bounds keep the
# recommendation conservative.
KV_OFFLOAD_HOST_RAM_FRACTION = 0.25   # max share of host RAM to pin
KV_OFFLOAD_MIN_FREE_RAM_MB = 8192     # never pin if it would leave the host under this
KV_OFFLOAD_MIN_BYTES = 4 * 1024**3    # below this the offload tier isn't worth its overhead
KV_OFFLOAD_BLOCK_SIZE = 64            # per the connector's documented example

# Prefix-reuse persistence. The router accumulates hit/miss counts in a
# long-lived process (the daemon), but the advisor that consumes them usually
# runs in a short-lived CLI process. Deltas are appended periodically so the
# CLI can read a real measurement instead of falling back to a guess.
PREFIX_REUSE_FLUSH_EVERY = 100        # lookups between appends (0 disables)
PREFIX_REUSE_MAX_RECORDS = 2000       # log is trimmed past this
# Reuse measured long ago describes a workload that may no longer exist, and
# advice driven by stale traffic is worse than advice that admits it has no
# data. Records older than this are ignored when reading.
PREFIX_REUSE_MAX_AGE_SECONDS = 86400  # 24h
PREFIX_REUSE_COMPACTION_SECONDS = 3600

# ── Guard model-check verdict cache (IMPROVEMENTS.md item P) ─────────
# DoS hardening (arXiv:2606.14517 "From Shield to Target"): a flood of
# identical/near-identical prompts must not re-trigger the upstream guard
# model on every single request.
GUARD_MODEL_CHECK_CACHE_MAX_ENTRIES = 256

# ── SLO Defaults ──────────────────────────────────────
SLO_TTFT_MS = 500           # Time-to-first-token target
SLO_TPS = 50                # Tokens-per-second target
SLO_CHECK_INTERVAL = 15     # Governor check interval (seconds)

# ── Scheduler ─────────────────────────────────────────
# A persisted schedule interval below this floor can busy-fire on every
# scheduler tick instead of respecting a real cadence (worst case: a
# non-positive interval never advances next_run past "now" at all).
MIN_SCHEDULE_INTERVAL_SECS = 60

# ── Security ──────────────────────────────────────────
API_KEY_PREFIX = "aios-"
API_KEY_LENGTH = 32          # Characters after prefix
STATE_DIR_PERMISSIONS = 0o700
MAX_REQUEST_BODY = 1 * 1024 * 1024   # 1 MiB — daemon POST body cap
MAX_INPUT_DEPTH = 100
SQLITE_INT64_MAX = 2**63 - 1          # largest value SQLite INTEGER can store

# ── Container / K8s ──────────────────────────────────
# Engine images, pinned. Every value here was checked against the registry:
# `lmsys/sglang` did not exist (404 — the org is `lmsysorg`), and
# `ollama/ollama:0.20` did not exist either (the tag scheme is
# MAJOR.MINOR.PATCH, so the intended v0.20 is `0.20.0`). Both were wrong and
# both were unused, which is why nothing had broken: the constant that was
# used — VLLM_IMAGE — is the one that was right.
#
# Pinned deliberately. A `:latest` tag in a generated Quadlet unit or KServe
# CRD is unpullable-by-digest, silently changes under the operator, and cannot
# be verified by the `aictl trust` subsystem this product ships.
VLLM_IMAGE = "vllm/vllm-openai:v0.19.0"
SGLANG_IMAGE = "lmsysorg/sglang:v0.5.9"
OLLAMA_IMAGE = "ollama/ollama:0.20.0"
TRTLLM_IMAGE = "nvcr.io/nvidia/tritonserver:latest"

# Runtime name -> pinned image, so the Quadlet, orchestrator and KServe paths
# cannot disagree about what "vllm" means. They did: two emitted
# `vllm/vllm-openai:latest` while four used VLLM_IMAGE, so the same product
# deployed different vLLM builds depending on which path you took.
RUNTIME_IMAGES = {
    "vllm": VLLM_IMAGE,
    "sglang": SGLANG_IMAGE,
    "ollama": OLLAMA_IMAGE,
    # NGC, not Docker Hub, so the tag could not be verified the same way and is
    # deliberately left floating rather than pinned to a guess.
    "trt-llm": TRTLLM_IMAGE,
}
BOOTC_BASE_IMAGE = "quay.io/fedora/fedora-bootc:42"

# ── Model Defaults ────────────────────────────────────
DEFAULT_MAX_MODEL_LEN = 32768
DEFAULT_GPU_MEMORY_UTIL = 0.9
DEFAULT_MAX_TOKENS = 1000
MAX_LORA_ADAPTERS = 64

# ── Metering ──────────────────────────────────────────
PRICE_PER_MILLION_INPUT = 0.15   # USD
PRICE_PER_MILLION_OUTPUT = 0.60  # USD

# ── Versions ──────────────────────────────────────────
AICTL_VERSION = "1.7.0"

# ── Test Ports (for E2E / gate / demo) ────────────────
TEST_ENGINE_PORT = 19960
TEST_DAEMON_PORT = 19961
TEST_BENCH_PORT = 19977
