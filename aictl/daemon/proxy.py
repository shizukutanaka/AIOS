"""Completions proxy: OpenAI-compatible API that routes through the broker.

Listens on a single port, accepts /v1/chat/completions and /v1/completions,
routes to the best available engine via the Runtime Broker, and streams
the response back to the client. This gives users ONE stable endpoint
regardless of which engine is actually serving.

Port: 8080 (configurable)
"""

from __future__ import annotations

import json
import time
import urllib.request
import urllib.error
from http.server import HTTPServer, BaseHTTPRequestHandler
from typing import Any

from aictl.runtime import prefix_route
from aictl.runtime.router import BrokerRouter, RouteRequest
from aictl.core.config import load_config
from aictl.core.state import StateStore
from aictl.core.constants import PROXY_PORT, DAEMON_HOST
from aictl.daemon.hostguard import cors_origin, validate_host_origin

_MAX_BODY_BYTES = 100 * 1024 * 1024  # 100 MB cap to prevent memory exhaustion


class _BodyError(ValueError):
    """Request body could not be read as a JSON object (a client error)."""


def _retry_after() -> dict[str, str]:
    """Retry-After for a fair-share deferral.

    The comment beside the 503 has always said "503 with Retry-After"; the
    header was never actually sent. A 503 without it invites an immediate
    retry from exactly the client that was just asked to yield.
    """
    from aictl.core.constants import FAIR_SHARE_RETRY_AFTER_SECONDS
    return {"Retry-After": str(FAIR_SHARE_RETRY_AFTER_SECONDS)}


class ProxyHandler(BaseHTTPRequestHandler):
    store: StateStore
    router: BrokerRouter | None = None

    def log_message(self, fmt: Any, *args: Any) -> None:
        """Log message."""
        pass

    def parse_request(self) -> bool:
        """Parse and validate a request before dispatching it."""
        if not super().parse_request():
            return False
        allowed, message = validate_host_origin(self)
        if not allowed:
            self.close_connection = True
            self._error(403, message)
            return False
        return True

    def _get_router(self) -> BrokerRouter:
        """Retrieve and return the requested value."""
        if ProxyHandler.router is None:
            config = load_config(self.store.dir)
            ProxyHandler.router = BrokerRouter(endpoints=config.engines.to_dict())
        return ProxyHandler.router

    def do_POST(self) -> None:
        """Do post."""
        path = self.path.rstrip("/")

        # API key authentication (if keys are configured)
        if not self._check_auth():
            return

        try:
            if path in ("/v1/chat/completions", "/v1/completions"):
                self._proxy_completion()
            elif path == "/v1/embeddings":
                self._proxy_embedding()
            else:
                self._error(404, "Not found")
        except json.JSONDecodeError:
            # Malformed request body — a client error, not a dropped
            # connection (aiosd answers the same case with 400).
            self._error(400, "invalid JSON in request body")
        except _BodyError as exc:
            # Valid JSON but not an object — the same client-error class.
            self._error(400, str(exc))

    def do_GET(self) -> None:
        """Do get."""
        path = self.path.rstrip("/")
        if path == "/v1/models":
            self._list_models()
        elif path == "/health":
            self._json(200, {"status": "ok"})
        else:
            self._error(404, "Not found")

    def _check_auth(self) -> bool:
        """Validate API key from Authorization header. Returns True if OK."""
        from aictl.core.apikeys import KeyManager
        mgr = KeyManager(self.store.dir if self.store else None)
        keys = mgr.list_keys()

        # If no keys configured, allow all (open mode)
        if not keys:
            return True

        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            self._error(401, "Missing API key", {"hint": "Set Authorization: Bearer aios-..."})
            return False

        raw_key = auth[7:]
        valid, reason, key = mgr.validate(raw_key)
        if not valid or key is None:
            self._error(403, f"Invalid API key: {reason}")
            return False

        # Rate limit check
        ok, msg = mgr.check_rate_limit(key)
        if not ok:
            self._error(429, msg)
            return False

        # Tenant-class rate limit (additional ceiling on top of the per-key
        # limit above) — only applies if this key was explicitly linked to a
        # tenant via `aictl tenant link-key`. An unlinked key behaves exactly
        # as before (per-key limiting only); TenantRateLimiter previously had
        # no caller anywhere in the codebase, so tenant classes were cosmetic.
        from aictl.core.tenant import find_tenant_by_key_id, get_rate_limiter
        tenant = find_tenant_by_key_id(self.store.dir if self.store else None, key.key_id)
        if tenant is not None:
            tenant_class = tenant.get("tenant_class", "standard")
            if not get_rate_limiter().check(tenant["id"], tenant_class):
                self._error(429, f"Tenant '{tenant['id']}' rate limit exceeded "
                                 f"(class: {tenant_class})")
                return False

        # Record usage
        mgr.record_usage(key.key_id)

        # Audit — respects tenant class audit_level (minimal/standard/detailed)
        from aictl.core.tenant import get_tenant_audit_level, should_audit_event
        audit_level = get_tenant_audit_level(tenant)
        if should_audit_event(audit_level, "proxy.request", "success"):
            from aictl.core.audit import audit
            extra: dict[str, Any] = {"key_id": key.key_id, "audit_level": audit_level}
            if tenant is not None:
                extra["tenant"] = tenant["id"]
            audit("proxy.request", resource=key.name, action="inference",
                  state_dir=self.store.dir if self.store else None,
                  **extra)

        return True

    def do_OPTIONS(self) -> None:
        """Do options."""
        self.send_response(200)
        origin = cors_origin(self)
        if origin is not None:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def _extract_request_text(self, body: dict[str, Any]) -> str:
        """Concatenate the user-visible text of a request for guard scanning
        (chat messages, a raw completions prompt, or embeddings input)."""
        messages = body.get("messages")
        if isinstance(messages, list):
            parts = [m["content"] for m in messages
                     if isinstance(m, dict) and isinstance(m.get("content"), str)]
            if parts:
                return "\n".join(parts)
        prompt = body.get("prompt")
        if isinstance(prompt, str):
            return prompt
        text_input = body.get("input")
        if isinstance(text_input, str):
            return text_input
        if isinstance(text_input, list):
            return "\n".join(s for s in text_input if isinstance(s, str))
        return ""

    def _completion_prefix(self, body: dict[str, Any]) -> str:
        if body.get("tools") or body.get("functions"):
            return ""
        limit = prefix_route.PREFIX_HASH_LEN
        messages = body.get("messages")
        if isinstance(messages, list) and messages and all(
            isinstance(m, dict) and isinstance(m.get("role"), str)
            and isinstance(m.get("content"), str)
            and m.keys() <= {"role", "content", "name"} for m in messages
        ):
            parts = ["chat:"]
            length = len(parts[0])
            for m in messages:
                part = json.dumps([m["role"], m.get("name"), m["content"][:limit]],
                                  ensure_ascii=False)
                parts.append(part)
                length += len(part)
                if length >= limit:
                    break
            return "".join(parts)[:limit]
        prompt = body.get("prompt")
        if messages is None and isinstance(prompt, str) and prompt:
            return "text:" + prompt[:limit - len("text:")]
        return ""

    def _entity_id(self) -> str:
        """Billing/fairness identity for this request.

        Mirrors `_meter_tokens`' attribution exactly — the key's id, never the
        raw key — so a tenant's fair-share accounting is keyed the same way as
        the usage it is measured against. Keying them differently would make
        the gate compare an entity to a total it does not appear in.
        """
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and auth[7:].startswith("aios-"):
            try:
                from aictl.core.apikeys import key_id_for
                return key_id_for(auth[7:])
            except Exception:
                return "anonymous"
        return "anonymous"

    def _check_fair_share(self, entity_id: str) -> tuple[bool, str]:
        """Least-service-first admission gate (IMPROVEMENTS.md item M).

        Defers a tenant only when it is using more than the configured
        multiple of an even share *and* another tenant is behind it. Config is
        re-read per request, matching `_check_guard`/`_model_trust_ok`, so the
        policy can be changed on live traffic without a restart.

        Fails OPEN on every error and every uncertainty. A fairness mechanism
        that denies service because it could not read usage data has traded a
        fairness problem for an availability problem, which is strictly worse.
        """
        config = load_config(self.store.dir)
        policy = getattr(config, "fair_share_policy", "off")
        if policy == "off" or not entity_id:
            return True, ""

        try:
            from aictl.core.fair_scheduler import should_admit
            from aictl.core.metering import TokenMeter

            meter = TokenMeter(self.store.dir)
            window = float(getattr(config, "fair_share_window_seconds", 3600.0))
            buckets = meter.list_usage()
            if window > 0:
                # Fairness is about who is contending for the GPU now. Reading
                # all-time cumulative service meant a tenant heavy last month
                # kept yielding indefinitely.
                usage = meter.window_usage(window)
                if usage.complete:
                    # WindowBucket is shaped like TokenBucket for exactly this
                    # substitution; the scheduler is unchanged. Empty is a
                    # valid complete measurement too: it means nobody is
                    # contending in the window, not that cumulative should be
                    # consulted instead.
                    buckets = usage.as_list()
                # An incomplete window is not a trustworthy shorter window:
                # append order is not timestamp order, and tenant events can be
                # clustered in the log, so the unexamined tail may contain the
                # heavy tenant or the starved tenant. Throttling callers use
                # cumulative usage in that case — the reader's documented
                # contract — rather than opening or closing the gate on data
                # known to be partial.
            decision = should_admit(
                entity_id, buckets,
                yield_ratio=float(getattr(config, "fair_share_yield_ratio", 2.0)),
            )
        except Exception:
            return True, ""

        if decision.admit and not (
            policy == "enforce"
            and bool(getattr(config, "fair_share_queue_enabled", False))
        ):
            return True, ""

        if policy == "enforce":
            if bool(getattr(config, "fair_share_queue_enabled", False)):
                try:
                    from aictl.core.fair_scheduler import get_default_fair_queue
                    queue = get_default_fair_queue()
                    queue.configure(
                        max_concurrent=int(getattr(config, "fair_share_max_concurrent", 8)),
                        max_depth=int(getattr(config, "fair_share_queue_max_depth", 32)),
                    )
                    ticket = queue.acquire(
                        entity_id,
                        decision.service,
                        timeout=float(getattr(config, "fair_share_queue_timeout_seconds", 10.0)),
                        should_yield=not decision.admit,
                    )
                except Exception:
                    return True, ""
                if ticket.admitted:
                    self._fair_ticket = ticket
                    return True, ""
                self._audit("fairshare.deferred", ticket.reason,
                            action="defer", outcome="blocked")
                return False, f"Deferred by fair-share queue: {ticket.reason}"

            self._audit("fairshare.deferred", decision.reason,
                        action="defer", outcome="blocked")
            return False, f"Deferred by fair-share policy: {decision.reason}"

        # warn mode: admit, but leave the same discoverable trail so an
        # operator can see what enforcing would have done before enabling it.
        self._audit("fairshare.warning", decision.reason,
                    action="allow", outcome="warning")
        return True, ""

    def _release_fair_share(self) -> None:
        """Release any FairQueue ticket held by this request handler."""
        ticket = getattr(self, "_fair_ticket", None)
        if ticket is not None:
            self._fair_ticket = None
            try:
                from aictl.core.fair_scheduler import get_default_fair_queue
                get_default_fair_queue().release(ticket)
            except Exception:
                pass

    def _check_guard(self, body: dict[str, Any]) -> tuple[bool, str]:
        """Content-policy gate (prompt injection / jailbreak / system-leak)
        before routing. Orthogonal to guard_redact_output: PII merely
        *present* in a request is not blocked here -- redaction targets PII
        leaking back out in a completion, not what a user pastes in.

        Config is re-read per request (not cached), so `aictl config set
        guard_policy ...` takes effect on live traffic without a restart --
        same convention as `_model_trust_ok`.
        """
        config = load_config(self.store.dir)
        if config.guard_policy == "off":
            return True, ""

        text = self._extract_request_text(body)
        if not text:
            return True, ""

        model_check = None
        if config.guard_model_check_endpoint:
            from aictl.core.guard import make_llm_content_check
            model_check = make_llm_content_check(
                config.guard_model_check_endpoint, config.guard_model_check_model)

        from aictl.core.guard import scan
        result, _ = scan(text, redact_pii=False, block_on_pii=False,
                         block_on_injection=True, model_check=model_check)
        if result.passed:
            return True, ""

        rules = ", ".join(v.rule for v in result.violations if v.severity == "block")
        rules = rules or "policy violation"

        if config.guard_policy == "enforce":
            self._audit("guard.violation", rules, action="block", outcome="blocked")
            return False, f"Request blocked by content policy: {rules}"

        # warn mode: allow through, but leave a discoverable trail.
        self._audit("guard.warning", rules, action="allow", outcome="warning")
        return True, ""

    def _redact_response_pii(self, response_bytes: bytes) -> bytes:
        """If guard_redact_output is enabled, redact PII from
        choices[].message.content / choices[].text before the response
        reaches the client. Best-effort: any parse failure or unexpected
        shape returns the original bytes unchanged -- this must never break
        a real completion. Feeds the same lifetime counter `aictl guard scan
        --redact` does (aios_guard_redactions_total, Pass 174)."""
        config = load_config(self.store.dir)
        if not config.guard_redact_output:
            return response_bytes
        try:
            from aictl.core.guard import scan
            data = json.loads(response_bytes)
            choices = data.get("choices")
            if not isinstance(choices, list):
                return response_bytes

            changed = False
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                message = choice.get("message")
                if isinstance(message, dict) and isinstance(message.get("content"), str):
                    _, redacted = scan(message["content"], redact_pii=True,
                                       state_dir=self.store.dir)
                    if redacted != message["content"]:
                        message["content"] = redacted
                        changed = True
                elif isinstance(choice.get("text"), str):
                    _, redacted = scan(choice["text"], redact_pii=True,
                                       state_dir=self.store.dir)
                    if redacted != choice["text"]:
                        choice["text"] = redacted
                        changed = True

            return json.dumps(data).encode() if changed else response_bytes
        except Exception:
            return response_bytes

    def _proxy_completion(self) -> None:
        """Proxy a completion request to the upstream engine."""
        body = self._read_body()
        model = body.get("model", "")
        start_ns = time.time_ns()

        # Model-trust gate: enforce signature policy BEFORE routing/serving.
        allowed, reason = self._model_trust_ok(model)
        if not allowed:
            self._error(403, reason)
            return

        # Content-policy gate (prompt injection/jailbreak/system-leak).
        guard_ok, guard_reason = self._check_guard(body)
        if not guard_ok:
            self._error(400, guard_reason)
            return

        # Fair-share gate. Deliberately AFTER trust and guard: a request that
        # is unsafe or untrusted should be refused on those grounds regardless
        # of whose quota it lands in, and 429 would misdescribe it. 503 with
        # Retry-After, not 403 — being deferred is transient and retryable,
        # not a permission failure.
        fair_ok, fair_reason = self._check_fair_share(self._entity_id())
        if not fair_ok:
            self._error(503, fair_reason, headers=_retry_after())
            return

        try:
            # Route
            router = self._get_router()
            prompt = self._completion_prefix(body) if isinstance(model, str) else ""
            decision = router.route(RouteRequest(model=model, objective="balanced", prompt=prompt))

            if not decision.endpoint:
                # Try cloud fallback
                result = self._try_cloud_fallback(body)
                if result:
                    return
                self._error(503, "No available engine (local or cloud)",
                            {"reason_codes": decision.reason_codes})
                return

            # Forward to selected engine
            target_url = f"{decision.endpoint.rstrip('/')}{self.path}"
            stream = body.get("stream", False)

            try:
                data = json.dumps(body).encode()
                req = urllib.request.Request(
                    target_url, data=data,
                    headers={"Content-Type": "application/json"},
                )

                with urllib.request.urlopen(req, timeout=120) as resp:
                    if stream:
                        # NOTE: guard_redact_output does NOT apply to streaming
                        # responses -- SSE chunks are piped straight through with
                        # no buffering/reassembly point (_stream_response below).
                        # A regulated deployment that needs output redaction must
                        # disable streaming; documented, not silently ignored.
                        if not self._stream_response(resp, decision):
                            return
                    else:
                        result = resp.read()
                        result = self._redact_response_pii(result)
                        end_ns = time.time_ns()

                        # Token metering
                        self._meter_tokens(body, result)

                        # GenAI span
                        self._record_genai_span(body, result, decision, start_ns, end_ns)

                        # Detailed tenant audit (regulated class: audit_level=detailed)
                        self._audit_detailed_inference(
                            "proxy.completion", model, decision, result,
                            latency_ms=(end_ns - start_ns) / 1_000_000,
                        )

                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("X-AIOS-Engine", decision.selected_engine)
                        self.send_header("X-AIOS-Score", str(decision.score))
                        self.end_headers()
                        self.wfile.write(result)

            except urllib.error.HTTPError as e:
                # Preserve the upstream error body (e.g. vLLM's validation message)
                # so OpenAI-compatible clients can surface the real cause.
                detail = ""
                try:
                    detail = e.read().decode("utf-8", "replace")[:500]
                except Exception:
                    pass
                msg = f"Upstream error from {decision.selected_engine}"
                if detail:
                    msg += f": {detail}"
                self._error(e.code, msg)
            except Exception as e:
                self._error(502, f"Proxy error: {e}")
            else:
                prefix_route.get_default_tracker().observe(decision.endpoint, prompt, model=model)
        finally:
            self._release_fair_share()

    def _stream_response(self, resp: Any, decision: Any) -> bool:
        """Stream the response back to the client as SSE."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-AIOS-Engine", decision.selected_engine)
        self.end_headers()

        try:
            for chunk in iter(lambda: resp.read(4096), b""):
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return False
        return True

    def _proxy_embedding(self) -> None:
        """Proxy an embedding request to the upstream engine."""
        body = self._read_body()
        model = body.get("model", "")

        # Same model-trust gate as _proxy_completion (Pass 166): an
        # unsigned-model bypass on /v1/embeddings would undercut
        # trust_policy=enforce / tenant require_signed_models entirely —
        # embeddings requests carry the same document content a regulated
        # tenant is trying to keep off untrusted models.
        allowed, reason = self._model_trust_ok(model)
        if not allowed:
            self._error(403, reason)
            return

        # Same content-policy gate as _proxy_completion. No response-side
        # redaction here -- embeddings return numeric vectors, not text.
        guard_ok, guard_reason = self._check_guard(body)
        if not guard_ok:
            self._error(400, guard_reason)
            return

        # Same fair-share gate as _proxy_completion, in the same position
        # (after trust and guard). Embeddings were exempt, which is a hole in
        # an opt-in fairness control rather than a design choice: an entity
        # deferred on /v1/chat/completions could keep consuming the same GPU
        # through /v1/embeddings, and those tokens are metered identically.
        fair_ok, fair_reason = self._check_fair_share(self._entity_id())
        if not fair_ok:
            self._error(503, fair_reason, headers=_retry_after())
            return

        try:
            router = self._get_router()
            decision = router.route(RouteRequest(model=model, objective="throughput"))

            if not decision.endpoint:
                self._error(503, "No available engine")
                return

            target_url = f"{decision.endpoint.rstrip('/')}/v1/embeddings"
            try:
                data = json.dumps(body).encode()
                req = urllib.request.Request(target_url, data=data,
                                            headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=60) as resp:
                    result = resp.read()
                    self._audit_detailed_inference(
                        "proxy.embedding", model, decision, result,
                    )
                    self._raw_response(200, result)
            except Exception as e:
                self._error(502, f"Proxy error: {e}")
        finally:
            self._release_fair_share()

    def _list_models(self) -> None:
        """Aggregate models from all engines."""
        from aictl.runtime.adapters import discover_engines
        config = load_config(self.store.dir)
        healths = discover_engines(config.engines.to_dict())

        models: list[dict[str, Any]] = []
        seen: set[str] = set()
        for h in healths:
            if h.reachable:
                for m in h.models:
                    if m not in seen:
                        seen.add(m)
                        models.append({
                            "id": m,
                            "object": "model",
                            "owned_by": h.engine,
                        })

        self._json(200, {"object": "list", "data": models})

    def _meter_tokens(self, request_body: dict[str, Any], response_bytes: bytes) -> None:
        """Record token usage from a completion response."""
        try:
            resp = json.loads(response_bytes)
            usage = resp.get("usage", {})
            prompt_tokens = usage.get("prompt_tokens", 0)
            completion_tokens = usage.get("completion_tokens", 0)
            if prompt_tokens == 0 and completion_tokens == 0:
                return

            auth = self.headers.get("Authorization", "")
            entity_id = "anonymous"
            if auth.startswith("Bearer ") and auth[7:].startswith("aios-"):
                # Attribute by the key's id (SHA-256 prefix), NEVER the raw key —
                # using the raw key persisted the secret in plaintext in the
                # metering store and surfaced it in `meter report`. This id matches
                # `apikey list`, so usage still maps cleanly back to a key.
                from aictl.core.apikeys import key_id_for
                entity_id = key_id_for(auth[7:])

            model = request_body.get("model", "unknown")
            from aictl.core.metering import TokenMeter
            meter = TokenMeter(self.store.dir if self.store else None)
            meter.record(entity_id, model, prompt_tokens, completion_tokens)

            # Feed the actual token count back to the tenant-class limiter
            # (checked pre-flight in _check_auth; recorded here once the real
            # count is known — one check()+record() pair per request, matching
            # TenantRateLimiter's own documented two-phase contract).
            from aictl.core.tenant import find_tenant_by_key_id, get_rate_limiter
            tenant = find_tenant_by_key_id(self.store.dir if self.store else None, entity_id)
            if tenant is not None:
                get_rate_limiter().record(tenant["id"], prompt_tokens + completion_tokens)
        except Exception:
            pass  # Metering failures must not affect requests

    def _current_tenant(self) -> dict[str, Any] | None:
        """Resolve the requesting API key's linked tenant record, or None.

        Shared by the internet-egress gate and the model-trust gate — both need
        'which tenant is this request', and neither should duplicate the
        bearer-parse + key_id + registry-lookup dance."""
        auth = self.headers.get("Authorization", "")
        if not (auth.startswith("Bearer ") and auth[7:].startswith("aios-")):
            return None
        from aictl.core.apikeys import key_id_for
        from aictl.core.tenant import find_tenant_by_key_id
        return find_tenant_by_key_id(self.store.dir if self.store else None,
                                     key_id_for(auth[7:]))

    def _audit(self, event: str, resource: str, *, action: str = "deny",
               outcome: str = "blocked", **details: Any) -> None:
        """Best-effort audit write (never raises into the request path)."""
        try:
            from aictl.core.audit import AuditLog, AuditEntry
            from aictl.core.tenant import get_tenant_audit_level, should_audit_event
            tenant = self._current_tenant()
            audit_level = get_tenant_audit_level(tenant)
            if not should_audit_event(audit_level, event, outcome):
                return
            enriched = dict(details)
            enriched.setdefault("audit_level", audit_level)
            if tenant is not None:
                enriched.setdefault("tenant", tenant["id"])
            AuditLog(self.store.dir if self.store else None).write(AuditEntry(
                event=event, resource=resource, action=action,
                outcome=outcome, details=enriched))
        except Exception:
            pass

    def _audit_detailed_inference(
        self, event: str, model: str, decision: Any, response_bytes: bytes,
        *, latency_ms: float | None = None,
    ) -> None:
        """Emit per-inference metadata audit entry only for audit_level=detailed tenants."""
        try:
            from aictl.core.tenant import get_tenant_audit_level, should_audit_event
            tenant = self._current_tenant()
            audit_level = get_tenant_audit_level(tenant)
            if not should_audit_event(audit_level, event, "success"):
                return
            usage: dict[str, Any] = {}
            try:
                resp = json.loads(response_bytes)
                if isinstance(resp, dict) and isinstance(resp.get("usage"), dict):
                    usage = resp["usage"]
            except Exception:
                pass
            details: dict[str, Any] = {
                "model": model,
                "engine": getattr(decision, "selected_engine", ""),
                "endpoint": getattr(decision, "endpoint", ""),
                "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
                "completion_tokens": int(usage.get("completion_tokens", 0) or 0),
                "audit_level": audit_level,
            }
            if latency_ms is not None:
                details["latency_ms"] = round(latency_ms, 2)
            if tenant is not None:
                details["tenant"] = tenant["id"]
            from aictl.core.audit import AuditLog, AuditEntry
            AuditLog(self.store.dir if self.store else None).write(AuditEntry(
                event=event, resource=model or "unknown", action="inference",
                outcome="success", details=details))
        except Exception:
            pass

    def _tenant_disallows_internet(self) -> bool:
        """True if the requesting key's linked tenant class has
        allow_internet=False. Unlinked keys are unaffected (opt-in layer,
        matching the tenant rate-limit enforcement added in Pass 164)."""
        from aictl.core.tenant import get_tenant_class
        tenant = self._current_tenant()
        if tenant is None:
            return False
        tc = get_tenant_class(tenant.get("tenant_class", "standard"))
        if tc.allow_internet:
            return False
        self._audit("proxy.cloud_fallback_blocked", tenant["id"],
                    tenant_class=tenant.get("tenant_class", "standard"))
        return True

    def _model_is_signed(self, model: str) -> bool:
        """True if `model` is present in the local registry AND marked signed.

        An unknown model (never registered) is treated as unsigned — unknown
        provenance is not trusted provenance."""
        if not model or not self.store:
            return False
        try:
            for m in self.store.list_models():
                if m.get("name") == model and m.get("signed"):
                    return True
        except Exception:
            return False
        return False

    def _model_trust_ok(self, model: str) -> tuple[bool, str]:
        """Model-trust gate (P1 global trust_policy + P2 tenant
        require_signed_models). Returns (allowed, reason).

        Strictness resolution (strictest wins):
          - tenant.require_signed_models True  -> STRICT (block unsigned)
          - global trust_policy == 'enforce'   -> STRICT
          - global trust_policy == 'disabled'  -> allow, no check
          - otherwise ('warn', default)        -> allow, audit an unsigned warning

        A signed model always passes. Enforcement is opt-in: default config is
        'warn' and no tenant requires signing, so out-of-the-box behavior is
        unchanged — nothing is ever blocked until an operator asks for it."""
        from aictl.core.config import load_config
        from aictl.core.tenant import get_tenant_class

        policy = load_config(self.store.dir if self.store else None).trust_policy
        tenant = self._current_tenant()
        tenant_requires = (
            tenant is not None
            and get_tenant_class(tenant.get("tenant_class", "standard")).require_signed_models
        )

        strict = tenant_requires or policy == "enforce"
        if not strict and policy == "disabled":
            return True, ""
        if self._model_is_signed(model):
            return True, ""
        if strict:
            who = f"tenant '{tenant['id']}'" if tenant_requires else "trust_policy=enforce"
            self._audit("proxy.unsigned_model_blocked", model or "(none)",
                        reason=who)
            return False, (f"Model '{model}' is not a signed/verified model and "
                           f"{who} requires signed models. Register + verify it "
                           f"(aictl model verify {model}) or relax the policy.")
        # warn mode: allow, but leave an audit trail of the unsigned serve
        self._audit("proxy.unsigned_model_served", model or "(none)",
                    action="allow", outcome="warning")
        return True, ""

    def _try_cloud_fallback(self, body: dict[str, Any]) -> bool:
        """Attempt cloud provider fallback. Returns True if successful."""
        try:
            # A tenant whose class disallows internet egress must NEVER be
            # routed to an external cloud API — even when local engines are
            # down and fallback is globally enabled. `allow_internet` (like
            # max_requests_per_min before Pass 164) had no runtime consumer
            # anywhere in the codebase; a regulated/air-gapped tenant would
            # otherwise silently leak its request to a cloud provider the
            # moment local engines became unreachable.
            if self._tenant_disallows_internet():
                return False

            from aictl.runtime.fallback import load_fallback_config, cloud_completion
            config = load_fallback_config(self.store.dir if self.store else None)
            if not config.enabled:
                return False

            messages = body.get("messages", [])
            model = body.get("model", "")
            max_tokens = body.get("max_tokens", 0)

            result = cloud_completion(config, messages, model=model, max_tokens=max_tokens)
            if result is None:
                return False

            # Meter cloud usage
            self._meter_tokens(body, json.dumps(result).encode())

            # Audit cloud fallback
            from aictl.core.audit import AuditLog, AuditEntry
            log = AuditLog(self.store.dir if self.store else None)
            log.write(AuditEntry(
                event="proxy.cloud_fallback",
                resource=result.get("_aios_provider", "unknown"),
            ))

            result_bytes = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-AIOS-Engine", "cloud-fallback")
            self.send_header("X-AIOS-Provider", result.get("_aios_provider", ""))
            self.end_headers()
            self.wfile.write(result_bytes)
            return True
        except Exception:
            return False

    def _record_genai_span(self, request_body: Any, response_bytes: Any, decision: Any, start_ns: Any, end_ns: Any) -> None:
        """Record a GenAI span for OTel export."""
        try:
            from aictl.metrics.genai_spans import span_from_proxy_request
            resp = json.loads(response_bytes)
            span = span_from_proxy_request(
                request_body, resp,
                engine=decision.selected_engine,
                endpoint=decision.endpoint,
                start_ns=start_ns, end_ns=end_ns,
            )
            span.router_score = decision.score

            if self.store:
                spans_path = self.store.dir / "genai_spans.jsonl"
                from dataclasses import asdict
                from aictl.core.filelock import file_lock
                data = (json.dumps(asdict(span)) + "\n").encode("utf-8")
                with file_lock(spans_path), open(spans_path, "a+b", buffering=0) as f:
                    end = f.seek(0, 2)
                    if end:
                        f.seek(-1, 2)
                        if f.read(1) != b"\n":
                            data = b"\n" + data
                    try:
                        if f.write(data) != len(data):
                            raise OSError("short GenAI span log write")
                    except OSError:
                        f.truncate(end)
                        raise
        except Exception:
            pass  # best-effort; failure is non-critical

    def _read_body(self) -> dict[str, Any]:
        """Read and return data from the source."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (ValueError, TypeError):
            length = 0
        # Must be `<= 0`, not `== 0`: a NEGATIVE Content-Length survives the
        # `min(length, _MAX_BODY_BYTES)` cap (min(-5, cap) == -5) and then
        # `rfile.read(-5)` reads until EOF — defeating the 100 MB memory-
        # exhaustion guard this cap exists to enforce. Treat any non-positive
        # length as "no body" (matches aiosd._read_body).
        if length <= 0:
            return {}
        length = min(length, _MAX_BODY_BYTES)
        data = json.loads(self.rfile.read(length))
        if not isinstance(data, dict):
            raise _BodyError("request body must be a JSON object")
        return data

    def _json(self, status: int, data: Any,
              headers: dict[str, str] | None = None) -> None:
        """Serialize and send a JSON response."""
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        origin = cors_origin(self)
        if origin is not None:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Vary", "Origin")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _raw_response(self, status: int, body: bytes) -> None:
        """Send a raw HTTP response with body."""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, msg: str, extra: dict[str, Any] | None = None,
               headers: dict[str, str] | None = None) -> None:
        """Build a JSON-RPC 2.0 error response dict."""
        data = {"error": {"message": msg, "type": "aios_proxy_error"}}
        if extra:
            data["error"].update(extra)
        self._json(status, data, headers=headers)


def serve_proxy(host: str = DAEMON_HOST, port: int = PROXY_PORT,
                store: StateStore | None = None) -> None:
    """Start the completions proxy."""
    if store is None:
        store = StateStore()
    ProxyHandler.store = store
    tracker = prefix_route.get_default_tracker()
    was_persisting = tracker.persistence_enabled()
    with HTTPServer((host, port), ProxyHandler) as server:
        setattr(server, "aios_bind_host", host)
        print(f"AI OS completions proxy on http://{host}:{port}/v1/chat/completions")
        prefix_route.truncate_reuse_log()
        tracker.enable_persistence()
        try:
            server.serve_forever()
        finally:
            tracker.flush_reuse()
            tracker.enable_persistence(was_persisting)
