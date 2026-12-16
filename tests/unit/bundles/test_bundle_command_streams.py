"""
Motet - A bundle command's declared stream reaches the command

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-03

Description:
    ``@motet.command(streaming_enabled=True, stream_key=...)`` in a bundle:
    the SDK records it, describe reports it, the catalog's descriptors keep
    it, and a command built from them (a stand-in on another worker, or the
    seat's own registration) writes to that stream with the runtime's rule:
    ``data.stream_key``, then the declared key (``auto``, ``{task_id}``),
    then the task's stream; a command not declared streaming is left alone.
    Every named stream that is not a task response stream is put under
    ``{tenant}:stream:`` (``task_stream_key``), so a seat's write passes the
    Valkey gateway and never reaches the tenant's data keys, and the
    context's per-event keys (a bundle's ``stream_event(stream_key=...)``)
    are scoped the same way.

Dependencies:
    - motet_sdk.motet_namespace, motet_sdk.process.host: the SDK side
    - motet.core.bundles.process.registration, motet.core.bundles.hosted_proxies: the runtime side

Usage:
    pytest tests/unit/bundles/test_bundle_command_streams.py -q
"""

from __future__ import annotations

from typing import Any, Dict, Iterator

import pytest

from motet.core.bundles.hosted_proxies import proxy_command_class
from motet.core.bundles.process.registration import descriptors_from_describe
from motet.core.distributed.tenant_keys import task_response_stream

pytestmark = pytest.mark.unit


@pytest.fixture
def described() -> Iterator[Dict[str, Any]]:
    """The describe reply of a bundle with a custom-stream, an auto-stream and a plain command."""
    from motet_sdk import motet
    from motet_sdk import motet_namespace
    from motet_sdk.process import host

    with motet_namespace.active_namespace("sales"):
        @motet.command(streaming_enabled=True, stream_key="sales:{task_id}:events")
        def watch(data: Any, motet: Any) -> Dict[str, Any]:
            """Watch."""
            return {}

        @motet.command(streaming_enabled=True, stream_key="auto")
        def tail(data: Any, motet: Any) -> Dict[str, Any]:
            """Tail."""
            return {}

        @motet.command(streaming_enabled=True)
        def chat(data: Any, motet: Any) -> Dict[str, Any]:
            """Chat."""
            return {}

        @motet.command()
        def plain(data: Any, motet: Any) -> Dict[str, Any]:
            """Plain."""
            return {}

    try:
        yield host.describe("sales", "sales")
    finally:
        motet_namespace.clear_registrations("sales")


def _built(described: Dict[str, Any], name: str, data: Dict[str, Any] | None = None) -> Any:
    desc = next(d for d in descriptors_from_describe("sales", described) if d["name"] == name)
    impl = proxy_command_class(desc)
    return impl(task_id="t1", conversation_id="c1", tenant_id="acme", principal_id="u1",
                data=impl._get_data_class().model_validate(data or {}))


def test_describe_and_the_descriptors_carry_the_declared_stream(described: Dict[str, Any]) -> None:
    by_name = {d["name"]: d for d in descriptors_from_describe("sales", described)}
    assert (by_name["sales.watch"]["streaming_enabled"], by_name["sales.watch"]["stream_key"]) == (
        True, "sales:{task_id}:events")
    assert by_name["sales.tail"]["stream_key"] == "auto"
    assert (by_name["sales.plain"]["streaming_enabled"], by_name["sales.plain"]["stream_key"]) == (False, None)


def test_a_command_built_from_the_descriptor_writes_to_the_declared_stream(described: Dict[str, Any]) -> None:
    assert _built(described, "sales.watch").stream_key == "acme:stream:sales:t1:events"
    assert _built(described, "sales.tail").stream_key == "acme:stream:sales.tail_stream:t1:events"
    assert _built(described, "sales.chat").stream_key == task_response_stream("acme", "t1")
    plain = _built(described, "sales.plain")
    assert plain.stream_key is None and not plain._stream_enabled


def test_the_callers_data_stream_key_wins(described: Dict[str, Any]) -> None:
    assert _built(described, "sales.watch", {"stream_key": "mine"}).stream_key == "acme:stream:mine"
    unified = task_response_stream("acme", "t9")
    assert _built(described, "sales.watch", {"stream_key": unified}).stream_key == unified  # already the tenant's


def test_the_seats_registration_applies_the_same_stream(described: Dict[str, Any]) -> None:
    from motet.core.bundles.process.registration import register_command
    from motet.core.commands.command_type_registry import command_type_registry

    desc = next(d for d in described["commands"] if d["name"] == "sales.watch")
    try:
        register_command("sales", desc, None)
        reg = command_type_registry.get("sales.watch")
        command = reg.implementation(task_id="t1", conversation_id="c1", tenant_id="acme", principal_id="u1",
                                     data=reg.data_class.model_validate({}))
        assert command.stream_key == "acme:stream:sales:t1:events"
    finally:
        command_type_registry.unregister("sales.watch")


def test_a_named_stream_is_put_under_the_tenant_once() -> None:
    from motet.core.distributed.tenant_keys import task_stream_key

    assert task_stream_key("acme", "sales:t1:events") == "acme:stream:sales:t1:events"
    assert task_stream_key("acme", "acme:stream:sales:t1:events") == "acme:stream:sales:t1:events"
    with pytest.raises(ValueError):
        task_stream_key(None, "sales:t1:events")
    with pytest.raises(ValueError):
        task_stream_key("acme", " ")


def test_the_contexts_per_event_keys_are_put_under_the_tenant() -> None:
    from motet.core.commands.context import MotetContext

    motet = MotetContext(redis=None, worker_context={}, task_id="t1", command_id="c1", conversation_id="cv",
                         tenant_id="acme", principal_id="u1", project_id="default")
    assert motet._stream_key_for("debug:stream") == "acme:stream:debug:stream"
    assert motet._stream_key_for("memory:summary_due") == "acme:stream:memory:summary_due"
    assert motet._stream_key_for(None) == motet.stream_key == task_response_stream("acme", "t1")


def test_a_bundle_seat_may_write_a_scoped_stream_and_not_an_unscoped_one() -> None:

    from motet.core.valkey_gateway.commands import CommandTable
    from motet.core.valkey_gateway.rules import Identity, RuleEngine

    table = CommandTable.recorded()
    seat = Identity(seat_id="bundle_1234", tenant_id="acme", role="bundle", bundle_id="sales")

    def xadd(key: str) -> bool:
        args = [b"XADD", key.encode(), b"*", b"event_type", b"progress"]
        return RuleEngine().decide(seat, args, table.lookup(args)).allowed

    assert xadd("acme:stream:sales:t1:events") and xadd("acme:stream:sales.tail_stream:t1:events")
    assert not xadd("sales:t1:events") and not xadd("sales.tail_stream:t1:events")
