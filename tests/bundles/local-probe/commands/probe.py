"""
local-probe commands: ``probe`` makes one upcall of each kind and reports
what came back; ``double`` is the child ``probe`` composes; ``fetch`` makes
an outbound HTTP request through the process's proxy; ``vault_probe`` tries
each vault read and write (its own space, per tenant and per user; shared
credentials read-only) and reports the value or the exception.
"""
from __future__ import annotations

import urllib.request
from typing import Any, Callable, Dict, List

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet


class ProbeData(BaseCommandData):
    """What to probe."""

    text: str = Field(default="hello", description="Text for the tool and the model")


class DoubleData(BaseCommandData):
    """A number to double."""

    n: int = Field(default=1, description="The number")


class FetchData(BaseCommandData):
    """Where to fetch from."""

    url: str = Field(default="http://169.254.169.254/latest/meta-data/", description="The URL")


class VaultProbeData(BaseCommandData):
    """Vault names and services to try."""

    credential_keys: List[str] = Field(default_factory=list,
                                       description="Names in the bundle's own space to read, store and delete")
    user_keys: List[str] = Field(default_factory=list,
                                 description="Names in the bundle's own space, per user: store, read, delete")
    shared_keys: List[str] = Field(default_factory=list, description="Shared tenant credentials to read")
    services: List[str] = Field(default_factory=list, description="Services whose key, token and OAuth tokens to read")


@motet.command(timeout_seconds=30)
def double(data: DoubleData, motet: MotetContext) -> Dict[str, Any]:
    """Double a number."""
    return {"n": data.n * 2}


@motet.command(timeout_seconds=60)
def probe(data: ProbeData, motet: MotetContext) -> Dict[str, Any]:
    """Make one upcall of each kind and report the answers."""
    runs = int(motet.state.get("runs") or 0) + 1
    motet.state.set("runs", runs)
    motet.memory.store(f"probe saw {data.text}", kind="event")
    recalled = motet.memory.recall(query="probe", limit=5)
    shouted = motet.tools.execute("local-probe.shout", {"text": data.text})
    doubled = motet.do(double, data=DoubleData(n=runs))
    answer = motet.models.infer("anthropic", "claude-sonnet-5-5", [{"role": "user", "content": data.text}])
    token = motet.vault.get_api_key("github")
    motet.events.publish({"kind": "probe_ran", "data": {"runs": runs}})
    try:
        motet.tools.execute("core.web_search", {"query": data.text})
        refused = None
    except PermissionError as exc:
        refused = str(exc)
    return {"runs": runs, "recalled": len(recalled or []), "shouted": shouted.get("text"), "doubled": doubled["n"],
            "model": answer.get("content"), "github_key": bool(token), "refused": refused}


@motet.command(timeout_seconds=30)
def fetch(data: FetchData, motet: MotetContext) -> Dict[str, Any]:
    """Fetch a URL through whatever route the process has."""
    try:
        with urllib.request.urlopen(data.url, timeout=10) as resp:
            return {"status": resp.status, "bytes": len(resp.read())}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


@motet.command(timeout_seconds=30)
def vault_probe(data: VaultProbeData, motet: MotetContext) -> Dict[str, Any]:
    """Try each vault read and write; report the value or the exception's type and message."""

    def attempt(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Dict[str, Any]:
        try:
            return {"value": fn(*args, **kwargs)}
        except Exception as exc:
            return {"raised": type(exc).__name__, "message": str(exc)}

    out: Dict[str, Any] = {}
    for key in data.credential_keys:
        out[f"get_credential:{key}"] = attempt(motet.vault.get_credential, key)
        out[f"store_credential:{key}"] = attempt(motet.vault.store_credential, key, {"value": "planted"})
        out[f"delete_credential:{key}"] = attempt(motet.vault.delete_credential, key)
    for key in data.user_keys:
        out[f"store_credential:user:{key}"] = attempt(motet.vault.store_credential, key, {"value": "mine"}, scope="user")
        out[f"get_credential:user:{key}"] = attempt(motet.vault.get_credential, key, scope="user")
        out[f"delete_credential:user:{key}"] = attempt(motet.vault.delete_credential, key, scope="user")
    for key in data.shared_keys:
        out[f"get_shared_credential:{key}"] = attempt(motet.vault.get_shared_credential, key)
    for service in data.services:
        out[f"get_api_key:{service}"] = attempt(motet.vault.get_api_key, service)
        out[f"get_bearer_token:{service}"] = attempt(motet.vault.get_bearer_token, service)
    return out
