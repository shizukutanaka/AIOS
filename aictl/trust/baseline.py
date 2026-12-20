"""Model integrity baseline — trust-on-first-use drift detection.

`verify_digest` answers "does this file match a digest I was *given*?". This
module answers the complementary question operators actually face after they've
already trusted a model: "do my local model files still have the same bytes they
had when I trusted them, or has something (bit-rot, tampering, a bad sync)
changed them since?".

It records a SHA-256 baseline for a model file or directory on first use, then
re-hashes on demand and reports per-file drift: ok / changed / missing / new.
Pure stdlib; the baseline is a JSON sidecar in the state dir.

Socratic follow-on: trust-on-first-use is only as good as the "first use". A
bare `aictl trust baseline ./models/llama3-8b` blindly hashes whatever bytes are
on disk *right now* — it can't tell "freshly pulled from a registry, digest
attested" apart from "sitting there for six months, possibly already tampered
before anyone thought to baseline it". `record()` therefore accepts an optional
`source` string so callers with real provenance (`model pull`, a manual security
review) can tag it — and `trust check`/`trust list` can then answer "how much do
I actually trust *this specific baseline's origin*", not just "does it still
match itself".
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from aictl.trust.verify import sha256_file

# Weight-file extensions worth baselining inside a model directory.
MODEL_EXTS = frozenset({".gguf", ".safetensors", ".bin", ".pt", ".pth", ".onnx"})


def model_files(path: Path) -> list[Path]:
    """The set of files to baseline for `path`.

    A single file is taken as-is; a directory is scanned recursively for known
    weight-file extensions (config/tokenizer files are ignored — they are not the
    integrity-critical bytes and churn for benign reasons).
    """
    path = Path(path)
    if path.is_file():
        return [path]
    if path.is_dir():
        return sorted(p for p in path.rglob("*")
                      if p.is_file() and p.suffix.lower() in MODEL_EXTS)
    return []


def _verification_record(base: Any) -> dict[str, Any]:
    """Return the verification-relevant view of one persisted baseline.

    A malformed record is not evidence that the file is intact. It is mapped
    to an empty digest so verification fails closed as drift instead of
    crashing (or, worse, being dropped and making the file look unbaselined).
    """
    malformed = {"digest": "", "source": "", "baseline_error": "malformed baseline record"}
    if not isinstance(base, dict):
        return dict(malformed)
    digest = base.get("digest")
    if not isinstance(digest, str):
        return dict(malformed)
    source = base.get("source", "")
    return {"digest": digest, "source": source if isinstance(source, str) else ""}


class BaselineStore:
    """Persists `{abs_path: {digest, size, recorded_at}}` as a JSON sidecar."""

    def __init__(self, state_dir: Path | None = None):
        if state_dir is None:
            from aictl.core.state import resolve_state_dir
            state_dir = resolve_state_dir()
        self.dir = Path(state_dir)
        self.path = self.dir / "trust_baseline.json"

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2, sort_keys=True))

    def record(self, target: str | Path, source: str = "") -> list[dict[str, Any]]:
        """Baseline every model file under `target`. Returns the recorded rows.

        `source` is optional provenance for *why* this baseline should be
        trusted (e.g. ``"pull:ghcr.io/org/model:tag"`` right after a registry
        pull, or a note like ``"reviewed-by-secteam"``). Left empty ("") for
        plain trust-on-first-use — a manual re-hash of whatever is on disk,
        with no claim about how it got there.
        """
        files = model_files(Path(target))
        data = self._load()
        recorded: list[dict[str, Any]] = []
        now = time.time()
        for f in files:
            key = str(f.resolve())
            entry = {
                "digest": sha256_file(f),
                "size": f.stat().st_size,
                "recorded_at": now,
                "source": source,
            }
            data[key] = entry
            recorded.append({"path": key, **entry})
        self._save(data)
        return recorded

    def check(self, target: str | Path) -> list[dict[str, Any]]:
        """Compare current files under `target` against the baseline.

        Status per file:
          ok      — present in baseline and digest matches
          changed — present in baseline but digest differs (drift!)
          new     — exists on disk but was never baselined
          missing — in baseline but no longer on disk
        """
        data = self._load()
        results: list[dict[str, Any]] = []
        seen: set[str] = set()

        for f in model_files(Path(target)):
            key = str(f.resolve())
            seen.add(key)
            base = data.get(key)
            if base is None:
                results.append({"path": key, "status": "new"})
                continue
            actual = sha256_file(f)
            verified = _verification_record(base)
            status = "ok" if actual == verified["digest"] else "changed"
            results.append({
                "path": key, "status": status,
                "expected": verified["digest"], "actual": actual,
                # Baselines recorded before this field existed have no "source"
                # key; treat them as plain (unattributed) trust-on-first-use.
                "source": verified["source"],
                **({"baseline_error": verified["baseline_error"]}
                   if "baseline_error" in verified else {}),
            })

        # A baselined file that lives under `target` but is gone from disk.
        target_prefix = str(Path(target).resolve())
        for key, base in data.items():
            if key in seen:
                continue
            if key == target_prefix or key.startswith(target_prefix.rstrip("/") + "/"):
                verified = _verification_record(base)
                results.append({"path": key, "status": "missing",
                                "expected": verified["digest"],
                                "source": verified["source"],
                                **({"baseline_error": verified["baseline_error"]}
                                   if "baseline_error" in verified else {})})

        return sorted(results, key=lambda r: r["path"])

    def list_all(self) -> dict[str, dict[str, Any]]:
        """Every recorded baseline entry, with malformed records made safe."""
        data = self._load()
        safe: dict[str, dict[str, Any]] = {}
        for key, base in data.items():
            verified = _verification_record(base)
            if isinstance(base, dict) and "baseline_error" not in verified:
                safe[key] = base
            else:
                safe[key] = verified
        return safe

    def check_all(self) -> list[dict[str, Any]]:
        """Re-check EVERY baselined file system-wide, no target path needed.

        `check(target)` requires the caller to already know which model
        directory to look at. Routine operational surfaces (`aictl doctor
        --deep`) don't have a specific path in mind — they just want to know
        "has anything I've ever promised to watch drifted?". This iterates the
        whole baseline store directly; only "ok" / "changed" / "missing" are
        possible (there is no "new" here — nothing to discover outside of what
        was already recorded).
        """
        data = self._load()
        results: list[dict[str, Any]] = []
        for key, base in data.items():
            path = Path(key)
            verified = _verification_record(base)
            error = ({"baseline_error": verified["baseline_error"]}
                     if "baseline_error" in verified else {})
            if not path.exists():
                results.append({"path": key, "status": "missing",
                                "expected": verified["digest"],
                                "source": verified["source"], **error})
                continue
            actual = sha256_file(path)
            status = "ok" if actual == verified["digest"] else "changed"
            results.append({"path": key, "status": status,
                            "expected": verified["digest"], "actual": actual,
                            "source": verified["source"], **error})
        return sorted(results, key=lambda r: r["path"])


def worst_status(results: list[dict[str, Any]]) -> str:
    """The most severe status across results (drives the exit code)."""
    order = ["changed", "missing", "new", "ok"]
    present = {r["status"] for r in results}
    for s in order:
        if s in present:
            return s
    return "ok"
