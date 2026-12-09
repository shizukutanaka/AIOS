"""Token metering: per-tenant and per-apikey token tracking with quotas.

LLM inference costs scale with tokens, not CPU-hours. This module provides:
  - Token counting per API key and tenant
  - Configurable quotas (tokens/day, tokens/month)
  - Rate limiting (tokens/minute)
  - Cost attribution (tokens × price-per-token)
  - Quota enforcement (reject requests when exceeded)

Storage: ~/.aios/metering.json (rotated daily)
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TypeGuard, TypedDict

from aictl.core.constants import (
    METERING_EVENT_TOKENS_MAX,
    METERING_WINDOW_TAIL_BYTES,
)
from aictl.core.filelock import file_lock


class MeteringRecordTypeError(TypeError):
    """Type rejection for a metering record, with a stable aggregate reason."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class MeteringRecordValueError(ValueError):
    """Value rejection for a metering record, with a stable aggregate reason."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class RecordRejectionStats(TypedDict):
    """Privacy-safe aggregate of write-side record validation rejections."""

    total: int
    reasons: dict[str, int]


# Closed set of aggregate labels emitted for rejected records. Keeping this
# fixed matters twice over: Prometheus label cardinality stays bounded, and a
# corrupt/hand-edited advisory file cannot turn a label into a side channel for
# entity ids, model names, or usage values.
_RECORD_REJECTION_REASONS = frozenset({
    "invalid_entity_id_type",
    "invalid_entity_id_empty",
    "invalid_entity_type",
    "invalid_prompt_tokens_type",
    "invalid_prompt_tokens_non_finite",
    "invalid_prompt_tokens_non_integral",
    "invalid_prompt_tokens_out_of_range",
    "invalid_completion_tokens_type",
    "invalid_completion_tokens_non_finite",
    "invalid_completion_tokens_non_integral",
    "invalid_completion_tokens_out_of_range",
})


# Closed set of aggregate labels for legacy-reconstruction quarantine
# (see _reconstruct_minute_windows). One label per validation an event can
# fail once it is attributable to an entity: its timestamp is not a finite
# number, so it cannot be placed in any window, or one of its token counts
# fails the readers' canonical rule. Fixed for the same two reasons as
# _RECORD_REJECTION_REASONS: bounded Prometheus label cardinality, and a
# corrupt/hand-edited bucket file cannot turn a key into a side channel
# for entity ids or raw event values.
#
# Unlike record() rejections, quarantine counts are deliberately NOT
# accumulated into a persistent aggregate. The asymmetry is principled:
# a rejection happens once, at write time, and the rejected record is
# written nowhere else, so metering_rejections.json is its only trace.
# Quarantine is derived state — _reconstruct_minute_windows re-derives
# the counts from the append-only log on every load, idempotently, and
# the quarantined events themselves stay in that log, re-derivable at
# any time. A counter incremented at derivation time would count loads,
# not events; folding the derived count in only at save time would need
# two-file atomicity for an advisory number. The population is also
# closed: record() canonicalizes everything it writes, so only legacy
# (pre-minute-tracking) reconstruction can quarantine, and while an
# entity stays legacy the window-scoped count and reasons below are
# re-derived and surfaced on every load. They clear only when the
# window heals — the fail-closed episode they describe is over, and the
# historical events remain in the log for anyone who needs them.
_QUARANTINE_REASONS = frozenset({
    "invalid_timestamp",
    "invalid_token_count",
})


def _finite_number(value: object) -> TypeGuard[int | float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return isinstance(value, int) or math.isfinite(value)


def _finite_token_count(value: object, maximum: int) -> int | None:
    """Return an integral non-negative token count, or None when invalid."""
    if not _finite_number(value):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    if value < 0 or value > maximum:
        return None
    return int(value)


def _record_token_count(value: object, field_name: str) -> int:
    """Canonicalize one caller-supplied token count for a new metering event.

    Negative finite values retain `record()`'s documented defensive clamp to
    zero. Values the window reader would reject as corruption — bools,
    non-numeric objects, non-finite numbers, positive fractions, and counts
    outside signed 64-bit range — are rejected before either the cumulative
    bucket or the JSONL event is written.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MeteringRecordTypeError(
            f"invalid_{field_name}_type",
            f"{field_name} must be a finite integer token count")
    if not _finite_number(value):
        raise MeteringRecordValueError(
            f"invalid_{field_name}_non_finite", f"{field_name} must be finite")
    if value < 0:
        return 0
    canonical = _finite_token_count(value, METERING_EVENT_TOKENS_MAX)
    if canonical is None:
        reason = (f"invalid_{field_name}_non_integral"
                  if isinstance(value, float) and not value.is_integer()
                  else f"invalid_{field_name}_out_of_range")
        raise MeteringRecordValueError(
            reason,
            f"{field_name} must be integral and at most {METERING_EVENT_TOKENS_MAX}")
    return canonical


@dataclass
class TokenBucket:
    """Token usage tracking for a single entity (apikey or tenant)."""
    entity_id: str
    entity_type: str = "apikey"      # apikey | tenant
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    request_count: int = 0
    first_request_at: float = 0.0
    last_request_at: float = 0.0
    # Quotas
    quota_tokens_per_day: int = 0    # 0 = unlimited
    quota_tokens_per_month: int = 0
    quota_tokens_per_minute: int = 0
    # Daily/monthly/minute tracking
    tokens_today: int = 0
    tokens_this_month: int = 0
    tokens_this_minute: int = 0
    today_date: str = ""
    month_date: str = ""
    minute_start: float = 0.0        # epoch seconds of the current 60s window
    # Whether tokens_this_minute is complete evidence. Only a legacy bucket
    # (written before minute tracking existed) can load with False: its
    # window is rebuilt from the metering log, and log events that fail
    # validation are quarantined instead of counted, which leaves the
    # rebuilt window partial. record() cannot verify the per-minute quota
    # against partial evidence, so it fails that check closed until the
    # window expires and this flips back to True on the reset.
    minute_window_complete: bool = True
    # How many log events were quarantined while rebuilding this window
    # (see _reconstruct_minute_windows). The count is positional, like the
    # taint itself: it charges only events against the current window, so
    # it is nonzero exactly when quarantine is (part of) why the window is
    # incomplete. It is operator observability — the bool alone cannot say
    # whether one event or a thousand were lost — persisted with the
    # bucket so the status surfaces that already carry
    # minute_window_complete show the scale alongside it, and cleared by
    # record() together with the window reset.
    minute_window_quarantined_events: int = 0
    # The same quarantined events broken down by which validation they
    # failed (labels from _QUARANTINE_REASONS; only nonzero reasons are
    # present, and the values sum to minute_window_quarantined_events).
    # The total alone cannot say whether the window lost evidence to
    # unplaceable timestamps or to corrupt token counts — the difference
    # between a clock/logging defect upstream and damaged usage records —
    # so the breakdown rides alongside it through the same surfaces.
    # Counts and fixed labels only, never event values or identifiers.
    minute_window_quarantine_reasons: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class WindowBucket:
    """Windowed usage for one entity, shaped like TokenBucket on purpose.

    Both fairness consumers substitute this for cumulative usage without
    changing their own logic: `fair_scheduler.weighted_service()` reads
    `.prompt_tokens` / `.completion_tokens`, and `fairness.compute_fairness()`
    reads `.entity_id`, `.entity_type` and `.total_tokens`. `entity_type` is
    carried for that second consumer — the first version omitted it, which
    made the window usable by the gate and not by the report.

    The metering log records no entity_type, so it defaults to the same
    "apikey" that `TokenMeter.record()` defaults to rather than being invented
    per event.
    """
    entity_id: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    entity_type: str = "apikey"

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass(frozen=True)
class WindowedUsage:
    """The result of a windowed read, including whether it is trustworthy.

    `events_excluded` counts only records excluded because they could not be
    decoded or validated. Records with valid out-of-window timestamps are
    boundary-filtered before payload validation, so they are not included.
    `exclusion_reasons` breaks that total down by stable machine-readable
    reason; each excluded record contributes to exactly one reason.

    `scan_incomplete_reasons` separately names scan-level causes of an
    incomplete result: `byte_cap` when the configured tail byte cap left part
    of the log unread, `event_cap` when the event scan cap ended the scan, and
    `os_error` when the log could not be read. The byte-cap reason includes the
    tail truncation caused by seeking into the middle of the log; it is not an
    independent completeness path. These are scan facts rather than per-record
    counts, so they are represented as a deterministic list and can coexist.
    All three fields are additive observability: the meanings of `complete`
    and `events_scanned` are unchanged.
    """
    buckets: dict[str, WindowBucket]
    window_seconds: float
    complete: bool
    events_scanned: int
    events_excluded: int = 0
    exclusion_reasons: dict[str, int] = field(default_factory=dict)
    scan_incomplete_reasons: list[str] = field(default_factory=list)

    def as_list(self) -> list[WindowBucket]:
        return list(self.buckets.values())

    def to_dict(self) -> dict[str, object]:
        return {"window_seconds": self.window_seconds,
                "complete": self.complete,
                "events_scanned": self.events_scanned,
                "events_excluded": self.events_excluded,
                "exclusion_reasons": dict(self.exclusion_reasons),
                "scan_incomplete_reasons": list(self.scan_incomplete_reasons),
                "entities": len(self.buckets)}


@dataclass
class MeteringRecord:
    """Single metering event."""
    timestamp: float
    entity_id: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    latency_ms: float = 0.0


class TokenMeter:
    """Track and enforce token usage quotas."""

    def __init__(self, state_dir: Path | None = None):
        """Initialize token meter with state directory."""
        if state_dir is None:
            from aictl.core.state import resolve_state_dir
            state_dir = resolve_state_dir()
        self.dir = state_dir
        self.dir.mkdir(parents=True, exist_ok=True)
        self._buckets_path = self.dir / "metering.json"
        self._log_path = self.dir / "metering_log.jsonl"
        self._rejections_path = self.dir / "metering_rejections.json"

    @staticmethod
    def _read_rejection_counts(path: Path) -> dict[str, int]:
        """Read sanitized rejection counts; corrupt advisory state reads as zero."""
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, OSError, RecursionError):
            return {}
        if not isinstance(loaded, dict):
            return {}
        reasons = loaded.get("reasons", {})
        if not isinstance(reasons, dict):
            return {}
        counts: dict[str, int] = {}
        for reason, count in reasons.items():
            if (reason in _RECORD_REJECTION_REASONS
                    and isinstance(count, int)
                    and not isinstance(count, bool) and count >= 0):
                counts[reason] = count
        return counts

    def rejection_stats(self) -> RecordRejectionStats:
        """Aggregate record() rejections by stable reason.

        This intentionally carries only counts and machine-readable reason
        classes: no token values, entity ids, key ids, model names, timestamps,
        or request text. It is advisory observability state, never usage
        evidence, so corrupt or absent state reads as an empty aggregate.
        """
        reasons = self._read_rejection_counts(self._rejections_path)
        return {"total": sum(reasons.values()), "reasons": dict(sorted(reasons.items()))}

    def _note_record_rejection(self, reason: str) -> None:
        """Increment the persistent rejection aggregate without affecting record()."""
        try:
            from aictl.core.atomicio import atomic_write_text
            with file_lock(self._rejections_path):
                reasons = self._read_rejection_counts(self._rejections_path)
                reasons[reason] = reasons.get(reason, 0) + 1
                total = sum(reasons.values())
                atomic_write_text(
                    self._rejections_path,
                    json.dumps({"total": total,
                                "reasons": dict(sorted(reasons.items()))},
                               sort_keys=True))
        except Exception:
            pass  # observability must never change write-path success or failure

    def record(self, entity_id: str, model: str,
               prompt_tokens: int, completion_tokens: int,
               latency_ms: float = 0.0,
               entity_type: str = "apikey") -> bool:
        """Record token usage. Returns False if quota exceeded.

        New writes are canonicalized to the shapes the metering readers
        validate: string entity metadata, a non-empty entity id, and integral
        finite token counts within signed 64-bit range. Finite negative counts
        keep the historical defensive clamp to zero; invalid positive/
        non-finite values raise before either the cumulative bucket or the
        append-only log is written.
        """
        try:
            if not isinstance(entity_id, str):
                raise MeteringRecordTypeError(
                    "invalid_entity_id_type", "entity_id must be a non-empty string")
            if not entity_id:
                raise MeteringRecordValueError(
                    "invalid_entity_id_empty", "entity_id must be a non-empty string")
            if not isinstance(entity_type, str):
                raise MeteringRecordTypeError(
                    "invalid_entity_type", "entity_type must be a string")
            prompt_tokens = _record_token_count(prompt_tokens, "prompt_tokens")
            completion_tokens = _record_token_count(completion_tokens,
                                                    "completion_tokens")
        except (MeteringRecordTypeError, MeteringRecordValueError) as exc:
            self._note_record_rejection(exc.reason)
            raise
        total = prompt_tokens + completion_tokens
        now = time.time()
        today = time.strftime("%Y-%m-%d")
        month = time.strftime("%Y-%m")

        with file_lock(self._buckets_path):
            # Load bucket
            buckets = self._load_buckets()
            bucket = buckets.get(entity_id)
            if bucket is None:
                bucket = TokenBucket(entity_id=entity_id, entity_type=entity_type,
                                     first_request_at=now)
                buckets[entity_id] = bucket

            # Reset daily/monthly/minute counters
            if bucket.today_date != today:
                bucket.tokens_today = 0
                bucket.today_date = today
            if bucket.month_date != month:
                bucket.tokens_this_month = 0
                bucket.month_date = month
            if bucket.minute_start == 0.0 or now - bucket.minute_start >= 60:
                bucket.minute_start = now
                bucket.tokens_this_minute = 0
                bucket.minute_window_complete = True
                bucket.minute_window_quarantined_events = 0
                bucket.minute_window_quarantine_reasons = {}

            # Check quotas BEFORE recording
            if bucket.quota_tokens_per_day > 0:
                if bucket.tokens_today + total > bucket.quota_tokens_per_day:
                    return False  # Daily quota exceeded

            if bucket.quota_tokens_per_month > 0:
                if bucket.tokens_this_month + total > bucket.quota_tokens_per_month:
                    return False  # Monthly quota exceeded

            if bucket.quota_tokens_per_minute > 0:
                if not bucket.minute_window_complete:
                    return False  # Legacy minute window is partial evidence
                if bucket.tokens_this_minute + total > bucket.quota_tokens_per_minute:
                    return False  # Per-minute rate limit exceeded

            # Record
            bucket.prompt_tokens += prompt_tokens
            bucket.completion_tokens += completion_tokens
            bucket.total_tokens += total
            bucket.tokens_today += total
            bucket.tokens_this_month += total
            bucket.tokens_this_minute += total
            bucket.request_count += 1
            bucket.last_request_at = now

            self._save_buckets(buckets)

            # Append to log
            record = MeteringRecord(
                timestamp=now, entity_id=entity_id, model=model,
                prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                total_tokens=total, latency_ms=latency_ms,
            )
            data = (json.dumps(asdict(record)) + "\n").encode("utf-8")
            with file_lock(self._log_path), open(self._log_path, "a+b", buffering=0) as f:
                end = f.seek(0, 2)
                if end:
                    f.seek(-1, 2)
                    if f.read(1) != b"\n":
                        data = b"\n" + data
                try:
                    if f.write(data) != len(data):
                        raise OSError("short metering log write")
                except OSError:
                    f.truncate(end)
                    raise

        return True

    def window_usage(self, window_seconds: float, *,
                     now: float | None = None,
                     max_events: int | None = None,
                     tail_bytes: int | None = None) -> "WindowedUsage":
        """Per-entity prompt/completion tokens within a recent time window.

        metering_log.jsonl was written by `record()` and read by nothing — a
        write-only, unbounded log. It is the only place carrying a per-event
        prompt/completion split with a real timestamp, so it is what a rolling
        window has to be built from: `TokenBucket.tokens_today` and friends
        reset on calendar boundaries rather than sliding, and carry no split,
        so a windowed weighted service is simply not expressible from them.

        Read from the tail, newest first, under two caps so the cost cannot
        grow with the log. The scan cannot stop at the first record older than
        the cutoff: file order is append order, not timestamp order, and a
        clock step can leave an in-window record behind an older-stamped one.
        The caps are therefore a bound on scan work, not only on in-window
        events. If either cap is hit before the bounded tail is covered, the
        result is marked `complete=False` — the caller then has partial data
        and knows it, rather than a confident-looking undercount. Decoded
        records whose values cannot be validated are excluded; when such a
        record is inside the window (or cannot even be placed relative to it),
        the result is likewise incomplete because usage coverage is unknown.
        Undecodable non-empty lines are also incomplete evidence rather than
        silently clean input: metering updates the cumulative bucket before
        appending, so a crash-torn line may represent real usage.
        """
        from aictl.core.constants import (
            METERING_WINDOW_MAX_EVENTS,
            METERING_WINDOW_TAIL_BYTES,
        )

        cap_events = METERING_WINDOW_MAX_EVENTS if max_events is None else max_events
        cap_bytes = METERING_WINDOW_TAIL_BYTES if tail_bytes is None else tail_bytes
        now = time.time() if now is None else now
        cutoff = now - max(0.0, window_seconds)

        totals: dict[str, list[int]] = {}
        scanned = 0
        complete = True
        events_excluded = 0
        exclusion_reasons: dict[str, int] = {}
        scan_incomplete_reasons: set[str] = set()

        def note_excluded(reason: str) -> None:
            nonlocal events_excluded
            events_excluded += 1
            exclusion_reasons[reason] = exclusion_reasons.get(reason, 0) + 1

        try:
            size = self._log_path.stat().st_size
            with open(self._log_path, "rb") as handle:
                start = max(0, size - cap_bytes)
                handle.seek(start)
                chunk = handle.read()
            lines = chunk.split(b"\n")
            if start > 0 and lines:
                lines.pop(0)          # a partial line the seek cut in half
            truncated = start > 0
            if truncated:
                scan_incomplete_reasons.add("byte_cap")
            tail_covered = True
            for raw in reversed(lines):
                if not raw.strip():
                    continue
                if scanned >= cap_events:
                    complete = False
                    tail_covered = False
                    scan_incomplete_reasons.add("event_cap")
                    break
                scanned += 1
                try:
                    event = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    # A torn or otherwise undecodable line may be usage that
                    # was metered cumulatively before a crash interrupted the
                    # append. Skip the bytes so one line cannot fail the whole
                    # read, but do not claim the window is complete.
                    complete = False
                    note_excluded("undecodable_line")
                    continue
                if not isinstance(event, dict):
                    # A committed JSON value that is not a metering event
                    # carries no timestamp by which it could be excluded. Its
                    # coverage is likewise unknowable.
                    complete = False
                    note_excluded("non_object_event")
                    continue
                timestamp = event.get("timestamp")
                if not _finite_number(timestamp):
                    # The event cannot even be placed relative to [cutoff, now],
                    # so it may represent uncounted in-window usage. Excluding
                    # it is necessary but not sufficient: the answer is partial.
                    complete = False
                    note_excluded("invalid_timestamp")
                    continue
                if timestamp < cutoff:
                    # Older than the window, but not a stop condition: a later
                    # line in append order can carry an older timestamp after
                    # a clock step, while an earlier line can still belong to
                    # the window. Only the byte/event caps may end the scan.
                    continue
                if timestamp > now:
                    # The window ends at `now`, so an event after it is outside
                    # by definition. Reachable without any hand-editing: the
                    # wall clock stepping backwards (NTP at boot, a resumed VM
                    # snapshot) leaves pre-step records stamped ahead of every
                    # post-step `now`. Counted, they would inflate the window —
                    # and keep inflating it for the whole rewind duration,
                    # since no event ever crosses above them — which the live
                    # fair-share gate reads as heavier usage than exists.
                    # Skipped here, they re-enter the window on their own once
                    # the clock catches up to them.
                    continue
                entity = event.get("entity_id")
                if not isinstance(entity, str) or not entity:
                    complete = False
                    note_excluded("invalid_entity_id")
                    continue
                prompt_tokens = _finite_token_count(
                    event.get("prompt_tokens"), METERING_EVENT_TOKENS_MAX)
                completion_tokens = _finite_token_count(
                    event.get("completion_tokens"), METERING_EVENT_TOKENS_MAX)
                if prompt_tokens is None or completion_tokens is None:
                    # This is known in-window usage whose amount cannot be
                    # trusted. Dropping the event keeps the arithmetic clean,
                    # but the window no longer covers all usage, so callers
                    # that enforce admission must use their incomplete-window
                    # fallback rather than this partial answer.
                    complete = False
                    note_excluded("invalid_token_counts")
                    continue
                bucket = totals.setdefault(entity, [0, 0])
                bucket[0] += prompt_tokens
                bucket[1] += completion_tokens
            else:
                # Ran out of lines, so the bounded tail was fully inspected.
                # That covers the window only if we read the whole file.
                tail_covered = not truncated
            if not tail_covered:
                complete = False
        except FileNotFoundError:
            # No log yet: an empty window is the truthful answer, and it is
            # complete — there genuinely is no usage in it.
            return WindowedUsage({}, window_seconds, True, 0)
        except OSError:
            return WindowedUsage({}, window_seconds, False, 0,
                                 scan_incomplete_reasons=["os_error"])

        return WindowedUsage(
            {name: WindowBucket(name, counts[0], counts[1])
             for name, counts in totals.items()},
            window_seconds, complete, scanned,
            events_excluded=events_excluded,
            exclusion_reasons=exclusion_reasons,
            scan_incomplete_reasons=sorted(scan_incomplete_reasons))

    def get_usage(self, entity_id: str) -> TokenBucket | None:
        """Get usage."""
        buckets = self._load_buckets()
        return buckets.get(entity_id)

    def set_quota(self, entity_id: str, *,
                  per_day: int | None = None, per_month: int | None = None,
                  per_minute: int | None = None) -> None:
        """Set token quotas for an entity. Pass 0 to reset a quota to unlimited."""
        with file_lock(self._buckets_path):
            buckets = self._load_buckets()
            bucket = buckets.get(entity_id)
            if bucket is None:
                bucket = TokenBucket(entity_id=entity_id)
                buckets[entity_id] = bucket
            if per_day is not None:
                bucket.quota_tokens_per_day = per_day
            if per_month is not None:
                bucket.quota_tokens_per_month = per_month
            if per_minute is not None:
                bucket.quota_tokens_per_minute = per_minute
            self._save_buckets(buckets)

    def list_usage(self) -> list[TokenBucket]:
        """List usage."""
        return list(self._load_buckets().values())

    def estimate_cost(self, entity_id: str,
                      price_per_million_input: float = 0.15,
                      price_per_million_output: float = 0.60) -> float:
        """Estimate cost in USD for an entity's usage."""
        bucket = self.get_usage(entity_id)
        if bucket is None:
            return 0.0
        input_cost = (bucket.prompt_tokens / 1_000_000) * price_per_million_input
        output_cost = (bucket.completion_tokens / 1_000_000) * price_per_million_output
        return round(input_cost + output_cost, 4)

    def _reconstruct_minute_windows(
            self, entity_ids: set[str]
            ) -> dict[str, tuple[float, int, bool, int, dict[str, int]]]:
        """Rebuild legacy per-minute windows from the metering log.

        Returns (window start, tokens in window, window complete,
        quarantined events, quarantine reasons) per entity. The count
        charges quarantined events against the window they taint — it
        resets when a newer window supersedes the tainted one, matching
        the taint — so an operator can tell how much evidence a window
        lost, not only that it lost some. The reasons break that count
        down by the validation each event failed (labels from
        _QUARANTINE_REASONS, nonzero only, summing to the count), with
        the same positional semantics. In the truncated-tail case the
        count covers the tail's final window grouping, like the total it
        accompanies.

        Policy for pre-minute-tracking buckets is quarantine, chosen over
        the alternatives the data rules out:

        - Strict reject (dropping the bucket or failing the load) would
          also drop the cumulative usage and the entity's configured
          quotas stored in the same bucket; a dropped quota reads as
          unlimited, which fails far more open than the defect it fixes.
        - Normalize (the previous `max(0, int(value))`) silently rewrote
          stored values — negative counts clamped, fractional counts
          truncated into an undercount — the same silent-substitution
          pattern `window_usage()` and `record()` validation removed.

        So each event is validated with the readers' canonical rule
        (`_finite_token_count` against METERING_EVENT_TOKENS_MAX). A valid
        event counts exactly as recorded. An event attributable to one of
        the entities whose timestamp or token counts fail validation is
        quarantined: it contributes nothing, and the window it belongs to
        is marked incomplete, so `record()` fails the per-minute quota
        check closed until that window expires instead of enforcing
        against a partial sum. Taint is positional, matching the
        append-order window grouping: an invalid event in a superseded
        window does not taint the final one, and lines that cannot be
        attributed to an entity (undecodable, non-object, another
        entity's) taint nothing. A missing log is complete by definition
        (there is no usage to rebuild, as in `window_usage()`); any other
        read failure leaves every requested window incomplete.

        The scan itself is bounded the same way `window_usage()` bounds
        its read: only the last METERING_WINDOW_TAIL_BYTES of the log are
        inspected, so the cost cannot grow with the unbounded log (a
        read-everything scan of a 170MB log measured ~12s and ~225MB of
        RSS in a clean process, repaid on every load for as long as the
        store stays legacy, since read-only loads never save). A tail
        that reaches the start of the file reproduces the full scan
        exactly. A truncated tail cannot: its local grouping may merge
        the tail of the previous window into the final one, so neither
        the rebuilt start nor the rebuilt total is the true final
        window's. Every requested window is therefore marked incomplete,
        and its anchor is moved to the entity's last logged activity —
        the true window start is never after that, so the fail-closed
        period covers the true window's whole remaining life rather than
        expiring early on a start the scan cannot support.
        """
        starts: dict[str, float | None] = {entity: None for entity in entity_ids}
        totals = {entity: 0 for entity in entity_ids}
        tainted = {entity: False for entity in entity_ids}
        quarantined = {entity: 0 for entity in entity_ids}
        quarantine_reasons: dict[str, dict[str, int]] = {
            entity: {} for entity in entity_ids}
        last_seen: dict[str, float | None] = {entity: None for entity in entity_ids}
        try:
            size = self._log_path.stat().st_size
            with open(self._log_path, "rb") as log:
                offset = max(0, size - METERING_WINDOW_TAIL_BYTES)
                log.seek(offset)
                chunk = log.read()
        except FileNotFoundError:
            return {entity: (0.0, 0, True, 0, {}) for entity in entity_ids}
        except OSError:
            return {entity: (0.0, 0, False, 0, {}) for entity in entity_ids}
        lines = chunk.split(b"\n")
        truncated = offset > 0
        if truncated and lines:
            lines.pop(0)          # a partial line the seek cut in half
        for raw in lines:
            try:
                event = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(event, dict):
                continue
            entity = event.get("entity_id")
            if not isinstance(entity, str) or entity not in starts:
                continue
            timestamp = event.get("timestamp")
            if not _finite_number(timestamp):
                # Attributable to this entity but unplaceable in any
                # window: the current window's evidence is incomplete.
                tainted[entity] = True
                quarantined[entity] += 1
                reasons = quarantine_reasons[entity]
                reasons["invalid_timestamp"] = \
                    reasons.get("invalid_timestamp", 0) + 1
                continue
            seen = last_seen[entity]
            if seen is None or timestamp > seen:
                last_seen[entity] = timestamp
            start = starts[entity]
            if start is None or timestamp - start >= 60:
                starts[entity] = timestamp
                totals[entity] = 0
                tainted[entity] = False
                quarantined[entity] = 0
                quarantine_reasons[entity] = {}
            prompt_tokens = _finite_token_count(
                event.get("prompt_tokens"), METERING_EVENT_TOKENS_MAX)
            completion_tokens = _finite_token_count(
                event.get("completion_tokens"), METERING_EVENT_TOKENS_MAX)
            if prompt_tokens is None or completion_tokens is None:
                tainted[entity] = True
                quarantined[entity] += 1
                reasons = quarantine_reasons[entity]
                reasons["invalid_token_count"] = \
                    reasons.get("invalid_token_count", 0) + 1
                continue
            totals[entity] += prompt_tokens + completion_tokens
        result: dict[str, tuple[float, int, bool, int, dict[str, int]]] = {}
        for entity in entity_ids:
            if truncated:
                anchor = last_seen[entity]
                result[entity] = (anchor if anchor is not None else 0.0,
                                  totals[entity], False, quarantined[entity],
                                  quarantine_reasons[entity])
                continue
            start = starts[entity]
            result[entity] = (start if start is not None else 0.0,
                              totals[entity], not tainted[entity],
                              quarantined[entity], quarantine_reasons[entity])
        return result

    def _load_buckets(self) -> dict[str, TokenBucket]:
        """Load data from persistent storage."""
        if not self._buckets_path.exists():
            return {}
        try:
            data = json.loads(self._buckets_path.read_text())
            # A list/scalar-rooted file parses cleanly but `data.items()` (or a
            # non-dict per-entity value's `v.items()`) raises AttributeError —
            # uncaught, surfaced as "report a bug" for a corrupt store. Same V7
            # class as config.py/batch.py/etc.
            if not isinstance(data, dict):
                return {}
            numeric_fields = {
                "prompt_tokens", "completion_tokens", "total_tokens", "request_count",
                "first_request_at", "last_request_at", "quota_tokens_per_day",
                "quota_tokens_per_month", "quota_tokens_per_minute", "tokens_today",
                "tokens_this_month", "tokens_this_minute", "minute_start",
                "minute_window_quarantined_events",
            }
            buckets: dict[str, TokenBucket] = {}
            legacy_entities: set[str] = set()
            for k, v in data.items():
                if not isinstance(v, dict) or not isinstance(v.get("entity_id"), str):
                    continue
                if "entity_type" in v and not isinstance(v["entity_type"], str):
                    continue
                if "minute_window_complete" in v and \
                        not isinstance(v["minute_window_complete"], bool):
                    continue
                if any(field in v and
                       (isinstance(v[field], bool) or not isinstance(v[field], (int, float)))
                       for field in numeric_fields):
                    continue
                if any(field in v and not isinstance(v[field], str)
                       for field in ("today_date", "month_date")):
                    continue
                if "minute_window_quarantine_reasons" in v:
                    stored_reasons = v["minute_window_quarantine_reasons"]
                    if not isinstance(stored_reasons, dict) or any(
                            reason not in _QUARANTINE_REASONS
                            or isinstance(count, bool)
                            or not isinstance(count, int)
                            or count < 0
                            for reason, count in stored_reasons.items()):
                        continue
                try:
                    buckets[k] = TokenBucket(**{
                        key: val for key, val in v.items()
                        if key in TokenBucket.__dataclass_fields__
                    })
                    if "tokens_this_minute" not in v and "minute_start" not in v:
                        legacy_entities.add(v["entity_id"])
                except (TypeError, ValueError):
                    continue
            if legacy_entities:
                by_entity = {bucket.entity_id: bucket for bucket in buckets.values()}
                for entity, (minute_start, tokens, complete, quarantined,
                             reasons) in self._reconstruct_minute_windows(legacy_entities).items():
                    bucket = by_entity.get(entity)
                    if bucket is not None:
                        bucket.minute_start = minute_start
                        bucket.tokens_this_minute = tokens
                        bucket.minute_window_complete = complete
                        bucket.minute_window_quarantined_events = quarantined
                        bucket.minute_window_quarantine_reasons = reasons
                        if not complete and bucket.minute_start == 0.0:
                            # The log offered no usable window anchor (its
                            # attributable events were unplaceable, or it
                            # could not be read). Anchor the fail-closed
                            # window at the bucket's own last activity so
                            # it still expires on evidence, not load time.
                            bucket.minute_start = bucket.last_request_at
            return buckets
        except (json.JSONDecodeError, OSError, AttributeError, TypeError):
            return {}

    def _save_buckets(self, buckets: dict[str, TokenBucket]) -> None:
        """Persist data to storage."""
        from aictl.core.atomicio import atomic_write_text
        data = {k: asdict(v) for k, v in buckets.items()}
        # Atomic: token buckets are billing state — a crash mid-write must not
        # corrupt them.
        atomic_write_text(self._buckets_path, json.dumps(data, indent=2))
