"""
Motet - Memory evaluation: calling an extraction model directly, and recorded answers

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    The memory evaluation calls the extraction model two ways:

    - **Live** (``DirectModel``): the provider's adapter with the platform's
      key from the environment (``MOTET_<PROVIDER>_API_KEY``), the same
      settings ``core.memory_extract`` sends through
      ``core.model_inference`` (no thinking, low effort, temperature 0,
      the JSON schema as the output contract). Each call records its
      latency, tokens and priced cost.
    - **Replayed** (``Cassette``): answers recorded by a live run, keyed by
      the scenario and step, with the SHA-256 of the prompt they answered.
      Layer 1 replays them, so its extraction scenarios need no key and
      spend nothing; a prompt that changed since recording is reported
      ``stale`` (re-record with ``--record-extraction``).

Dependencies:
    - motet.core.models.adapters: adapter_registry (the provider adapters)
    - motet.core.models.registry: model specs (wire name, default adapter)
    - motet.core.cost.cost_calculator: the price of a call
    - tests.fixtures.live_adapter_matrix: provider credentials from the environment

Usage:
    from tests.evaluation.memory.models import Cassette, DirectModel

    model = DirectModel("anthropic", "claude-haiku-5-5")
    content, finish, cost = model(messages, contract)
    model.calls[-1]   # {"latency_ms": ..., "prompt_tokens": ..., "cost_usd": ...}

    cassette = Cassette.load()
    call = cassette.replay("extract_preference_in_passing:1")

Notes:
    - Live calls spend money: the runners make them only when asked
      (``MOTET_MEMORY_EVAL_LIVE=1`` or ``--record-extraction``).
    - ``provider="local"`` goes through the local inference manager over
      Valkey streams, so it runs inside a stack container.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
CASSETTE_PATH = HERE / "extraction_cassette.json"


def prompt_sha(messages: List[Any]) -> str:
    """SHA-256 of the messages' roles and text: what a recorded answer answered."""
    flat = [[getattr(m, "role", ""), getattr(m, "content", "")] for m in messages]
    return hashlib.sha256(json.dumps(flat, ensure_ascii=False).encode("utf-8")).hexdigest()


class DirectModel:
    """A ``call_model`` for extraction that calls the provider's adapter directly."""

    def __init__(self, provider: str, model: str, *, effort: Optional[str] = "low", max_tokens: int = 1500) -> None:
        from motet.core.models.registry import get_model_spec

        self.provider = provider
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self.spec = get_model_spec(provider, model)
        if self.spec is None:
            raise ValueError(f"unknown model {provider}:{model}")
        self.calls: List[Dict[str, Any]] = []
        self._adapter: Any = None

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"

    def _build(self) -> Any:
        from motet.core.models.adapters import adapter_registry
        from tests.fixtures.live_adapter_matrix import resolve_credentials

        if self._adapter is None:
            creds = {} if self.provider == "local" else resolve_credentials(self.provider)
            if creds is None:
                raise RuntimeError(f"no API key for {self.provider} (MOTET_{self.provider.upper()}_API_KEY)")
            self._adapter = adapter_registry.build(self.provider, self.spec.default_adapter, credentials=creds)
        return self._adapter

    def __call__(self, messages: List[Any], contract: Any) -> Tuple[str, Optional[str], Optional[float]]:
        from motet.core.cost.cost_calculator import get_cost_calculator
        from motet.core.types import LLMRequest

        settings: Dict[str, Any] = {"provider": self.provider, "model_name": self.spec.name or self.model,
                                    "max_tokens": self.max_tokens, "enable_thinking": False, "temperature": 0.0}
        if self.effort:
            settings["reasoning_effort"] = self.effort
        started = time.perf_counter()
        try:
            resp = self._build().complete(LLMRequest(messages=messages, output_contract=contract,
                                                      model_settings=settings))
        except Exception as exc:  # noqa: BLE001 - a failed call is a result, counted
            self.calls.append({"latency_ms": (time.perf_counter() - started) * 1000.0, "error": str(exc)[:300],
                               "prompt_sha": prompt_sha(messages)})
            return "", "error", None
        latency_ms = (time.perf_counter() - started) * 1000.0
        cost = None
        if resp.usage is not None:
            try:
                cost = float(get_cost_calculator().calculate_cost_canonical(
                    self.provider, self.model, resp.usage, log_event=False))
            except Exception:  # noqa: BLE001 - unpriced
                cost = None
        stop = getattr(resp.stop_reason, "value", resp.stop_reason)
        self.calls.append({
            "latency_ms": latency_ms, "prompt_tokens": getattr(resp.usage, "prompt_tokens", None),
            "completion_tokens": getattr(resp.usage, "output_tokens", None), "cost_usd": cost,
            "finish_reason": stop, "prompt_sha": prompt_sha(messages), "content": resp.output_text or "",
        })
        return resp.output_text or "", str(stop) if stop else None, cost


@dataclass
class Cassette:
    """Recorded extraction answers, keyed ``scenario:step``."""

    path: Path = CASSETTE_PATH
    entries: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    stale: List[str] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path = CASSETTE_PATH) -> "Cassette":
        entries = json.loads(path.read_text(encoding="utf-8")).get("answers", {}) if path.exists() else {}
        return cls(path=path, entries=entries)

    def save(self, model: str) -> None:
        body = {"model": model, "note": "Recorded extraction answers for layer 1; re-record with "
                                        "python -m tests.evaluation.memory.layer1 --record-extraction",
                "answers": dict(sorted(self.entries.items()))}
        self.path.write_text(json.dumps(body, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")

    def replay(self, key: str):
        """A ``call_model`` that answers with the recorded answer for ``key`` (no answer: an empty one)."""

        def call(messages: List[Any], contract: Any) -> Tuple[str, Optional[str], Optional[float]]:
            entry = self.entries.get(key)
            if entry is None:
                self.missing.append(key)
                return "", "missing", None
            if entry.get("prompt_sha") != prompt_sha(messages):
                self.stale.append(key)
            return str(entry.get("content") or ""), entry.get("finish_reason"), entry.get("cost_usd")

        return call

    def recorder(self, key: str, model: DirectModel):
        """A ``call_model`` that calls ``model`` live and records its answer under ``key``."""

        def call(messages: List[Any], contract: Any) -> Tuple[str, Optional[str], Optional[float]]:
            content, finish, cost = model(messages, contract)
            last = model.calls[-1]
            if last.get("error"):
                # A failed call (no key, a refused key, an outage) is not an answer: never record it.
                raise RuntimeError(f"recording {key} failed: {last['error']}")
            self.entries[key] = {"prompt_sha": prompt_sha(messages), "content": content, "finish_reason": finish,
                                 "cost_usd": cost, "prompt_tokens": last.get("prompt_tokens"),
                                 "completion_tokens": last.get("completion_tokens"),
                                 "latency_ms": round(float(last.get("latency_ms") or 0.0), 1)}
            return content, finish, cost

        return call


__all__ = ["CASSETTE_PATH", "Cassette", "DirectModel", "prompt_sha"]
