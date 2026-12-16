"""
Motet - Bundle Process Upcall Options Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Each helper a bundle calls names its options, and three copies of that
    list must agree: the SDK's ``RemoteMotetContext`` signature (what the
    bundle's code can write), the interface description's ``kwargs``
    properties (what the wire admits, ``additionalProperties: false``) and
    the runtime helper's signature (what the servicer forwards to). These
    tests hold the three together and check each boundary:

    - the description's ``kwargs`` names for a method are exactly the
      keyword-only options of its remote helper that travel in ``kwargs``;
      the three service reads carry no ``kwargs`` at all
    - the runtime helper takes every name the description admits
    - an unknown keyword is a ``TypeError`` in the bundle process, before
      the wire; the options a call set travel by name and None ones do not
    - the session's validation refuses an upcall naming an option the
      description does not list, as a protocol error
    - the servicer forwards the admitted options to the helper by name

Dependencies:
    - motet_sdk.process.interface: the description and ``validate_params``
    - motet_sdk.process.remote_context: the bundle-side helpers
    - motet.core.bundles.process.servicer: ``CallServicer._serve``
    - motet.core.commands.context.helpers: the runtime helpers

Usage:
    pytest tests/unit/bundles/process/test_upcall_options.py -q
"""

from __future__ import annotations

import inspect
from typing import Any, Dict, List, Set, Tuple
from unittest.mock import Mock

import pytest

from motet.core.bundles.process.servicer import CallServicer
from motet.core.commands.context import helpers as runtime
from motet_sdk.process import remote_context as remote
from motet_sdk.process.interface import interface, validate_params

#: method -> (remote helper, runtime helper, the keyword-only names sent as top-level params, not in kwargs)
METHODS: Dict[str, Tuple[Any, Any, Set[str]]] = {
    "agents.turn": (remote.RemoteAgentsHelper.turn, runtime.MotetAgentsHelper.turn, set()),
    "models.infer": (remote.RemoteModelsHelper.infer, runtime.MotetModelsHelper.infer, set()),
    "models.stream": (remote.RemoteModelsHelper.stream, runtime.MotetModelsHelper.stream, set()),
    "workflows.run": (remote.RemoteWorkflowsHelper.run, runtime.MotetWorkflowsHelper.run, set()),
    "workflows.start": (remote.RemoteWorkflowsHelper.start, runtime.MotetWorkflowsHelper.start, set()),
    "schedules.create": (remote.RemoteSchedulesHelper.create, runtime.MotetSchedulesHelper.create, {"run_as"}),
    "commands.run": (remote.RemoteCommandsHelper.run, runtime.MotetCommandsHelper.run, set()),
    "vault.get_credential": (remote.RemoteVaultHelper.get_credential, runtime.MotetVaultHelper.get_credential, set()),
    "vault.get_shared_credential": (remote.RemoteVaultHelper.get_shared_credential,
                                    runtime.MotetVaultHelper.get_shared_credential, set()),
    "vault.store_credential": (remote.RemoteVaultHelper.store_credential, runtime.MotetVaultHelper.store_credential, set()),
    "vault.delete_credential": (remote.RemoteVaultHelper.delete_credential, runtime.MotetVaultHelper.delete_credential, set()),
    "compose.do": (remote.RemoteMotetContext.do, None, {"suspend", "command_template"}),
    "compose.maybe": (remote.RemoteMotetContext.maybe, None, {"suspend", "command_template"}),
    "compose.join": (remote.RemoteMotetContext.join, None, {"suspend", "fail_fast", "raise_on_first_error"}),
    "compose.apply": (remote.RemoteMotetContext.apply, None, {"suspend", "command_template", "batch_size"}),
    "compose.dispatch": (remote.RemoteMotetContext.dispatch, None, {"max_parallel"}),
}
NO_OPTIONS = {
    "vault.get_api_key": (remote.RemoteVaultHelper.get_api_key, runtime.MotetVaultHelper.get_api_key),
    "vault.get_bearer_token": (remote.RemoteVaultHelper.get_bearer_token, runtime.MotetVaultHelper.get_bearer_token),
    "lockbox.use": (remote.RemoteLockboxHelper.use, runtime.MotetLockboxHelper.use),
}


def _keyword_only(fn: Any) -> Set[str]:
    return {p.name for p in inspect.signature(fn).parameters.values() if p.kind == p.KEYWORD_ONLY}


def _keywords(fn: Any) -> Set[str]:
    return {p.name for p in inspect.signature(fn).parameters.values()
            if p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD) and p.name != "self"}


def _described(method: str) -> Dict[str, Any]:
    return interface().methods[method]["params"]["properties"]


def test_the_description_names_every_kwargs_method_this_test_knows() -> None:
    with_kwargs = sorted(name for name, entry in interface().methods.items()
                         if "kwargs" in (entry.get("params") or {}).get("properties", {}))
    assert with_kwargs == sorted(METHODS)
    for name in NO_OPTIONS:
        assert "kwargs" not in _described(name), name


@pytest.mark.parametrize("method", sorted(METHODS))
def test_the_descriptions_options_are_the_remote_helpers_keywords(method: str) -> None:
    remote_fn, runtime_fn, top_level = METHODS[method]
    kwargs = _described(method)["kwargs"]
    assert kwargs["additionalProperties"] is False
    assert set(kwargs["properties"]) == _keyword_only(remote_fn) - top_level, method
    assert not any(p.kind == p.VAR_KEYWORD for p in inspect.signature(remote_fn).parameters.values())
    if runtime_fn is not None:
        assert set(kwargs["properties"]) <= _keywords(runtime_fn), method


@pytest.mark.parametrize("method", sorted(NO_OPTIONS))
def test_the_service_reads_take_only_the_service_name(method: str) -> None:
    remote_fn, runtime_fn = NO_OPTIONS[method]
    # Each takes the one name it reads: a service, or a person's Lockbox entry.
    only = "entry" if method == "lockbox.use" else "service_name"
    for fn in (remote_fn, runtime_fn):
        params = [p for p in inspect.signature(fn).parameters.values() if p.name != "self"]
        assert [p.name for p in params] == [only], method


class _Session:
    def __init__(self) -> None:
        self.sent: List[Tuple[str, Dict[str, Any]]] = []

    def upcall(self, call: str, method: str, params: Dict[str, Any]) -> Any:
        self.sent.append((method, params))
        return {"result": {}, "credential": None, "api_key": "k", "run_id": "r", "data": None, "results": [],
                "command_ids": [], "stored": True, "deleted": True}


def _context() -> Tuple[remote.RemoteMotetContext, _Session]:
    session = _Session()
    ctx = remote.RemoteMotetContext(session, "c1", {"bundle_id": "shop", "tenant_id": "acme", "principal_id": "ada"})
    return ctx, session


def test_the_remote_context_sends_the_options_a_call_set_by_name_and_refuses_the_rest() -> None:
    ctx, session = _context()
    ctx.models.infer("openai", "gpt-4o-mini", [{"role": "user", "content": "hi"}], temperature=0.2, max_tokens=5)
    assert session.sent[-1][1]["kwargs"] == {"temperature": 0.2, "max_tokens": 5}
    ctx.models.stream("openai", "gpt-4o-mini", [])
    assert session.sent[-1][1]["kwargs"] == {}
    ctx.vault.get_api_key("github")
    assert "kwargs" not in session.sent[-1][1]
    ctx.schedules.create("shop.sync", {}, "recurring", interval_seconds=60, run_as="shop/nightly", max_executions=3)
    assert session.sent[-1][1]["run_as"] == "shop/nightly"
    assert session.sent[-1][1]["kwargs"] == {"interval_seconds": 60, "max_executions": 3}
    ctx.do("shop.other", {"a": 1}, timeout_seconds=30)
    assert session.sent[-1][1]["kwargs"] == {"timeout_seconds": 30}
    with pytest.raises(TypeError):
        ctx.models.infer("openai", "gpt-4o-mini", [], tenant_id="other")
    with pytest.raises(TypeError):
        ctx.vault.get_credential("cursor", context=object())
    with pytest.raises(TypeError):
        ctx.vault.get_api_key("github", scope="user")
    assert all(validate_params(method, {"call": "c1", **params}) == [] for method, params in session.sent)


def test_the_session_refuses_an_option_the_description_does_not_name() -> None:
    base = {"call": "c1", "provider": "openai", "model_name": "m", "messages": []}
    assert validate_params("models.infer", {**base, "kwargs": {"temperature": 0.1}}) == []
    assert validate_params("models.infer", {**base, "kwargs": {"foo": 1}}) == ["params.kwargs: unexpected member 'foo'"]
    assert validate_params("models.infer", {**base, "kwargs": {"temperature": "hot"}}) == [
        "params.kwargs.temperature: expected number or null, got str"]
    assert validate_params("vault.get_api_key", {"call": "c1", "service_name": "github", "kwargs": {}}) == [
        "params: unexpected member 'kwargs'"]


def _servicer(monkeypatch: pytest.MonkeyPatch) -> Tuple[CallServicer, Mock]:
    motet = Mock()
    motet.bundle_id = None  # core code: no manifest policy applies
    monkeypatch.setattr(CallServicer, "_check_upcall", lambda self, method, params: None)
    return CallServicer(motet, session=Mock(), call_id="c1"), motet


def test_the_servicer_forwards_the_admitted_options_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    servicer, motet = _servicer(monkeypatch)
    messages = [{"role": "user", "content": "hi"}]
    servicer._serve("models.infer", {"call": "c1", "provider": "openai", "model_name": "m", "messages": messages,
                                     "kwargs": {"temperature": 0.2, "tools": []}})
    motet.models.infer.assert_called_once_with("openai", "m", messages, temperature=0.2, tools=[])
    servicer._serve("agents.turn", {"call": "c1", "agent_id": "shop.helper", "messages": messages})
    motet.agents.turn.assert_called_once_with("shop.helper", messages)
    servicer._serve("workflows.run", {"call": "c1", "workflow_id": "shop.flow", "kwargs": {"max_step_retries": 1}})
    motet.workflows.run.assert_called_once_with("shop.flow", context=None, max_step_retries=1)
    servicer._serve("schedules.create", {"call": "c1", "target_command_type": "shop.sync", "target_command_data": {},
                                         "schedule_type": "recurring", "run_as": "shop/nightly",
                                         "kwargs": {"interval_seconds": 60, "name": "nightly"}})
    motet.schedules.create.assert_called_once_with("shop.sync", {}, "recurring", run_as="shop/nightly",
                                                   interval_seconds=60, name="nightly")
    servicer._serve("vault.get_api_key", {"call": "c1", "service_name": "github"})
    motet.vault.get_api_key.assert_called_once_with("github")
    servicer._serve("vault.store_credential", {"call": "c1", "credential_key": "cursor", "credential_data": {"v": 1},
                                               "kwargs": {"scope": "user", "credential_type": "custom"}})
    motet.vault.store_credential.assert_called_once_with("cursor", {"v": 1}, scope="user", credential_type="custom")


def test_the_runtime_vault_helper_takes_the_option_names_as_strings_or_enums() -> None:
    from motet.core.security.vault_service import CredentialScope, CredentialType

    client = Mock()
    motet = Mock(tenant_id="acme", principal_id="ada", project_id="default", bundle_id=None)
    helper = runtime.MotetVaultHelper(motet, client)
    helper.get_credential("github_token", credential_type="api_key", required_scopes=["tenant"])
    assert client.get_credential.call_args.kwargs == {"credential_type": CredentialType.API_KEY,
                                                      "required_scopes": [CredentialScope.TENANT]}
    helper.store_credential("cursor", {"v": 1}, credential_type="custom")
    assert client.store_credential.call_args.kwargs == {"credential_type": CredentialType.CUSTOM}
    with pytest.raises(ValueError):
        helper.get_credential("github_token", credential_type="not-a-type")
