"""
Motet SDK - Which events reach an event handler

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    The rules the platform applies before any seat wakes, and the local
    runtime stand-in applies on a laptop: does this event go to this
    handler.

    1. Its kind matches one of the handler's kinds (``fnmatch`` globs).
    2. Its ``where`` holds: each key names a field of the event's ``data``
       (or ``provenance.<field>``, ``kind``, ``source``); the value is
       compared as text, as a glob when it has ``*``, ``?`` or ``[``; a
       list means any of its values.
    3. The bundle may see it: under ``observe_scope: own`` only its
       namespace's own events (its bundles published them, or they are
       its commands' lifecycle) reach its handlers; under ``tenant``
       every platform event of the tenant does. An event another
       namespace's bundle published reaches it only when that bundle
       is named in ``depends_on`` and declares the kind, in either scope.
       An event's publisher is the namespace of the bundle that
       published it.
    4. It is not deeper than the depth cap (``depth_exceeded``): an event a
       handler caused carries the handler's depth + 1.

Dependencies:
    - fnmatch: kind and value globs
    - motet_sdk.permissions: the own scope (``event_in_own_scope``)

Usage:
    from motet_sdk.event_matching import handler_matches, where_matches

    handler_matches(["core.tool_execution_completed"], {"tool_name": "mcp.github.*"}, event,
                         namespace="reviewer", scope="tenant")

Notes:
    - Pure: no I/O, no environment, no runtime.
"""

from __future__ import annotations

from fnmatch import fnmatchcase
from typing import Any, Iterable, List, Mapping, Optional

_GLOB = ("*", "?", "[")


def _field(event: Mapping[str, Any], name: str) -> Any:
    if name in ("kind", "source", "event_id"):
        return event.get(name)
    if name.startswith("provenance."):
        provenance = event.get("provenance")
        return provenance.get(name.split(".", 1)[1]) if isinstance(provenance, Mapping) else None
    data = event.get("data")
    if isinstance(data, Mapping):
        value: Any = data
        for part in name.split("."):
            if not isinstance(value, Mapping) or part not in value:
                return None
            value = value[part]
        return value
    return None


def _value_matches(actual: Any, wanted: Any) -> bool:
    if isinstance(wanted, (list, tuple, set)):
        return any(_value_matches(actual, w) for w in wanted)
    if actual is None:
        return wanted is None
    if isinstance(wanted, bool) or isinstance(actual, bool):
        return str(actual).lower() == str(wanted).lower()
    text, pattern = str(actual), str(wanted)
    if any(ch in pattern for ch in _GLOB):
        return fnmatchcase(text, pattern)
    return text == pattern


def where_matches(where: Optional[Mapping[str, Any]], event: Mapping[str, Any]) -> bool:
    """True when every ``where`` condition holds for ``event``."""
    for name, wanted in (where or {}).items():
        if not _value_matches(_field(event, str(name)), wanted):
            return False
    return True


def kind_matches(kind: Any, kinds: Iterable[str]) -> bool:
    return any(fnmatchcase(str(kind or ""), str(pattern)) for pattern in kinds)


def event_depth(event: Mapping[str, Any]) -> int:
    provenance = event.get("provenance") if isinstance(event, Mapping) else None
    try:
        return max(0, int((provenance or {}).get("depth") or 0))
    except (TypeError, ValueError):
        return 0


def depth_exceeded(event: Mapping[str, Any], cap: int) -> bool:
    """True when ``event`` is deeper than ``cap`` handlers."""
    return event_depth(event) > int(cap)


def visible_to(namespace: str, event: Mapping[str, Any], *, scope: str, dependencies: Iterable[str] = (),
               declared: Optional[Mapping[str, Iterable[str]]] = None) -> bool:
    """True when the handlers of a bundle in ``namespace`` may receive ``event`` under ``scope``.

    An event's publisher is the namespace of the bundle whose code
    published it. One from another namespace reaches the handler only when
    that namespace is in ``dependencies`` (the namespaces of the bundles
    in ``depends_on``) and its bundles declare the kind (``declared`` maps
    each to its declared kinds, bare or namespaced), in either scope
    (``own`` or ``tenant``). Platform events reach a ``tenant`` scope
    handler always, an ``own`` scope one when they are about the
    namespace's own commands. A
    webhook delivery (``publisher: webhook``) reaches it in either scope:
    the tenant registered the source, and ``events: observe`` names it.
    """
    from motet_sdk.permissions import SCOPE_TENANT, event_in_own_scope

    kind = str(event.get("kind") or "")
    provenance = event.get("provenance") if isinstance(event.get("provenance"), Mapping) else {}
    publisher = str(provenance.get("publisher") or "core")
    head = kind.split(".", 1)[0] if "." in kind else ""
    if publisher != "core" and head != publisher:
        return False  # a bundle's event outside its own namespace: never genuine
    if publisher == "webhook":
        return True  # the tenant's webhook sources: observing the kind is the grant, in either scope
    if publisher not in ("core", namespace):
        if publisher not in set(dependencies or ()):
            return False
        kinds = [k if "." in str(k) else f"{publisher}.{k}" for k in (declared or {}).get(publisher) or ()]
        return kind.startswith(f"{publisher}.") and kind_matches(kind, kinds)
    if scope == SCOPE_TENANT:
        return True
    return event_in_own_scope(namespace, dict(event))


def handler_matches(
    kinds: Iterable[str], where: Optional[Mapping[str, Any]], event: Mapping[str, Any], *, namespace: str,
    scope: str, dependencies: Iterable[str] = (), declared: Optional[Mapping[str, Iterable[str]]] = None,
) -> bool:
    """True when ``event`` goes to a handler of a bundle in ``namespace`` with ``kinds`` and ``where``."""
    if not isinstance(event, Mapping) or not kind_matches(event.get("kind"), kinds):
        return False
    if not where_matches(where, event):
        return False
    return visible_to(namespace, event, scope=scope, dependencies=dependencies, declared=declared)


def declared_event_problems(event: Mapping[str, Any], schemas: Optional[Mapping[str, Any]]) -> List[str]:
    """What is wrong with ``event``'s ``data`` against its kind's declared schema; [] when it has none or fits.

    The schema is checked with the SDK's validator (the JSON Schema subset
    of ``motet_sdk.process.interface``: types, properties, required,
    additionalProperties, items, enum, const, anyOf, lengths); other
    keywords are not checked.
    """
    from motet_sdk.process.interface import validate

    schema = (schemas or {}).get(str(event.get("kind") or ""))
    if not isinstance(schema, Mapping):
        return []
    data = event.get("data") if event.get("data") is not None else {}
    return validate(data, dict(schema), path="$.data")


def handler_problems(
    namespace: str, handler: Mapping[str, Any], *, permissions: Any, run_as: Iterable[str] = (),
    declared: Optional[Mapping[str, Iterable[str]]] = None,
) -> List[str]:
    """What is wrong with one ``@motet.on`` handler (a catalog descriptor) of a bundle in ``namespace``.

    - every kind is a kind or a glob within one namespace (``core.*``,
      ``shop.order_*``; not ``*`` alone or ``*.x``);
    - ``events: observe`` covers every kind (``permissions`` is the
      bundle's parsed ``Permissions``);
    - a kind of another namespace needs a bundle of that namespace in
      ``depends_on`` that declares it: ``declared`` maps each dependency's
      namespace to the kinds its bundles declare (the install's check; lint
      passes None, since only the installed catalog knows the bundles);
    - the ``EventBatch[T]`` model fits the kinds (``model_for_kind``):
      ``MotetEvent`` fits any; a catalog model fits only its own kinds; a
      model of the bundle's own (a ``BundleEvent`` subclass) only bundle
      kinds;
    - ``run_as`` is empty (the bundle's own principal), the namespace, or
      a name under ``<namespace>/`` that one of the manifest's ``run_as``
      entries covers;
    - ``batch`` and ``concurrency`` are at least 1, ``window_seconds`` at
      least 0.
    """
    from motet_sdk import event_catalog
    from motet_sdk.permissions import observe_refusal

    problems: List[str] = []
    name = str(handler.get("name") or "?")
    kinds = [str(k) for k in handler.get("kinds") or [] if str(k or "").strip()]
    if not kinds:
        return [f"handler {name}: names no event kind"]
    for kind in kinds:
        head, sep, rest = kind.partition(".")
        if not sep or not rest or any(ch in head for ch in _GLOB):
            problems.append(f"handler {name}: {kind!r} is not a kind or a glob within one namespace "
                            f"(e.g. core.tool_execution_completed, {namespace}.order_*)")
            continue
        if head not in ("core", "webhook", namespace) and declared is not None:
            # Which bundle of another namespace declares the kind is the installed catalog's answer.
            if head not in declared:
                problems.append(f"handler {name}: {kind!r} is an event of namespace {head!r}; name the bundle "
                                f"that declares it in depends_on")
            else:
                listed = [k if "." in str(k) else f"{head}.{k}" for k in declared.get(head) or ()]
                if not kind_matches(kind, listed) and not any(fnmatchcase(k, kind) for k in listed):
                    problems.append(f"handler {name}: {kind!r} is not an event namespace {head!r}'s bundles "
                                    f"in depends_on declare")
    refused = observe_refusal(namespace, kinds, permissions=permissions)
    if refused:
        problems.append(f"handler {name}: {refused}")
    model_name = str(handler.get("event_model") or "MotetEvent")
    expected = {event_catalog.model_for_kind(kind) for kind in kinds}
    known = getattr(event_catalog, model_name, None)
    if model_name != "MotetEvent":
        if isinstance(known, type) and issubclass(known, event_catalog.MotetEvent) and known is not event_catalog.BundleEvent:
            if expected != {known}:
                problems.append(f"handler {name}: EventBatch[{model_name}] does not fit its kinds "
                                f"({', '.join(sorted(m.__name__ for m in expected))}); use the kinds' model or MotetEvent")
        elif expected != {event_catalog.BundleEvent}:
            problems.append(f"handler {name}: EventBatch[{model_name}] is a bundle event model, and its kinds include "
                            f"platform events ({', '.join(sorted(m.__name__ for m in expected))})")
    principal = str(handler.get("run_as") or "").strip()
    if principal and principal != namespace:
        entries = [str(e) for e in run_as or ()]
        if not principal.startswith(f"{namespace}/"):
            problems.append(f"handler {name}: run_as {principal!r} is outside the bundle's namespace "
                            f"({namespace} or {namespace}/...)")
        elif not any(fnmatchcase(principal, e) for e in entries):
            problems.append(f"handler {name}: run_as {principal!r} is not in the manifest's run_as list")
    try:
        if int(handler.get("batch") or 1) < 1 or int(handler.get("concurrency") or 1) < 1 \
                or float(handler.get("window_seconds") or 0) < 0:
            problems.append(f"handler {name}: batch and concurrency are at least 1, window_seconds at least 0")
    except (TypeError, ValueError):
        problems.append(f"handler {name}: batch, concurrency and window_seconds are numbers")
    return problems


__all__ = [
    "declared_event_problems",
    "handler_problems",
    "depth_exceeded",
    "event_depth",
    "kind_matches",
    "handler_matches",
    "visible_to",
    "where_matches",
]
