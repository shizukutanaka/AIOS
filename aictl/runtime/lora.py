"""LoRA adapter manager: hot-swap adapters on shared base models.

LLM OS key insight: Multiple LoRA adapters can share a single base model,
saving massive VRAM. Instead of loading 3 separate 8B models (48GB),
load 1 base + 3 LoRA adapters (~16.5GB total).

Features:
  - Register base models and LoRA adapters
  - Track which adapters are loaded on which engines
  - Hot-swap adapters without reloading the base model
  - VRAM budget management (ensure adapters fit)
  - vLLM: uses --enable-lora --lora-modules flag
  - SGLang: uses --lora-paths flag
  - Ollama: uses FROM + ADAPTER in Modelfile

Based on:
  - Gateway API InferenceModel: targetModels with weight routing
  - vLLM LoRA serving: up to 100+ adapters per base model
  - SGLang RadixAttention: cache-aware LoRA routing
"""

from __future__ import annotations

from typing import Any

import json
from dataclasses import dataclass, field, asdict
from pathlib import Path

from aictl.core.constants import MAX_LORA_ADAPTERS


@dataclass
class BaseModel:
    name: str                    # e.g. "meta-llama/Llama-3.2-8B-Instruct"
    vram_mb: int = 0             # VRAM consumed by base weights
    max_loras: int = 64          # Max concurrent LoRA adapters
    loaded_on: list[str] = field(default_factory=list)  # Engine endpoints


@dataclass
class LoRAAdapter:
    name: str                    # e.g. "my-finance-lora"
    base_model: str              # Base model name
    path: str = ""               # Path to adapter weights (HF or local)
    vram_overhead_mb: int = 100  # Additional VRAM per adapter (~50-200MB typical)
    rank: int = 16               # LoRA rank (8, 16, 32, 64 common)
    active: bool = True
    traffic_weight: int = 100    # For weighted routing (0-100)


class LoRAManager:
    """Manage LoRA adapters across inference engines."""

    def __init__(self, state_dir: Path | None = None):
        """Initialize LoRA adapter manager."""
        if state_dir is None:
            from aictl.core.state import resolve_state_dir
            state_dir = resolve_state_dir()
        self.dir = state_dir
        self._path = self.dir / "lora_registry.json"

    def register_base(self, model: BaseModel) -> None:
        """Register base."""
        data = self._load()
        data["bases"][model.name] = asdict(model)
        self._save(data)

    def register_adapter(self, adapter: LoRAAdapter) -> None:
        """Register adapter."""
        if adapter.rank <= 0:
            raise ValueError(f"LoRA rank must be > 0, got {adapter.rank}")
        data = self._load()
        data["adapters"][adapter.name] = asdict(adapter)
        self._save(data)

    def list_bases(self) -> list[BaseModel]:
        """List bases."""
        data = self._load()
        bases: list[BaseModel] = []
        for value in data.get("bases", {}).values():
            try:
                bases.append(BaseModel(**{
                    k: v for k, v in value.items()
                    if k in BaseModel.__dataclass_fields__
                }))
            except (TypeError, ValueError):
                continue
        return bases

    def list_adapters(self, base_model: str = "") -> list[LoRAAdapter]:
        """List adapters."""
        data = self._load()
        adapters: list[LoRAAdapter] = []
        for value in data.get("adapters", {}).values():
            try:
                adapters.append(LoRAAdapter(**{
                    k: v for k, v in value.items()
                    if k in LoRAAdapter.__dataclass_fields__
                }))
            except (TypeError, ValueError):
                continue
        if base_model:
            adapters = [a for a in adapters if a.base_model == base_model]
        return adapters

    def vram_budget(self, base_model: str) -> dict[str, int]:
        """Calculate VRAM budget for a base model + its adapters."""
        data = self._load()
        base = data.get("bases", {}).get(base_model, {})
        base_vram = base.get("vram_mb", 0)

        adapters = self.list_adapters(base_model)
        adapter_vram = sum(a.vram_overhead_mb for a in adapters if a.active)

        return {
            "base_vram_mb": base_vram,
            "adapter_vram_mb": adapter_vram,
            "total_vram_mb": base_vram + adapter_vram,
            "active_adapters": len([a for a in adapters if a.active]),
            "max_adapters": base.get("max_loras", 64),
        }

    def generate_vllm_args(self, base_model: str) -> list[str]:
        """Generate vLLM command-line arguments for LoRA serving."""
        adapters = self.list_adapters(base_model)
        if not adapters:
            return []

        active = [a for a in adapters if a.active]
        if not active:
            return []

        n_active = min(len(active), MAX_LORA_ADAPTERS)
        args = ["--enable-lora", f"--max-loras={n_active}"]
        lora_modules = []
        for a in active:
            if a.path:
                lora_modules.append(f"{a.name}={a.path}")
        if lora_modules:
            args.append(f"--lora-modules={','.join(lora_modules)}")
        return args

    def generate_sglang_args(self, base_model: str) -> list[str]:
        """Generate SGLang command-line arguments for LoRA serving."""
        adapters = self.list_adapters(base_model)
        active = [a for a in adapters if a.active and a.path]
        if not active:
            return []
        paths = [a.path for a in active]
        return [f"--lora-paths={','.join(paths)}"]

    def _load(self) -> dict[str, Any]:
        """Load and return data from storage."""
        if not self._path.exists():
            return {"bases": {}, "adapters": {}}
        try:
            data = json.loads(self._path.read_text())
        except (json.JSONDecodeError, OSError):
            return {"bases": {}, "adapters": {}}
        if not isinstance(data, dict):
            return {"bases": {}, "adapters": {}}

        cleaned: dict[str, dict[str, Any]] = {"bases": {}, "adapters": {}}
        for section in ("bases", "adapters"):
            entries = data.get(section)
            if not isinstance(entries, dict):
                continue
            for name, value in entries.items():
                if not isinstance(value, dict) or not isinstance(value.get("name"), str):
                    continue
                if section == "bases":
                    numeric_fields = ("vram_mb", "max_loras")
                    loaded_on = value.get("loaded_on", [])
                    if not isinstance(loaded_on, list) or any(not isinstance(v, str) for v in loaded_on):
                        continue
                else:
                    numeric_fields = ("vram_overhead_mb", "rank", "traffic_weight")
                    if not isinstance(value.get("base_model"), str):
                        continue
                    if "path" in value and not isinstance(value["path"], str):
                        continue
                    if "active" in value and not isinstance(value["active"], bool):
                        continue
                if any(field in value and
                       (isinstance(value[field], bool) or not isinstance(value[field], (int, float)))
                       for field in numeric_fields):
                    continue
                cleaned[section][name] = value
        return cleaned

    def _save(self, data: dict[str, Any]) -> None:
        """Persist data to storage."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(json.dumps(data, indent=2))
