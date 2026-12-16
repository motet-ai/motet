"""
Motet - MCP Tool Review

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    How every installed MCP server is held to its review.
    An installed version's offered tools are its stored tool list: the
    reviewed tools of a tenant's own server, the publish listing of an
    operator's. The review is those tools' schema shapes and text digests
    and the names the review turned off (``Reviewed``), carried on the
    service's config as ``x-review`` (``review_for_installed``). A review's
    tool rows (``server.yaml`` ``tools``) give the offered tools as the
    stored list keeps them (``reviewed_tools``) and the ones turned off
    (``turned_off``), once (``Reviewed.from_rows``); ``schema_shape`` and
    ``tool_text_digest`` are what a listing is held to, and
    ``listing_mismatch`` is why a listing no longer fits the review.

    Each instance holds its server to it (``ToolHold``), on the one path
    every request and answer takes (the proxy in the server's seat):

    - a ``tools/call`` naming a tool outside the offered list, or one held,
      is answered with an error and never reaches the server, so a tool the
      server adds is not callable until a version that offers it is
      published;
    - a ``tools/list`` answer keeps only the offered tools that kept their
      schema's shape; an offered tool whose shape changed is held (not
      listed, not callable) until it is reviewed again; the answer's
      ``_meta`` reports what changed (``CHANGES_META``).

    A server its installing organization trusts to change its tools while
    it runs (the install's ``trust_changes``) is held to less
    (``Reviewed.trust``): a call is refused only for a tool the review turned off, and a listing
    keeps every tool but those, as the server lists it (``TRUST_ALL``).
    That holds for a server with one instance for the organization and for
    one with an instance per person: a person's instance is that person's
    own, so what it accepts is what that person's server offers. A tool
    the review did not read is still held to the organization's tool
    policy, which asks an approver first
    (``motet.core.oversight.tool_policy.effect_for_call``).

    The listing's ``_meta`` still reports what changed.

    A review that changes while the server runs replaces the hold in place
    (``ToolHold.taking_over``): the new hold keeps what the old one knew of
    the server's last listing, so a reviewed tool whose listed shape is not
    the reviewed one stays held without another listing. ``review_digest``
    is how an owner sees that an install's review is another one.

    What changed, against the review: ``new`` (listed, never reviewed),
    ``removed`` (offered, no longer listed), ``schema_changed`` (offered,
    held) and ``description_changed`` (offered, still listed; the model is
    shown the reviewed text). Names only: a description can carry
    the signed-in person's details.

Dependencies:
    - motet.core.mcp.remote_servers: which installed servers are a tenant's remote ones (``is_remote``)

Usage:
    review = review_for_installed(entry)          # the installed entry's tools and config
    hold = ToolHold.of(review)                    # None: the server is not held (a version with no stored list)
    refusal = hold.call_refusal("delete_issue")   # "the tool 'delete_issue' is not offered ..."
    answer = hold.hold_listing(result, whole=True)
    hold = ToolHold.of(new_review).taking_over(hold)   # the review changed; the server keeps running
    review_digest(review)                         # "3f9c..." ("" for a server that is not held)

Notes:
    - A version's publish listing is not held: its listing is the list.
    - A paged listing is held page by page; ``removed`` is reported only
      for a listing that came in one page.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Set

from motet.core.mcp.remote_servers import is_remote

# The keys of a reviewed tool the stored list keeps, as a server's listing spells them.
_STORED_TOOL_KEYS = ("name", "title", "description", "inputSchema", "annotations")
# The key of a listing's ``_meta`` that reports what changed against the review.
CHANGES_META = "dev.motet/changes"
CHANGE_KINDS = ("new", "removed", "schema_changed", "description_changed")
# The JSON-RPC code a refused call is answered with.
REFUSED_CALL_CODE = -32602
# How far a review's server is trusted to change its tools while it runs (``Reviewed.trust``).
TRUST_NONE = ""
TRUST_ALL = "all"
_TRUST_LEVELS = (TRUST_NONE, TRUST_ALL)


def turned_off(rows: Iterable[Any]) -> List[str]:
    """The names a review's tool rows (``server.yaml`` ``tools``) list without offering: turned off or unfit."""
    return [str(t["name"]) for t in rows
            if isinstance(t, dict) and t.get("name") and str(t.get("state") or "offered") != "offered"]


def reviewed_tools(server: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The offered tools as the stored list keeps them: the reviewed name, text and schema."""
    out: List[Dict[str, Any]] = []
    for tool in server.get("tools") or []:
        if not isinstance(tool, dict) or str(tool.get("state") or "offered") != "offered":
            continue
        out.append({k: tool[k] for k in _STORED_TOOL_KEYS if k in tool})
    return out


def tool_text_digest(tool: Dict[str, Any]) -> str:
    """A digest of the text a tool shows the model (its title and description), to see it changed without keeping it."""
    import hashlib

    annotations = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
    title = str(tool.get("title") or (annotations or {}).get("title") or "")
    text = json.dumps([title, str(tool.get("description") or "")], separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def schema_shape(schema: Any) -> Any:
    """A schema's shape: types, parameters and required ones, without values, defaults, examples or text."""
    if not isinstance(schema, dict):
        return None
    shape: Dict[str, Any] = {}
    kind = schema.get("type")
    if kind is not None:
        shape["type"] = sorted(kind) if isinstance(kind, list) else kind
    properties = schema.get("properties")
    if isinstance(properties, dict):
        shape["properties"] = {name: schema_shape(sub) for name, sub in sorted(properties.items())}
    required = schema.get("required")
    if isinstance(required, list):
        shape["required"] = sorted(str(r) for r in required)
    if "items" in schema:
        shape["items"] = schema_shape(schema.get("items"))
    for combinator in ("anyOf", "oneOf", "allOf"):
        options = schema.get(combinator)
        if isinstance(options, list):
            shape[combinator] = [schema_shape(o) for o in options]
    return shape


SCHEMA_TEXT_KEYS = ("description", "title")


def with_reviewed_text(listed: Any, reviewed: Any) -> Any:
    """``listed`` (a schema one connection gave) with the text of ``reviewed`` (the schema a review read).

    Everything a connection's schema says is kept (its parameters, types
    and allowed values) except its text: each ``description`` and ``title``
    is the reviewed schema's at the same place, and is dropped where the
    review read none. So a person's own schema can be shown to a model
    without showing it words nobody reviewed.
    """
    if not isinstance(listed, dict):
        return listed
    known: Dict[str, Any] = reviewed if isinstance(reviewed, dict) else {}
    out: Dict[str, Any] = {}
    for key, value in listed.items():
        if key in SCHEMA_TEXT_KEYS:
            continue
        if key == "properties" and isinstance(value, dict):
            reviewed_properties = known.get("properties")
            under: Dict[str, Any] = reviewed_properties if isinstance(reviewed_properties, dict) else {}
            out[key] = {name: with_reviewed_text(sub, under.get(name)) for name, sub in value.items()}
        elif key == "items":
            out[key] = with_reviewed_text(value, known.get("items"))
        elif key in ("anyOf", "oneOf", "allOf") and isinstance(value, list):
            options = known.get(key)
            beside: List[Any] = options if isinstance(options, list) else []
            out[key] = [with_reviewed_text(option, beside[i] if i < len(beside) else None)
                        for i, option in enumerate(value)]
        else:
            out[key] = value
    for key in SCHEMA_TEXT_KEYS:
        if isinstance(known.get(key), str):
            out[key] = known[key]
    return out


def listing_mismatch(server: Dict[str, Any], listed: List[Dict[str, Any]]) -> Optional[str]:
    """Why the server's own listing no longer fits the reviewed tools, or None."""
    by_name = {str(t.get("name")): t for t in listed if isinstance(t, dict)}
    missing, changed = [], []
    for tool in reviewed_tools(server):
        name = str(tool.get("name") or "")
        current = by_name.get(name)
        if current is None:
            missing.append(name)
        elif schema_shape(current.get("inputSchema") or {}) != schema_shape(tool.get("inputSchema") or {}):
            changed.append(name)
    if not (missing or changed):
        return None
    parts = []
    if missing:
        parts.append(f"no longer lists {', '.join(sorted(missing))}")
    if changed:
        parts.append(f"changed the parameters of {', '.join(sorted(changed))}")
    return f"the server {' and '.join(parts)}; review its tools again"


@dataclass(frozen=True)
class Reviewed:
    """What a review turned on: each offered tool's schema shape and text digest, and the names it turned off."""

    offered: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    off: FrozenSet[str] = frozenset()
    # How far the installing organization trusts the server to change its tools while it runs.
    trust: str = TRUST_NONE

    @classmethod
    def of(cls, tools: Iterable[Dict[str, Any]], *, off: Iterable[str] = (), trust: str = TRUST_NONE) -> "Reviewed":
        """From the offered tools as reviewed (name, title, description, inputSchema)."""
        return cls(offered={str(t["name"]): {"shape": schema_shape(t.get("inputSchema") or {}),
                                             "text": tool_text_digest(t)} for t in tools if t.get("name")},
                   off=frozenset(str(n) for n in off), trust=trust)

    @classmethod
    def from_rows(cls, rows: Iterable[Any]) -> "Reviewed":
        """From a review's tool rows: the offered ones as the stored list keeps them, the rest off."""
        rows = list(rows)
        return cls.of(reviewed_tools({"tools": rows}), off=turned_off(rows))

    @classmethod
    def from_config(cls, review: Dict[str, Any]) -> "Reviewed":
        """From a service's ``x-review`` (``as_config``)."""
        offered = review.get("offered")
        off = review.get("off", [])
        if not isinstance(offered, dict) or not all(isinstance(v, dict) for v in offered.values()) \
                or not isinstance(off, list) or not all(isinstance(n, str) for n in off):
            raise ValueError("x-review is not the review's offered tools and the names it turned off")
        trust = review.get("trust", TRUST_NONE)
        if trust not in _TRUST_LEVELS:
            raise ValueError(f"x-review names a trust it does not know: {trust!r}")
        return cls(offered={str(k): dict(v) for k, v in offered.items()}, off=frozenset(off), trust=trust)

    def as_config(self) -> Dict[str, Any]:
        return {"offered": self.offered, "off": sorted(self.off), **({"trust": self.trust} if self.trust else {})}

    def changes(self, listed: List[Dict[str, Any]], *, whole: bool = True) -> Dict[str, List[str]]:
        """What a listing changed against the review, by kind (``CHANGE_KINDS``); empty kinds left out.

        ``whole`` False is one page of a paged listing: nothing is reported removed.
        """
        by_name = {str(t.get("name")): t for t in listed if t.get("name")}
        found: Dict[str, List[str]] = {
            "new": sorted(n for n in by_name if n not in self.offered and n not in self.off),
            "removed": sorted(n for n in self.offered if n not in by_name) if whole else [],
            "schema_changed": sorted(n for n, r in self.offered.items() if n in by_name
                                     and schema_shape(by_name[n].get("inputSchema") or {}) != r.get("shape")),
        }
        found["description_changed"] = sorted(
            n for n, r in self.offered.items() if n in by_name and n not in found["schema_changed"]
            and tool_text_digest(by_name[n]) != r.get("text"))
        return {kind: names for kind, names in found.items() if names}


def review_for_installed(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """An installed server's ``x-review``: its stored list offered, the review's other names off; None if not held.

    The review's other names are the ones its ``server.yaml`` turned off, and for another publisher's package the
    ones the owner's install turned off (the entry's ``tools_off``).

    A tenant's own server is always held (a review that turned every tool off offers none); another is held when
    its version has a stored list. An install the organization trusts to change (the entry's ``trust_changes``) is
    held to less (``trust_for_installed``); the names the review turned off stay off.
    """
    server = dict(entry.get("config") or {})
    tools = [t for t in entry.get("tools") or [] if isinstance(t, dict)]
    if not is_remote(server) and not (tools or entry.get("list_version")):
        return None
    offered = {str(t["name"]) for t in tools if t.get("name")}
    off = [name for name in [*turned_off(server.get("tools") or []), *(entry.get("tools_off") or [])]
           if name not in offered]
    return Reviewed.of(tools, off=off, trust=trust_for_installed(entry)).as_config()


def review_digest(review: Optional[Dict[str, Any]]) -> str:
    """A short digest of an install's review (its ``x-review``, trust included); "" for a server that is not held."""
    import hashlib

    if review is None:
        return ""
    canonical = json.dumps(review, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def view_under_review(view: List[Dict[str, Any]], review: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """An organization's view of a server (what its running instance listed) held to the install's review.

    Only the reviewed tools for a server held to its review; every tool but the ones turned off for one the
    organization trusts to change (``TRUST_ALL``); the view as it is for a server that is not held. Raises
    ``ValueError`` for a review that cannot be read.
    """
    if review is None:
        return list(view)
    reviewed = Reviewed.from_config(review)
    if reviewed.trust == TRUST_ALL:
        return [t for t in view if str(t.get("name")) not in reviewed.off]
    return [t for t in view if str(t.get("name")) in reviewed.offered]


def trust_for_installed(entry: Dict[str, Any]) -> str:
    """How far an installed server is trusted to change its tools while it runs.

    ``TRUST_NONE`` unless the organization that installed it said so (the entry's ``trust_changes``), then
    ``TRUST_ALL``, whether the server runs one instance for the organization or one per person.
    """
    return TRUST_ALL if entry.get("trust_changes") else TRUST_NONE


def unreviewed_tool(review: Optional[Dict[str, Any]], name: str) -> bool:
    """Whether ``name`` is a tool a trusted server can run that its review never read.

    True only for a server the organization trusts to change (``TRUST_ALL``) and a name its review neither
    offers nor turned off: the one case where a call reaches a tool nobody reviewed. A server held to its
    review refuses such a call in its seat, and one that is not held has no review to compare with. Raises
    ``ValueError`` for a review that cannot be read.
    """
    if review is None:
        return False
    reviewed = Reviewed.from_config(review)
    return reviewed.trust == TRUST_ALL and name not in reviewed.offered and name not in reviewed.off


class ToolHold:
    """One instance's hold on its server: the review, and the offered tools its last listing held."""

    def __init__(self, reviewed: Reviewed) -> None:
        self.reviewed = reviewed
        self.held: Set[str] = set()
        # Each tool's schema shape as the server last listed it (names and shapes only).
        self.listed: Dict[str, Any] = {}

    @classmethod
    def of(cls, review: Optional[Dict[str, Any]]) -> Optional["ToolHold"]:
        """The hold a service's ``x-review`` asks for, or None when the server is not held."""
        return cls(Reviewed.from_config(review)) if review is not None else None

    def taking_over(self, earlier: Optional["ToolHold"]) -> "ToolHold":
        """This hold in place of ``earlier`` on a server that keeps running: it knows the server's last listing.

        A reviewed tool whose listed shape is not this review's stays held (a trusted server holds none), so a
        changed review needs no new listing to keep an unreviewed shape from being called.
        """
        if earlier is not None:
            self.listed = dict(earlier.listed)
            if self.reviewed.trust == TRUST_NONE:
                self.held = {name for name, reviewed in self.reviewed.offered.items()
                             if name in self.listed and self.listed[name] != reviewed.get("shape")}
        return self

    def call_refusal(self, name: Any) -> Optional[str]:
        """Why a ``tools/call`` for ``name`` does not reach the server, or None."""
        if not isinstance(name, str) or not name:
            return "tools/call names no tool"
        if self.reviewed.trust == TRUST_ALL:
            return f"the tool {name!r} is turned off for this organization" if name in self.reviewed.off else None
        if name not in self.reviewed.offered:
            return f"the tool {name!r} is not offered (not reviewed and turned on)"
        if name in self.held:
            return f"the tool {name!r} is held: its parameters changed since review, and an admin reviews it again"
        return None

    def hold_listing(self, result: Dict[str, Any], *, whole: bool) -> Dict[str, Any]:
        """A ``tools/list`` result held to the review: the offered tools that kept their shape, the changes in ``_meta``.

        A trusted server (``TRUST_ALL``) holds no tool for a changed shape and keeps every listed tool but the
        ones the review turned off.
        """
        tools = [t for t in result.get("tools") or [] if isinstance(t, dict)]
        changes = self.reviewed.changes(tools, whole=whole)
        shape_changed = set(changes.get("schema_changed", [])) if self.reviewed.trust == TRUST_NONE else set()
        names = {str(t.get("name")) for t in tools}
        shapes = {str(t.get("name")): schema_shape(t.get("inputSchema") or {}) for t in tools if t.get("name")}
        self.listed = shapes if whole else {**self.listed, **shapes}
        # A page holds what it lists; a tool another page lists keeps its state.
        self.held = (self.held - names) | shape_changed if not whole else shape_changed
        if self.reviewed.trust == TRUST_ALL:
            offered = [t for t in tools if t.get("name") and t.get("name") not in self.reviewed.off]
        else:
            offered = [t for t in tools if t.get("name") in self.reviewed.offered and t.get("name") not in self.held]
        meta = dict(result.get("_meta") or {}) if isinstance(result.get("_meta"), dict) else {}
        meta[CHANGES_META] = changes
        return {**result, "tools": offered, "_meta": meta}


def refused_call_answer(request_id: Any, refusal: str) -> Dict[str, Any]:
    """The JSON-RPC answer to a call the hold refused."""
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": REFUSED_CALL_CODE, "message": refusal}}


__all__ = ["CHANGES_META", "CHANGE_KINDS", "REFUSED_CALL_CODE", "Reviewed", "TRUST_ALL", "TRUST_NONE",
           "ToolHold", "listing_mismatch", "refused_call_answer", "review_digest", "review_for_installed",
           "reviewed_tools", "schema_shape", "tool_text_digest", "trust_for_installed", "turned_off",
           "unreviewed_tool", "view_under_review", "with_reviewed_text"]
