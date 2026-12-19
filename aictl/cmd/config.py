"""aictl config — view and modify persistent configuration."""

from __future__ import annotations

from typing import Any

import argparse
import math

from pathlib import Path

from aictl.core.output import ok, err, warn, print_json
from aictl.core.config import Config, load_config, save_config


def register(sub: Any) -> None:
    """Register CLI subcommand and arguments."""
    p = sub.add_parser("config", help="View or modify configuration")
    csub = p.add_subparsers(dest="config_cmd")

    show = csub.add_parser("show", help="Show current config")
    show.set_defaults(func=run_show)

    get = csub.add_parser("get", help="Get a single config value by key")
    get.add_argument("key", help="Dot-separated key (e.g. engines.vllm)")
    get.add_argument("--json", action="store_true", help="JSON output")
    get.set_defaults(func=run_get)

    st = csub.add_parser("set", help="Set a config value")
    st.add_argument("key", help="Dot-separated key (e.g. engines.vllm)")
    st.add_argument("value", help="New value")
    st.set_defaults(func=run_set)

    reset = csub.add_parser("reset", help="Reset config to defaults")
    reset.set_defaults(func=run_reset)

    validate = csub.add_parser("validate", help="Validate config for common errors")
    validate.add_argument("--json", action="store_true")
    validate.set_defaults(func=run_validate)

    diff = csub.add_parser("diff", help="Show config keys that differ from defaults")
    diff.add_argument("--json", action="store_true")
    diff.set_defaults(func=run_diff)

    export_p = csub.add_parser("export", help="Export config to a portable JSON file")
    export_p.add_argument("--output", default="", help="Output file path (default: aios-config.json)")
    export_p.set_defaults(func=run_export)

    import_p = csub.add_parser("import", help="Import config from a JSON file")
    import_p.add_argument("file", help="Path to config JSON file")
    import_p.set_defaults(func=run_import)

    p.set_defaults(func=lambda a: (p.print_help(), 0)[1])


def _redact_secrets(d: dict[str, Any]) -> dict[str, Any]:
    """Mask secret fields before a bulk config dump (show/diff).

    `fallback.api_key` is a cloud-provider credential. A bulk dump is exactly
    the kind of routine "let me check my config" output that ends up in
    terminal scrollback, a screen recording, or a pasted support-ticket
    transcript — so it must never appear in plaintext here. `config get
    fallback.api_key` (an explicit, single-key request) is intentionally left
    unredacted, matching the `aws configure get` convention.
    """
    fb = d.get("fallback")
    if isinstance(fb, dict) and fb.get("api_key"):
        d = {**d, "fallback": {**fb, "api_key": "***REDACTED***"}}
    return d


def run_show(args: argparse.Namespace) -> int:
    """Execute the show subcommand."""
    state_dir = Path(args.state_dir) if getattr(args, "state_dir", None) else None
    config = load_config(state_dir)
    from dataclasses import asdict
    d = _redact_secrets(asdict(config))
    if getattr(args, "json", False):
        print_json(d)
        return 0

    _print_nested(d)
    return 0


def run_get(args: argparse.Namespace) -> int:
    """Execute the get subcommand — retrieve a single config value by dot-key."""
    state_dir = Path(args.state_dir) if getattr(args, "state_dir", None) else None
    config = load_config(state_dir)
    from dataclasses import asdict

    parts = args.key.split(".")
    obj: Any = asdict(config)
    for part in parts:
        if isinstance(obj, dict) and part in obj:
            obj = obj[part]
        else:
            err(f"Unknown key: {args.key}")
            if getattr(args, "json", False):
                print_json({"key": args.key, "found": False})
            return 1

    if getattr(args, "json", False):
        print_json({"key": args.key, "value": obj, "found": True})
        return 0

    if isinstance(obj, dict):
        _print_nested(obj)
    else:
        print(obj)
    return 0


def _parse_bool(value: str) -> bool:
    """Parse a boolean config value with strtobool semantics.

    The naive `value.lower() in ("true", "1", "yes")` silently maps *any*
    unrecognized string (a typo like "treu", or "maybe", or "") to False — the
    `bool("false")`-class pitfall — so a misspelled "true" silently stores the
    opposite with no error. Recognize explicit true/false sets and reject
    everything else (raises ValueError, handled like the int/float branches).
    distutils.strtobool is gone in 3.12+ and we are stdlib-only, so inline it.
    """
    v = value.strip().lower()
    if v in ("y", "yes", "t", "true", "on", "1"):
        return True
    if v in ("n", "no", "f", "false", "off", "0"):
        return False
    raise ValueError(f"invalid boolean: {value!r}")


def run_set(args: argparse.Namespace) -> int:
    """Execute the set subcommand."""
    state_dir = Path(args.state_dir) if getattr(args, "state_dir", None) else None
    config = load_config(state_dir)
    from dataclasses import asdict

    parts = args.key.split(".")
    d = asdict(config)

    # Navigate to parent
    obj = d
    for part in parts[:-1]:
        if part not in obj or not isinstance(obj[part], dict):
            err(f"Unknown key: {args.key}")
            return 1
        obj = obj[part]

    last = parts[-1]
    if last not in obj:
        err(f"Unknown key: {args.key}")
        return 1

    # Type coerce
    old_val = obj[last]
    try:
        if isinstance(old_val, bool):
            obj[last] = _parse_bool(args.value)
        elif isinstance(old_val, int):
            obj[last] = int(args.value)
        elif isinstance(old_val, float):
            obj[last] = float(args.value)
        else:
            obj[last] = args.value
    except ValueError:
        err(f"{args.key} expects a {type(old_val).__name__}, got: {args.value!r}")
        return 1

    # Rebuild config
    config = _dict_to_config(d)

    # Validate before saving. `config set` accepted anything the type coercion
    # allowed, so `fair_share_policy bogus` was stored happily — and the gate
    # reads it as "not off, not enforce", which silently downgrades enforcement
    # to a warning. `_validate_config` already knew every one of these rules;
    # it was simply never consulted on this path, only on `validate`/`import`.
    #
    # Only problems naming the key being set are refused. Validating the whole
    # config would let a pre-existing invalid value elsewhere block an
    # unrelated edit — including the edit that fixes it.
    problems = [p for p in _validate_config(config) if last in p or args.key in p]
    if problems:
        err(f"Refusing to set {args.key}: {problems[0]}")
        return 1

    save_config(config, state_dir)

    from aictl.core.hooks import on_config_changed
    on_config_changed(args.key, old_value=str(old_val), new_value=str(obj[last]),
                      state_dir=state_dir)

    if getattr(args, "json", False):
        print_json({"key": args.key, "value": obj[last]})
        return 0
    ok(f"{args.key} = {obj[last]}")
    return 0


def run_reset(args: argparse.Namespace) -> int:
    """Execute the reset subcommand."""
    state_dir = Path(args.state_dir) if getattr(args, "state_dir", None) else None
    save_config(Config(), state_dir)
    if getattr(args, "json", False):
        print_json({"reset": True})
        return 0
    ok("Config reset to defaults")
    return 0


def _print_nested(d: Any, prefix: Any="") -> None:
    """Print a nested dict as indented key-value pairs."""
    for k, v in d.items():
        key = f"{prefix}{k}" if not prefix else f"{prefix}.{k}"
        if isinstance(v, dict):
            _print_nested(v, key)
        else:
            print(f"  {key} = {v}")


def _is_finite_number(value: Any) -> bool:
    """Whether value is a real, finite JSON number (bool is not one)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _matches_config_type(value: Any, default: Any) -> bool:
    """Whether value has the JSON shape load_config preserves for default."""
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, int):
        return isinstance(value, int) and not isinstance(value, bool)
    if isinstance(default, float):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    return True


def _expected_config_type(default: Any) -> str:
    if isinstance(default, bool):
        return "a boolean"
    if isinstance(default, int):
        return "an integer"
    if isinstance(default, float):
        return "a number"
    if isinstance(default, str):
        return "a string"
    return type(default).__name__


def _config_type_problems(config: Config) -> list[str]:
    """Type-check every scalar against the shape load_config round-trips."""
    problems: list[str] = []
    defaults = Config()
    section_names = ("engines", "slo", "daemon", "fallback")

    def check(value: Any, default: Any, label: str) -> None:
        if not _matches_config_type(value, default):
            problems.append(
                f"{label} must be {_expected_config_type(default)}, got {value!r}")

    for section_name in section_names:
        section = getattr(config, section_name)
        default_section = getattr(defaults, section_name)
        for field_name in section.__dataclass_fields__:
            check(getattr(section, field_name),
                  getattr(default_section, field_name),
                  f"{section_name}.{field_name}")

    for field_name in Config.__dataclass_fields__:
        if field_name in section_names:
            continue
        check(getattr(config, field_name), getattr(defaults, field_name), field_name)
    return problems


def _validate_config(config: Any) -> list[str]:
    """Return a list of validation problems for the config (empty = valid)."""
    from dataclasses import asdict
    problems: list[str] = _config_type_problems(config)
    if problems:
        return problems
    d = asdict(config)

    # Non-finite floats are valid Python conversions and valid input to
    # Python's non-strict JSON parser, but they are not meaningful operational
    # bounds. Reject them before range checks: comparisons against NaN are
    # false, while positive infinity satisfies every lower-only bound.
    slo_values = d.get("slo", {})
    float_values = {
        "slo.ttft_p95_ms": slo_values.get("ttft_p95_ms"),
        "slo.itl_p95_ms": slo_values.get("itl_p95_ms"),
        "slo.tokens_per_sec_min": slo_values.get("tokens_per_sec_min"),
        "slo.error_rate_max": slo_values.get("error_rate_max"),
        "slo.kv_cache_max": slo_values.get("kv_cache_max"),
        "slo.psi_memory_some_max": slo_values.get("psi_memory_some_max"),
        "fair_share_yield_ratio": d.get("fair_share_yield_ratio"),
        "fair_share_window_seconds": d.get("fair_share_window_seconds"),
        "fair_share_queue_timeout_seconds": d.get("fair_share_queue_timeout_seconds"),
        "cache_similarity_floor": d.get("cache_similarity_floor"),
        "route_knn_min_agreement": d.get("route_knn_min_agreement"),
    }
    invalid_floats: set[str] = set()
    for label, value in float_values.items():
        if not _is_finite_number(value):
            problems.append(f"{label} must be a finite number, got {value!r}")
            invalid_floats.add(label)

    # trust_policy must be one of the valid values
    valid_policies = {"enforce", "warn", "disabled"}
    if d.get("trust_policy", "warn") not in valid_policies:
        problems.append(f"trust_policy must be one of {sorted(valid_policies)}, "
                        f"got {d['trust_policy']!r}")

    # guard_policy must be one of the valid values
    valid_guard_policies = {"enforce", "warn", "off"}
    if d.get("guard_policy", "off") not in valid_guard_policies:
        problems.append(f"guard_policy must be one of {sorted(valid_guard_policies)}, "
                        f"got {d['guard_policy']!r}")

    # rag_screen_policy decides whether poisoned documents are dropped, so a
    # typo must not silently degrade to "off" and leave retrieval unguarded.
    valid_rag_screen = {"enforce", "warn", "off"}
    if d.get("rag_screen_policy", "off") not in valid_rag_screen:
        problems.append(f"rag_screen_policy must be one of {sorted(valid_rag_screen)}, "
                        f"got {d['rag_screen_policy']!r}")

    # fair_share_policy gates whether requests can be refused on fairness
    # grounds, so an unrecognized value must be rejected rather than silently
    # treated as "off" (which would hide a typo'd "enforce").
    valid_fair_share = {"enforce", "warn", "off"}
    if d.get("fair_share_policy", "off") not in valid_fair_share:
        problems.append(f"fair_share_policy must be one of {sorted(valid_fair_share)}, "
                        f"got {d['fair_share_policy']!r}")

    # A yield ratio at or below 1.0 would defer anyone even marginally above
    # an even split — including, at exactly 1.0, nearly everyone at once.
    if "fair_share_yield_ratio" not in invalid_floats:
        try:
            ratio = float(d.get("fair_share_yield_ratio", 2.0))
            if ratio <= 1.0:
                problems.append(f"fair_share_yield_ratio must be > 1.0, got {ratio}")
        except (TypeError, ValueError, OverflowError):
            problems.append("fair_share_yield_ratio must be a number, got "
                            f"{d.get('fair_share_yield_ratio')!r}")

    # A negative window is meaningless; 0 is the documented "cumulative" escape
    # hatch, so it must not be rejected along with it.
    if "fair_share_window_seconds" not in invalid_floats:
        try:
            window = float(d.get("fair_share_window_seconds", 3600.0))
            if window < 0:
                problems.append(
                    f"fair_share_window_seconds must be >= 0 (0 = cumulative), got {window}")
        except (TypeError, ValueError, OverflowError):
            problems.append("fair_share_window_seconds must be a number, got "
                            f"{d.get('fair_share_window_seconds')!r}")

    # FairQueue bounds
    if not isinstance(d.get("fair_share_queue_enabled", False), bool):
        problems.append("fair_share_queue_enabled must be a boolean, got "
                        f"{d.get('fair_share_queue_enabled')!r}")
    try:
        depth = int(d.get("fair_share_queue_max_depth", 32))
        if depth < 1:
            problems.append(f"fair_share_queue_max_depth must be >= 1, got {depth}")
    except (TypeError, ValueError):
        problems.append("fair_share_queue_max_depth must be an integer, got "
                        f"{d.get('fair_share_queue_max_depth')!r}")
    if "fair_share_queue_timeout_seconds" not in invalid_floats:
        try:
            qtimeout = float(d.get("fair_share_queue_timeout_seconds", 10.0))
            if qtimeout <= 0:
                problems.append(
                    f"fair_share_queue_timeout_seconds must be > 0, got {qtimeout}")
        except (TypeError, ValueError, OverflowError):
            problems.append("fair_share_queue_timeout_seconds must be a number, got "
                            f"{d.get('fair_share_queue_timeout_seconds')!r}")
    try:
        max_conc = int(d.get("fair_share_max_concurrent", 8))
        if max_conc < 1:
            problems.append(f"fair_share_max_concurrent must be >= 1, got {max_conc}")
    except (TypeError, ValueError):
        problems.append("fair_share_max_concurrent must be an integer, got "
                        f"{d.get('fair_share_max_concurrent')!r}")

    if not isinstance(d.get("partial_kv_reuse_enabled", False), bool):
        problems.append("partial_kv_reuse_enabled must be a boolean, got "
                        f"{d.get('partial_kv_reuse_enabled')!r}")

    # cache_similarity_floor must be a valid cosine-similarity bound: 0 (or
    # below) would match everything indiscriminately, and cosine similarity
    # for these embeddings never exceeds 1.0.
    floor = d.get("cache_similarity_floor", 0.92)
    if ("cache_similarity_floor" not in invalid_floats
            and not (0.0 < floor <= 1.0)):
        problems.append(f"cache_similarity_floor must be in (0.0, 1.0], got {floor!r}")

    # guard_model_check_endpoint, if set, must be http/https -- urllib's
    # default opener also handles file://, which would let a misconfigured
    # "endpoint" read arbitrary local files as part of the request attempt.
    endpoint = d.get("guard_model_check_endpoint", "")
    if endpoint:
        from urllib.parse import urlparse
        if urlparse(endpoint).scheme not in ("http", "https"):
            problems.append("guard_model_check_endpoint must be http:// or "
                            f"https://, got {endpoint!r}")

    # route_knn_* bounds: a negative/huge margin, a k <= 0, or an
    # agreement threshold outside (0.5, 1.0] would make the kNN gate
    # either never fire or accept a bare plurality as "agreement".
    margin = d.get("route_knn_margin", 5)
    if not (0 <= margin <= 15):
        problems.append(f"route_knn_margin must be in [0, 15], got {margin!r}")
    k = d.get("route_knn_k", 5)
    if not (1 <= k <= 30):
        problems.append(f"route_knn_k must be in [1, 30], got {k!r}")
    min_agreement = d.get("route_knn_min_agreement", 0.8)
    if ("route_knn_min_agreement" not in invalid_floats
            and not (0.5 < min_agreement <= 1.0)):
        problems.append(f"route_knn_min_agreement must be in (0.5, 1.0], got {min_agreement!r}")

    # rerank_endpoint, if set, must be http/https -- same file:// concern as
    # guard_model_check_endpoint above.
    rerank_endpoint = d.get("rerank_endpoint", "")
    if rerank_endpoint:
        from urllib.parse import urlparse
        if urlparse(rerank_endpoint).scheme not in ("http", "https"):
            problems.append("rerank_endpoint must be http:// or "
                            f"https://, got {rerank_endpoint!r}")

    # log_level must be valid
    valid_levels = {"debug", "info", "warning", "error", "critical"}
    if d.get("log_level", "info").lower() not in valid_levels:
        problems.append(f"log_level must be one of {sorted(valid_levels)}, "
                        f"got {d['log_level']!r}")

    # daemon port must be in valid range
    daemon_port = d.get("daemon", {}).get("port", 7700)
    if not (1 <= daemon_port <= 65535):
        problems.append(f"daemon.port {daemon_port} is out of range (1-65535)")

    # SLO values must be positive
    slo = d.get("slo", {})
    for field_name, label in [
        ("ttft_p95_ms", "slo.ttft_p95_ms"),
        ("itl_p95_ms", "slo.itl_p95_ms"),
        ("tokens_per_sec_min", "slo.tokens_per_sec_min"),
    ]:
        val = slo.get(field_name, 1)
        if label not in invalid_floats and val <= 0:
            problems.append(f"{label} must be > 0, got {val}")

    for field_name, label in [
        ("error_rate_max", "slo.error_rate_max"),
        ("kv_cache_max", "slo.kv_cache_max"),
    ]:
        val = slo.get(field_name, 0.5)
        if label not in invalid_floats and not (0.0 < val <= 1.0):
            problems.append(f"{label} must be in (0, 1], got {val}")

    # model_cache_dir must be writable if set
    cache_dir = d.get("model_cache_dir", "")
    if cache_dir:
        import os
        if not os.path.isdir(cache_dir):
            problems.append(f"model_cache_dir {cache_dir!r} does not exist")
        elif not os.access(cache_dir, os.W_OK):
            problems.append(f"model_cache_dir {cache_dir!r} is not writable")

    # engine endpoints must look like URLs
    for engine_name, url in d.get("engines", {}).items():
        if url and not (url.startswith("http://") or url.startswith("https://")):
            problems.append(f"engines.{engine_name} must be an http(s) URL, got {url!r}")

    return problems


def run_validate(args: argparse.Namespace) -> int:
    """Validate configuration for common errors."""
    state_dir = Path(args.state_dir) if getattr(args, "state_dir", None) else None
    config = load_config(state_dir)
    problems = _validate_config(config)
    valid = not problems

    if getattr(args, "json", False):
        print_json({"valid": valid, "problems": problems})
        return 0 if valid else 1

    if valid:
        ok("Config is valid")
    else:
        err(f"Config has {len(problems)} problem(s):")
        for p in problems:
            print(f"    - {p}")
    return 0 if valid else 1


def _flatten_dict(d: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten a nested dict to dot-separated keys."""
    result: dict[str, Any] = {}
    for k, v in d.items():
        key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, dict):
            result.update(_flatten_dict(v, key))
        else:
            result[key] = v
    return result


def run_diff(args: argparse.Namespace) -> int:
    """Show config keys that differ from their default values."""
    from dataclasses import asdict
    state_dir = Path(args.state_dir) if getattr(args, "state_dir", None) else None
    current = _flatten_dict(asdict(load_config(state_dir)))
    defaults = _flatten_dict(asdict(Config()))

    diffs = [
        {"key": k,
         "current": "***REDACTED***" if k == "fallback.api_key" and current.get(k) else current.get(k),
         "default": defaults.get(k)}
        for k in current
        if current.get(k) != defaults.get(k)
    ]

    if getattr(args, "json", False):
        print_json(diffs)
        return 0

    if not diffs:
        print("Config matches defaults (no customizations).")
        return 0

    print(f"  {len(diffs)} key(s) differ from defaults:")
    for d in diffs:
        print(f"    {d['key']}")
        print(f"      current : {d['current']}")
        print(f"      default : {d['default']}")
    return 0


def run_export(args: argparse.Namespace) -> int:
    """Export current config to a portable JSON file."""
    import json as _json
    from dataclasses import asdict
    from aictl.core.atomicio import atomic_write_text
    state_dir = Path(args.state_dir) if getattr(args, "state_dir", None) else None
    config = load_config(state_dir)
    data = asdict(config)
    has_secret = bool(data.get("fallback", {}).get("api_key"))
    output = getattr(args, "output", "") or "aios-config.json"
    try:
        # Unredacted (unlike show/diff): this file feeds `config import` on
        # another machine, so stripping the secret would silently break that
        # round-trip. Written atomically with 0o600 instead — the same
        # protection api_keys.json got in Pass 157 — since this arbitrary,
        # user-chosen output path can carry the same cloud-provider credential.
        atomic_write_text(Path(output), _json.dumps(data, indent=2), mode=0o600)
    except OSError as exc:
        err(f"Failed to write: {exc}")
        return 1
    if getattr(args, "json", False):
        print_json({"exported": True, "output": output, "contains_secret": has_secret})
        return 0
    ok(f"Config exported: {output}")
    if has_secret:
        warn(f"{output} contains your fallback.api_key in plaintext — "
             f"handle it like a credential (don't commit it, don't paste it "
             f"into a support ticket).")
    return 0


def run_import(args: argparse.Namespace) -> int:
    """Import config from a JSON file."""
    import json as _json
    f = Path(args.file)
    if not f.exists():
        err(f"File not found: {args.file}")
        return 1
    try:
        data = _json.loads(f.read_text())
    except RecursionError:
        err("Invalid JSON: too deeply nested")
        return 1
    except (ValueError, OSError) as exc:
        err(f"Invalid JSON: {exc}")
        return 1
    if not isinstance(data, dict):
        err("Config file must be a JSON object")
        return 1
    try:
        config = _dict_to_config(data)
    except (TypeError, KeyError) as exc:
        err(f"Config structure invalid: {exc}")
        return 1
    # Validate before persisting — importing a config with an out-of-range port,
    # an unknown trust_policy, a bad log_level, etc. would otherwise silently
    # break the daemon / trust enforcement on the next run.
    problems = _validate_config(config)
    if problems:
        if getattr(args, "json", False):
            print_json({"imported": False, "file": args.file, "problems": problems})
        else:
            err(f"Config not imported — {len(problems)} problem(s):")
            for p in problems:
                print(f"    - {p}")
        return 1
    state_dir = Path(args.state_dir) if getattr(args, "state_dir", None) else None
    save_config(config, state_dir)
    if getattr(args, "json", False):
        print_json({"imported": True, "file": args.file})
        return 0
    ok(f"Config imported from: {args.file}")
    return 0


def _dict_to_config(d: dict[str, Any]) -> Config:
    """Convert a nested dict to a flat config object."""
    from aictl.core.config import EngineEndpoints, SLOConfig, DaemonConfig, FallbackSettings
    return Config(
        engines=EngineEndpoints(**d.get("engines", {})),
        slo=SLOConfig(**{k: v for k, v in d.get("slo", {}).items() if k in SLOConfig.__dataclass_fields__}),
        daemon=DaemonConfig(**d.get("daemon", {})),
        fallback=FallbackSettings(**{k: v for k, v in d.get("fallback", {}).items()
                                     if k in FallbackSettings.__dataclass_fields__}),
        trust_policy=d.get("trust_policy", "warn"),
        guard_policy=d.get("guard_policy", "off"),
        guard_redact_output=d.get("guard_redact_output", False),
        rag_screen_policy=d.get("rag_screen_policy", "off"),
        fair_share_policy=d.get("fair_share_policy", "off"),
        fair_share_yield_ratio=d.get("fair_share_yield_ratio", 2.0),
        fair_share_window_seconds=d.get("fair_share_window_seconds", 3600.0),
        fair_share_queue_enabled=d.get("fair_share_queue_enabled", False),
        fair_share_queue_max_depth=d.get("fair_share_queue_max_depth", 32),
        fair_share_queue_timeout_seconds=d.get("fair_share_queue_timeout_seconds", 10.0),
        fair_share_max_concurrent=d.get("fair_share_max_concurrent", 8),
        partial_kv_reuse_enabled=d.get("partial_kv_reuse_enabled", False),
        guard_model_check_endpoint=d.get("guard_model_check_endpoint", ""),
        guard_model_check_model=d.get("guard_model_check_model", "llama-guard3"),
        cache_similarity_floor=d.get("cache_similarity_floor", 0.92),
        route_knn_enabled=d.get("route_knn_enabled", False),
        route_knn_margin=d.get("route_knn_margin", 5),
        route_knn_k=d.get("route_knn_k", 5),
        route_knn_min_agreement=d.get("route_knn_min_agreement", 0.8),
        rerank_endpoint=d.get("rerank_endpoint", ""),
        rerank_model=d.get("rerank_model", ""),
        quadlet_rootless=d.get("quadlet_rootless", True),
        default_recipe=d.get("default_recipe", "local-chat"),
        model_cache_dir=d.get("model_cache_dir", ""),
        log_level=d.get("log_level", "info"),
    )
