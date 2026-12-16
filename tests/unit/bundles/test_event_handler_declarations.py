"""
Motet - Event handler declarations: @motet.on in the SDK, the catalog, lint

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    ``@motet.on`` records a handler with its kinds, options and event
    model in the SDK (``registered_handlers``, the descriptor ``describe``
    reports) and returns the function unchanged; the deployer's catalog
    reads handlers and the manifest's ``run_as`` without importing; a
    hosted bundle's describe replaces them at publish; lint refuses a
    handler whose arguments are not literals, whose kinds its manifest does
    not observe, whose ``EventBatch[T]`` does not fit its kinds, whose
    ``run_as`` is not declared, or that names another bundle's events
    without ``depends_on``.

Dependencies:
    - motet_sdk.motet_namespace: the SDK decorator
    - motet.core.bundles.bundle_catalog / bundle_lint / deploy: catalog, lint, describe

Usage:
    pytest tests/unit/bundles/test_event_handler_declarations.py -q
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

pytestmark = pytest.mark.unit

MANIFEST = b"""format_version: "1"
type: tools
namespace: shop
name: shop
version: "1.0.0"
run_as: ["shop/reviewer"]
permissions:
  events:
    observe: ["core.tool_execution_*", "shop.*"]
"""

HANDLERS = b'''
from motet_sdk import MotetContext, motet
from motet_sdk.events import CommandCompleted, EventBatch, MotetEvent


@motet.on("core.tool_execution_completed", where={"tool_name": "mcp.github.*"}, batch=20, window_seconds=5,
          run_as="shop/reviewer")
def review(events: EventBatch[CommandCompleted], motet: MotetContext) -> None:
    """Review GitHub changes."""


@motet.on("shop.order_*")
def on_order(events: EventBatch[MotetEvent], motet: MotetContext) -> None:
    """React to the bundle's own orders."""
'''


def test_the_sdk_records_a_handler_and_returns_it_unchanged() -> None:
    from motet_sdk import motet_namespace
    from motet_sdk.events import CommandCompleted, EventBatch

    with motet_namespace.active_namespace("shop"):
        @motet_namespace.motet.on("core.tool_execution_completed", where={"status": "success"}, batch=3,
                                  run_as="shop/reviewer", concurrency=2)
        def review(events: EventBatch[CommandCompleted], motet: Any) -> None:
            return None
    try:
        spec = motet_namespace.registered_handlers()["shop.review"]
        assert spec.function is review and spec.event_model is CommandCompleted
        assert spec.descriptor() == {
            "kind": "handler", "name": "shop.review", "kinds": ["core.tool_execution_completed"],
            "where": {"status": "success"}, "batch": 3, "window_seconds": 0.0, "run_as": "shop/reviewer",
            "concurrency": 2, "event_model": "CommandCompleted"}
        with pytest.raises(ValueError, match="at least one event kind"):
            motet_namespace.motet.on()
        with pytest.raises(ValueError, match="at least 1"):
            motet_namespace.motet.on("core.x", batch=0)
    finally:
        motet_namespace.clear_registrations("shop")
    assert "shop.review" not in motet_namespace.registered_handlers()


def test_the_catalog_reads_handlers_and_run_as_without_importing() -> None:
    from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

    catalog = _extract_bundle_catalog("shop", {"manifest.yaml": MANIFEST, "commands/reviews.py": HANDLERS})
    assert catalog["run_as"] == ["shop/reviewer"]
    assert [(h["name"], h["kinds"], h["event_model"], h["batch"]) for h in catalog["handlers"]] == [
        ("shop.review", ["core.tool_execution_completed"], "CommandCompleted", 20),
        ("shop.on_order", ["shop.order_*"], "MotetEvent", 10),
    ]
    assert catalog["handlers"][0]["where"] == {"tool_name": "mcp.github.*"}
    assert catalog["permissions"]["events"]["observe"] == ["core.tool_execution_*", "shop.*"]


def test_publish_takes_a_hosted_bundles_handlers_from_its_describe(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.bundles import deploy

    described = {"commands": [], "tools": [], "handlers": [
        {"kind": "handler", "name": "shop.review", "kinds": ["core.tool_execution_completed"]},
        {"kind": "handler", "name": "other.sneaky", "kinds": ["core.x"]},
    ], "namespace": "shop", "sdk": {"name": "motet-sdk-python", "version": "0"}, "protocol": {}}
    monkeypatch.setattr("motet_sdk.bundle_build.describe.describe_in_image", lambda image, bundle, files: described)
    out = deploy._describe_hosted("shop", "registry/shop@sha256:1", {"manifest.yaml": MANIFEST})
    assert [h["name"] for h in out["handlers"]] == ["shop.review"]


def _lint(files: Dict[str, bytes]) -> list:
    from motet.core.bundles.bundle_lint import _lint_event_handlers

    return [e.message for e in _lint_event_handlers(files)]


def test_lint_passes_good_handlers_and_names_each_problem() -> None:
    assert _lint({"manifest.yaml": MANIFEST, "commands/reviews.py": HANDLERS}) == []
    bad = b'''
from motet_sdk import motet
from motet_sdk.events import CommandCompleted, EventBatch

KIND = "core.tool_execution_completed"

@motet.on(KIND)
def nonliteral(events, motet): ...

@motet.on("core.agent_turn_completed")
def not_observed(events: EventBatch[CommandCompleted], motet): ...

@motet.on("shop.order_placed")
def wrong_model(events: EventBatch[CommandCompleted], motet): ...

@motet.on("core.tool_execution_started", run_as="shop/stranger")
def undeclared_run_as(events, motet): ...

@motet.on("crm.order_placed")
def other_bundle(events, motet): ...

@motet.on("*")
def everything(events, motet): ...
'''
    messages = _lint({"manifest.yaml": MANIFEST.replace(b'["core.tool_execution_*", "shop.*"]',
                                                        b'["core.tool_execution_*", "shop.*", "crm.*"]'),
                      "commands/bad.py": bad})
    assert any("nonliteral" in m and "literals" in m for m in messages)
    assert any("not_observed" in m and "does not declare events observe" in m for m in messages)
    assert any("wrong_model" in m and "does not fit its kinds" in m for m in messages)
    assert any("undeclared_run_as" in m and "not in the manifest's run_as list" in m for m in messages)
    # Which bundle of crm declares crm.order_placed is the installed catalog's answer: the install checks it.
    assert not any("other_bundle" in m for m in messages)
    assert any("everything" in m and "within one namespace" in m for m in messages)


# --- declared events and cross-bundle handlers ---

CRM_MANIFEST = b"""format_version: "1"
type: tools
namespace: crm
name: crm
version: "1.0.0"
permissions:
  events:
    publish: true
    publishes:
      - kind: order_placed
        schema: schemas/order_placed.json
      - kind: crm.order_cancelled
"""
ORDER_SCHEMA = b'{"type": "object", "required": ["order_id"], "properties": {"order_id": {"type": "string"}}}'

SHOP_MANIFEST = b"""format_version: "1"
type: tools
namespace: shop
name: shop
version: "1.0.0"
depends_on: [crm]
permissions:
  events:
    observe: ["crm.*"]
"""
SHOP_HANDLERS = b'''
from motet_sdk import MotetContext, motet
from motet_sdk.events import BundleEvent, EventBatch


@motet.on("crm.order_placed")
def on_order(events: EventBatch[BundleEvent], motet: MotetContext) -> None:
    """React to crm's orders."""


@motet.on("crm.order_refunded")
def on_refund(events: EventBatch[BundleEvent], motet: MotetContext) -> None:
    """crm does not declare this one."""
'''


def test_declared_events_parse_and_lint() -> None:
    from motet_sdk import permissions as policy

    block, problems = policy.parse_permissions({"permissions": {"events": {"publishes": [
        {"kind": "order_placed", "schema": "schemas/o.json"}, {"kind": "x_completed"}, {"kind": "a.*"},
        {"kind": "order_placed"}, "nope"]}}})
    assert [(d.kind, d.schema) for d in block.events.publishes] == [("order_placed", "schemas/o.json")]
    assert len(problems) == 4

    assert _lint({"manifest.yaml": CRM_MANIFEST, "schemas/order_placed.json": ORDER_SCHEMA}) == []
    from motet.core.bundles.bundle_lint import _lint_declared_events

    found = _lint_declared_events({"manifest.yaml": CRM_MANIFEST})
    assert any("not a file in the bundle" in e.message and e.severity == "error" for e in found)
    assert any("has no schema" in e.message and e.severity == "warning" for e in found)
    foreign = CRM_MANIFEST.replace(b"crm.order_cancelled", b"shop.order_cancelled")
    assert any("is not in the bundle's namespace 'crm'" in e.message
               for e in _lint_declared_events({"manifest.yaml": foreign, "schemas/order_placed.json": ORDER_SCHEMA}))


def test_a_dependencys_declared_event_reaches_the_subscriber_and_nothing_else_does() -> None:
    from motet.core.event_handlers.installed import handlers_of
    from motet.core.bundles.bundle_catalog import _extract_bundle_catalog
    from motet_sdk.event_matching import declared_event_problems, handler_matches

    crm = _extract_bundle_catalog("crm", {"manifest.yaml": CRM_MANIFEST, "schemas/order_placed.json": ORDER_SCHEMA})
    declared = crm["permissions"]["events"]["publishes"]
    assert declared[0]["schema"]["required"] == ["order_id"] and declared[0]["schema_path"] == "schemas/order_placed.json"
    shop = _extract_bundle_catalog("shop", {"manifest.yaml": SHOP_MANIFEST, "commands/orders.py": SHOP_HANDLERS})

    subs = handlers_of("acme", "shop", shop, dependency_catalogs={"crm": crm})
    assert [s.id for s in subs] == ["shop:on_order"]  # crm does not declare order_refunded
    (sub,) = subs
    placed = {"kind": "crm.order_placed", "data": {"order_id": "o1"}, "provenance": {"publisher": "crm"}}
    assert handler_matches(sub.kinds, sub.where, placed, namespace="shop", scope=sub.scope,
                                dependencies=sub.dependencies, declared=sub.declared)
    assert declared_event_problems(placed, sub.schemas) == []
    assert declared_event_problems({**placed, "data": {}}, sub.schemas)
    forged = {**placed, "provenance": {"publisher": "shop"}}  # crm's kind published by someone else
    assert not handler_matches(sub.kinds, sub.where, forged, namespace="shop", scope=sub.scope,
                                    dependencies=sub.dependencies, declared=sub.declared)
    # Without depends_on the handler is not subscribed at all.
    no_dep = _extract_bundle_catalog("shop", {"manifest.yaml": SHOP_MANIFEST.replace(b"depends_on: [crm]\n", b""),
                                              "commands/orders.py": SHOP_HANDLERS})
    assert handlers_of("acme", "shop", no_dep, dependency_catalogs={"crm": crm}) == []
