"""aictl fair scheduler — live least-service-first admission (IMPROVEMENTS.md item M).

Pass 190 shipped `core/fairness.py`, which *reports* Jain's index but makes no
decision. This module is the decision half: given per-entity service already
received, it says whether a tenant should yield right now so a starved one can
proceed.

**This is not VTC.** The VTC paper (arXiv:2401.00588, OSDI '24) is the
motivating work, but its exact virtual-counter update — specifically the
input/output token weighting and the precise counter-lift rule for a newly
arriving client — could not be verified from this environment: arxiv.org and
every secondary source carrying the formula are egress-blocked, the same wall
Pass 190 documented. Rather than ship a guessed formula under the paper's
name, this implements the two properties that *are* consistently reported
across sources and are textbook on their own:

  * **Least-service-first.** Order by cumulative service received, not by
    arrival, so a heavy tenant cannot crowd out a light one.
  * **New-arrival lift.** A client with no history starts at the current
    minimum rather than at zero. Starting at zero would let a fresh (or
    deliberately recycled) identity monopolize the queue until it caught up
    with everyone else — the obvious way to game least-service-first.

Service is measured in tokens, weighted so output costs more than input,
because decode is the scarce resource. The weight is configurable and its
default is an *engineering choice*, not a number from the paper — the
docstring says so rather than implying a citation it cannot support.

Advisory-by-default, like everything else here: `should_admit` is a pure
function over data `TokenMeter` already records, and nothing calls it until
`fair_share_policy` is turned on.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import heapq
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from aictl.core.metering import TokenBucket

# Output tokens cost more than input: prefill is parallel, decode is
# sequential and holds KV cache for the life of the request. 2.0 is a
# conservative engineering default and is overridable — it is NOT the weight
# from the VTC paper, which could not be read from this environment.
DEFAULT_OUTPUT_WEIGHT = 2.0

# How far above the fair share an entity must be before it is asked to yield.
# 1.0 would defer anyone even marginally ahead, which thrashes; 2.0 means
# "using more than double your share while someone is starved".
DEFAULT_YIELD_RATIO = 2.0


@dataclass
class AdmissionDecision:
    """Whether an entity should proceed now, and the arithmetic behind it."""
    admit: bool
    entity_id: str = ""
    service: float = 0.0          # weighted tokens this entity has consumed
    fair_share: float = 0.0       # weighted tokens per entity if split evenly
    ratio: float = 0.0            # service / fair_share (0 when no data)
    reason: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "admit": self.admit,
            "entity_id": self.entity_id,
            "service": round(self.service, 2),
            "fair_share": round(self.fair_share, 2),
            "ratio": round(self.ratio, 3),
            "reason": self.reason,
        }


def weighted_service(bucket: "TokenBucket",
                     output_weight: float = DEFAULT_OUTPUT_WEIGHT) -> float:
    """Service received by one entity, in output-weighted tokens."""
    return float(bucket.prompt_tokens) + float(bucket.completion_tokens) * output_weight


def new_arrival_service(buckets: list["TokenBucket"],
                        output_weight: float = DEFAULT_OUTPUT_WEIGHT) -> float:
    """Starting service credited to an entity with no history.

    The current minimum, not zero. At zero, a fresh identity outranks every
    established one until it catches up — so anyone could reset their priority
    by rotating API keys. Crediting the minimum gives a genuine newcomer
    immediate access without handing out an exploitable advantage.
    """
    if not buckets:
        return 0.0
    return min(weighted_service(b, output_weight) for b in buckets)


def should_admit(
    entity_id: str,
    buckets: list["TokenBucket"],
    *,
    output_weight: float = DEFAULT_OUTPUT_WEIGHT,
    yield_ratio: float = DEFAULT_YIELD_RATIO,
) -> AdmissionDecision:
    """Decide whether `entity_id` should proceed now.

    Defers only when the entity is using more than `yield_ratio` times an even
    split *and* some other entity is below it — deferring when nobody is
    starved would throttle a single tenant for no one's benefit, which is not
    fairness, just a slower system.

    Never raises, and admits on every uncertainty: an unknown entity, a single
    tenant, or no usage data all yield admit=True. A fairness mechanism that
    fails closed would deny service on missing data, which is far worse than
    the unfairness it prevents.
    """
    if not entity_id or not buckets:
        return AdmissionDecision(admit=True, entity_id=entity_id,
                                 reason="no usage data — nothing to be unfair about")

    services = {b.entity_id: weighted_service(b, output_weight) for b in buckets}
    if len(services) < 2:
        return AdmissionDecision(admit=True, entity_id=entity_id,
                                 reason="single entity — fair share is undefined")

    total = sum(services.values())
    if total <= 0:
        return AdmissionDecision(admit=True, entity_id=entity_id,
                                 reason="no tokens consumed yet")

    # An entity with no bucket is a genuine newcomer: credit it the minimum
    # rather than zero, so identity rotation cannot buy priority.
    mine = services.get(entity_id)
    if mine is None:
        mine = new_arrival_service(buckets, output_weight)

    fair_share = total / len(services)
    starved = min(services.values())

    # Only meaningful if somebody is actually behind this entity.
    if mine <= starved:
        return AdmissionDecision(admit=True, entity_id=entity_id, service=mine,
                                 fair_share=fair_share,
                                 ratio=mine / fair_share if fair_share else 0.0,
                                 reason="least-served entity — always admitted")

    # Compare against the least-served entity, NOT against the even share.
    # With N entities the share-ratio is bounded above by N, so with two
    # tenants a hog taking 98% of all tokens scores 1.96 and slips under a
    # threshold of 2.0 — the gate would be a no-op in the commonest
    # multi-tenant case. Measuring "how many times more than the starved
    # entity" is unbounded and expresses the actual intent.
    #
    # The floor keeps a bucket sitting at zero from deferring every other
    # tenant at once: without it, base=0 makes any nonzero usage infinitely
    # over the limit and the whole system stalls behind one idle account.
    base = max(starved, fair_share * 0.01)
    ratio = mine / base if base > 0 else 0.0

    if ratio > yield_ratio:
        return AdmissionDecision(
            admit=False, entity_id=entity_id, service=mine,
            fair_share=fair_share, ratio=ratio,
            reason=(f"has used {ratio:.1f}x the least-served entity "
                    f"({mine:.0f} vs {starved:.0f} weighted tokens)"),
        )

    return AdmissionDecision(admit=True, entity_id=entity_id, service=mine,
                             fair_share=fair_share, ratio=ratio,
                             reason=(f"within {yield_ratio:.1f}x of the least-served "
                                     "entity"))


def rank_by_service(buckets: list["TokenBucket"],
                    output_weight: float = DEFAULT_OUTPUT_WEIGHT) -> list[str]:
    """Entity ids ordered least-served first — the scheduling order itself."""
    return [b.entity_id for b in
            sorted(buckets, key=lambda b: weighted_service(b, output_weight))]


# ── Bounded in-process FairQueue (queue-and-release) ─────────────────────────

DEFAULT_FAIR_QUEUE_MAX_DEPTH = 32
DEFAULT_FAIR_QUEUE_TIMEOUT_SECS = 10.0
DEFAULT_FAIR_QUEUE_MAX_CONCURRENT = 8


@dataclass
class QueueTicket:
    """Result of attempting to acquire a slot from FairQueue."""
    admitted: bool
    entity_id: str = ""
    waited_ms: float = 0.0
    reason: str = ""
    ticket_id: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "admitted": self.admitted,
            "entity_id": self.entity_id,
            "waited_ms": round(self.waited_ms, 2),
            "reason": self.reason,
            "ticket_id": self.ticket_id,
        }


class FairQueue:
    """Thread-safe, bounded, least-service-first queue-and-release scheduler.

    Replaces immediate 503 rejection when `fair_share_queue_enabled` is True:
    requests wait in a min-heap ordered by `(service, arrival_seq)` so the
    least-served tenant is always released first when a concurrency slot opens.
    Bounded by `max_depth` and per-request `timeout` so heavy bursts still shed
    load cleanly with 503 instead of piling up unbounded threads.
    """

    def __init__(
        self,
        max_concurrent: int = DEFAULT_FAIR_QUEUE_MAX_CONCURRENT,
        max_depth: int = DEFAULT_FAIR_QUEUE_MAX_DEPTH,
    ) -> None:
        self._max_concurrent = max(1, int(max_concurrent))
        self._max_depth = max(1, int(max_depth))
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._active = 0
        self._seq = 0
        self._next_ticket_id = 1
        self._active_tickets: set[int] = set()
        # Heap entries: (priority_service, seq, cancelled_flag_list)
        self._waiters: list[tuple[float, int, list[bool]]] = []
        self._live_waiters = 0
        # Counters
        self._admitted_total = 0
        self._queued_total = 0
        self._timed_out_total = 0
        self._rejected_full_total = 0

    def configure(
        self,
        *,
        max_concurrent: int | None = None,
        max_depth: int | None = None,
    ) -> None:
        """Update queue bounds live (e.g. after config reload)."""
        with self._cond:
            if max_concurrent is not None and max_concurrent >= 1:
                self._max_concurrent = int(max_concurrent)
            if max_depth is not None and max_depth >= 1:
                self._max_depth = int(max_depth)
            self._cond.notify_all()

    def _prune_head_locked(self) -> None:
        while self._waiters and self._waiters[0][2][0]:
            heapq.heappop(self._waiters)

    def acquire(
        self,
        entity_id: str,
        service: float,
        *,
        timeout: float = DEFAULT_FAIR_QUEUE_TIMEOUT_SECS,
        should_yield: bool = False,
    ) -> QueueTicket:
        """Acquire an execution slot, waiting in least-service-first order if needed.

        When `should_yield` is True (the entity exceeded `yield_ratio`), the
        request is queued behind any lower-service waiters; if no slots are
        occupied and no lower-service tenant is waiting, it still gets released
        promptly rather than stalling an idle server.
        """
        start = time.monotonic()
        deadline = start + max(0.0, float(timeout))
        # Slightly penalize yielding entities only as a tie-breaker against
        # non-yielding entities at identical service, while keeping service order.
        priority = float(service) + (1e-6 if should_yield else 0.0)

        with self._cond:
            self._prune_head_locked()
            # Fast path: slot available, not yielding (or server completely idle
            # with no waiters), and no lower-service waiter ahead.
            if (
                self._active < self._max_concurrent
                and (not should_yield or (self._active == 0 and not self._waiters))
                and (not self._waiters or priority <= self._waiters[0][0])
            ):
                tid = self._issue_ticket_locked()
                return QueueTicket(
                    admitted=True,
                    entity_id=entity_id,
                    waited_ms=0.0,
                    reason="admitted immediately",
                    ticket_id=tid,
                )

            if self._live_waiters >= self._max_depth:
                self._rejected_full_total += 1
                return QueueTicket(
                    admitted=False,
                    entity_id=entity_id,
                    waited_ms=(time.monotonic() - start) * 1000.0,
                    reason=f"fair queue full ({self._max_depth} waiting)",
                )

            self._seq += 1
            seq = self._seq
            cancelled = [False]
            entry = (priority, seq, cancelled)
            heapq.heappush(self._waiters, entry)
            self._live_waiters += 1
            self._queued_total += 1

            try:
                while True:
                    self._prune_head_locked()
                    is_head = bool(self._waiters and self._waiters[0][1] == seq)
                    if is_head and self._active < self._max_concurrent:
                        heapq.heappop(self._waiters)
                        cancelled[0] = True
                        self._live_waiters -= 1
                        tid = self._issue_ticket_locked()
                        waited_ms = (time.monotonic() - start) * 1000.0
                        return QueueTicket(
                            admitted=True,
                            entity_id=entity_id,
                            waited_ms=waited_ms,
                            reason="admitted after queue wait",
                            ticket_id=tid,
                        )

                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        cancelled[0] = True
                        self._live_waiters -= 1
                        self._prune_head_locked()
                        self._timed_out_total += 1
                        waited_ms = (time.monotonic() - start) * 1000.0
                        return QueueTicket(
                            admitted=False,
                            entity_id=entity_id,
                            waited_ms=waited_ms,
                            reason=f"fair queue timeout after {timeout:.2f}s",
                        )

                    self._cond.wait(timeout=remaining)
            except BaseException:
                if not cancelled[0]:
                    cancelled[0] = True
                    self._live_waiters -= 1
                    self._prune_head_locked()
                raise

    def _issue_ticket_locked(self) -> int:
        self._active += 1
        self._admitted_total += 1
        tid = self._next_ticket_id
        self._next_ticket_id += 1
        self._active_tickets.add(tid)
        return tid

    def release(self, ticket: QueueTicket | None) -> None:
        """Release a previously acquired ticket and wake waiting requests."""
        if ticket is None or not ticket.admitted or ticket.ticket_id == 0:
            return
        with self._cond:
            if ticket.ticket_id in self._active_tickets:
                self._active_tickets.remove(ticket.ticket_id)
                self._active = max(0, self._active - 1)
                self._cond.notify_all()

    def stats(self) -> dict[str, Any]:
        """Snapshot of current queue occupancy and lifetime counters."""
        with self._lock:
            return {
                "active": self._active,
                "waiting": self._live_waiters,
                "max_concurrent": self._max_concurrent,
                "max_depth": self._max_depth,
                "admitted_total": self._admitted_total,
                "queued_total": self._queued_total,
                "timed_out_total": self._timed_out_total,
                "rejected_full_total": self._rejected_full_total,
            }


_default_fair_queue: FairQueue | None = None
_default_queue_lock = threading.Lock()


def get_default_fair_queue() -> FairQueue:
    """Return the process-wide default FairQueue instance."""
    global _default_fair_queue
    with _default_queue_lock:
        if _default_fair_queue is None:
            _default_fair_queue = FairQueue()
        return _default_fair_queue


def reset_default_fair_queue() -> None:
    """Reset the default FairQueue (for test isolation)."""
    global _default_fair_queue
    with _default_queue_lock:
        _default_fair_queue = None
