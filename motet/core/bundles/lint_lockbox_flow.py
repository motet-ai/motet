"""
Motet - Lint: a person's Lockbox entry that flows to a result, an event or a log line

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    A tools bundle's code receives a person's Lockbox entry with
    ``motet.lockbox.use(entry)``: a ``LockboxEntry`` whose ``value`` is the
    person's token. The value is for the service's own hosts. It must not
    reach what the agent, the person or a log reader sees: a command's or
    tool's result, an event, a log line. The bundle seat replaces every
    exact copy of a value it served with ``***`` in whatever the process
    sends back, and that is the guard. This rule is the publish-time
    flag for the mistake it would catch, so the author fixes the code.

    ``lockbox_flow_findings`` reads one Python file's syntax tree, one
    function at a time, and reports each place where the entry, or its
    ``value``, reaches:

    - the function's ``return`` or ``yield``, or an exception it raises,
      when the function is a command or a tool (the caller says which),
      and ``motet.add_warning``;
    - an event: ``motet.publish_event``, ``motet.event_bus.publish``,
      ``stream_event``, ``stream_token``, ``tool_output``;
    - a log line: a method such as ``info`` or ``error`` on a logger
      (``logger``, ``self._logger``, ``log``, ``logging``, a name ending
      in ``_log``), or ``print``.

    Within one function a name holds the entry when it is assigned the
    result of ``use`` (on ``X.lockbox`` or on a name assigned
    ``X.lockbox``), and holds the value when it is assigned an
    expression that keeps the value whole: ``entry.value``, an f-string
    or ``+`` / ``%`` with it, ``str()``, ``repr()``, ``bytes()``, a
    string method on it (``strip``, ``encode``, ``format``, ...), a dict,
    list, tuple or set that holds it, a subscript of one. Any other call
    takes the value and gives back something else (the service's answer),
    so its result holds nothing. The entry's other fields (``account``,
    ``expires_at``, ``hosts``) are not secret and are not followed.

Dependencies:
    - ast: the file's syntax tree, parsed by the caller

Usage:
    from motet.core.bundles.lint_lockbox_flow import lockbox_flow_findings

    for line, message in lockbox_flow_findings(tree, result_kind=lambda fn: "tool" if is_tool(fn) else ""):
        ...  # bundle_lint reports each as a warning

Notes:
    - Honest about its reach: it follows names inside one function, in
      any order (an assignment anywhere in the function counts). It does
      not follow a value into another function, an attribute
      (``self.token``), a global, a closure or a loop variable, nor one
      that is encoded (base64, hashing) or split. Those are bound by the
      hosts the seat enforces and by the seat's replacement of exact
      copies.
    - Findings are warnings: a flagged line is almost always a mistake,
      and a version still publishes with it.
"""

from __future__ import annotations

import ast
from typing import Callable, Dict, Iterator, List, Optional, Set, Tuple, Union

_Function = Union[ast.FunctionDef, ast.AsyncFunctionDef]

#: What a name or an expression holds: the entry ``use`` returned, or its value.
ENTRY = "entry"
VALUE = "value"

#: Where a held entry or value was found.
SINK_RESULT = "result"
SINK_ERROR = "error"
SINK_WARNING = "warning"
SINK_EVENT = "event"
SINK_LOG = "log"

# Calls that give back the value they are given, whole.
_KEEPING_BUILTINS = frozenset({"str", "repr", "bytes", "format", "dict", "list", "tuple", "set", "vars", "asdict"})
_KEEPING_METHODS = frozenset({
    "strip", "lstrip", "rstrip", "encode", "decode", "lower", "upper", "replace", "format", "format_map", "join",
    "removeprefix", "removesuffix", "zfill", "center", "ljust", "rjust", "copy", "items", "values", "asdict",
})
_LOG_METHODS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log", "msg"})
_EVENT_METHODS = frozenset({"publish_event", "stream_event", "stream_token", "tool_output"})
_EVENT_BUSES = frozenset({"event_bus", "events"})

_WHERE = {
    SINK_RESULT: "this {kind}'s result",
    SINK_ERROR: "an error this {kind} raises",
    SINK_WARNING: "a warning on this {kind}'s result",
    SINK_EVENT: "an event",
    SINK_LOG: "a log line",
}
_ADVICE = {
    SINK_RESULT: "Return what the service answered, never the entry or its value.",
    SINK_ERROR: "Say what failed, never the entry or its value.",
    SINK_WARNING: "Say what failed, never the entry or its value.",
    SINK_EVENT: "Publish what the service answered, never the entry or its value.",
    SINK_LOG: "Log the entry's id or its account, never the entry or its value.",
}


def _own_nodes(function: _Function) -> Iterator[ast.AST]:
    """Every node of ``function``'s body, without the bodies of the functions, lambdas and classes inside it."""
    stack: List[ast.AST] = list(function.body)
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        stack.extend(ast.iter_child_nodes(node))


class _Held:
    """What each name in one function holds (``ENTRY`` or ``VALUE``), and the names bound to ``X.lockbox``."""

    def __init__(self) -> None:
        self.names: Dict[str, str] = {}
        self.helpers: Set[str] = set()

    def _is_use(self, call: ast.Call) -> bool:
        func = call.func
        if not isinstance(func, ast.Attribute) or func.attr != "use":
            return False
        base = func.value
        return ((isinstance(base, ast.Attribute) and base.attr == "lockbox")
                or (isinstance(base, ast.Name) and base.id in self.helpers))

    def of(self, node: Optional[ast.AST]) -> Optional[str]:
        """``ENTRY`` or ``VALUE`` when ``node`` holds the entry or its value, else None."""
        if node is None:
            return None
        if isinstance(node, ast.Name):
            return self.names.get(node.id)
        if isinstance(node, ast.Call):
            return self._call(node)
        if isinstance(node, ast.Attribute):
            # The entry's value, or all of it; its account, expiry and hosts are not secret.
            return VALUE if node.attr in ("value", "__dict__") and self.of(node.value) == ENTRY else None
        if isinstance(node, (ast.Await, ast.FormattedValue, ast.Starred, ast.NamedExpr, ast.Subscript)):
            return VALUE if self.of(node.value) else None
        if isinstance(node, ast.JoinedStr):
            return VALUE if any(self.of(part) for part in node.values) else None
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
            return VALUE if self.of(node.left) or self.of(node.right) else None
        if isinstance(node, ast.IfExp):
            return self.of(node.body) or self.of(node.orelse)
        if isinstance(node, ast.BoolOp):
            return next((found for found in map(self.of, node.values) if found), None)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return VALUE if any(self.of(e) for e in node.elts) else None
        if isinstance(node, ast.Dict):
            return VALUE if any(self.of(part) for part in [*node.keys, *node.values] if part is not None) else None
        return None

    def _call(self, call: ast.Call) -> Optional[str]:
        if self._is_use(call):
            return ENTRY
        args = [*call.args, *(kw.value for kw in call.keywords)]
        func = call.func
        if isinstance(func, ast.Name) and func.id in _KEEPING_BUILTINS:
            return VALUE if any(self.of(a) for a in args) else None
        if isinstance(func, ast.Attribute) and func.attr in _KEEPING_METHODS:
            if self.of(func.value):
                return VALUE
            # "{}".format(token), ", ".join([token]), dataclasses.asdict(entry)
            return VALUE if any(self.of(a) for a in args) else None
        return None

    def bind(self, target: ast.AST, value: Optional[ast.AST], held: Optional[str]) -> bool:
        """Record what ``target`` holds after ``target = value``; True when that changed what is known."""
        if isinstance(target, ast.Name):
            if isinstance(value, ast.Attribute) and value.attr == "lockbox" and target.id not in self.helpers:
                self.helpers.add(target.id)
                return True
            if held and self.names.get(target.id) != held and self.names.get(target.id) != ENTRY:
                self.names[target.id] = held
                return True
            return False
        if isinstance(target, (ast.Tuple, ast.List)):
            if isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(target.elts):
                return any([self.bind(t, v, self.of(v)) for t, v in zip(target.elts, value.elts)])
            return any([self.bind(t, None, VALUE if held else None) for t in target.elts])
        if isinstance(target, ast.Starred):
            return self.bind(target.value, None, VALUE if held else None)
        return False  # an attribute or a subscript: not followed


def _learn(function: _Function) -> _Held:
    """What every name in ``function`` holds, once no assignment teaches anything new."""
    held = _Held()
    assignments: List[Tuple[List[ast.AST], Optional[ast.AST], bool]] = []
    for node in _own_nodes(function):
        if isinstance(node, ast.Assign):
            assignments.append((list(node.targets), node.value, False))
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            assignments.append(([node.target], node.value, False))
        elif isinstance(node, ast.AugAssign):
            assignments.append(([node.target], node.value, True))
        elif isinstance(node, ast.NamedExpr):
            assignments.append(([node.target], node.value, False))
    changed = True
    while changed:
        changed = False
        for targets, value, augmented in assignments:
            found = held.of(value)
            if augmented and found:
                found = VALUE
            for target in targets:
                changed = held.bind(target, value, found) or changed
    return held


def _receiver_name(node: ast.AST) -> str:
    """The last name of a call's receiver: ``logger`` for ``self.logger.info``, ``logging`` for ``logging.info``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return _receiver_name(node.func)
    return ""


def _call_sink(call: ast.Call) -> Optional[str]:
    func = call.func
    if isinstance(func, ast.Name):
        return SINK_LOG if func.id == "print" else None
    if not isinstance(func, ast.Attribute):
        return None
    if func.attr in _EVENT_METHODS:
        return SINK_EVENT
    if func.attr == "publish" and _receiver_name(func.value) in _EVENT_BUSES:
        return SINK_EVENT
    if func.attr == "add_warning":
        return SINK_WARNING
    if func.attr in _LOG_METHODS and _is_logger(_receiver_name(func.value)):
        return SINK_LOG
    return None


def _is_logger(name: str) -> bool:
    """Whether a receiver's name reads as a logger: ``logger``, ``self._logger``, ``log``, ``logging``, ``audit_log``."""
    lowered = name.lower()
    return lowered in ("log", "logging", "structlog") or lowered.endswith("logger") or lowered.endswith("_log")


def _function_findings(function: _Function, result_kind: str) -> List[Tuple[int, str]]:
    """The findings in one function; ``result_kind`` is "command" or "tool" for one whose ``return``, ``yield``
    and ``raise`` reach a caller, and "" for any other."""
    held = _learn(function)
    if not held.names and not any(isinstance(n, ast.Call) and held.of(n) == ENTRY for n in _own_nodes(function)):
        return []
    found: Dict[Tuple[int, str], str] = {}
    for node in _own_nodes(function):
        sink: Optional[str] = None
        if isinstance(node, (ast.Return, ast.Yield, ast.YieldFrom)):
            sink = SINK_RESULT if result_kind and held.of(node.value) else None
        elif isinstance(node, ast.Raise):
            # An exception carries what it was made with: RuntimeError(f"... {token}").
            made = [*node.exc.args, *(kw.value for kw in node.exc.keywords)] if isinstance(node.exc, ast.Call) else []
            sink = SINK_ERROR if result_kind and (held.of(node.exc) or any(map(held.of, made))) else None
        elif isinstance(node, ast.Call):
            where = _call_sink(node)
            if where and any(held.of(a) for a in [*node.args, *(kw.value for kw in node.keywords)]):
                sink = where
        if sink is None:
            continue
        line = getattr(node, "lineno", function.lineno)
        found.setdefault((line, sink), (
            f"A person's Lockbox entry from motet.lockbox.use reaches "
            f"{_WHERE[sink].format(kind=result_kind or 'function')} in '{function.name}'. {_ADVICE[sink]} The seat "
            "replaces an exact copy of a value it served with ***; it cannot catch one that is encoded or split."))
    return sorted((line, message) for (line, _sink), message in found.items())


def lockbox_flow_findings(tree: ast.AST, *, result_kind: Callable[[_Function], str]) -> List[Tuple[int, str]]:
    """``(line, message)`` for each place in ``tree`` where an entry from ``motet.lockbox.use``, or its value,
    reaches a result, an error, a warning, an event or a log line. ``result_kind`` says of each function whether
    its ``return``, ``yield`` and ``raise`` reach a caller: "command" or "tool", else ""."""
    findings: List[Tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            findings.extend(_function_findings(node, result_kind(node)))
    return sorted(findings)


__all__ = ["ENTRY", "VALUE", "lockbox_flow_findings"]
