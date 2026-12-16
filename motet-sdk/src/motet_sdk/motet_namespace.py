"""
Motet SDK - Motet decorator namespace.

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-30

Description:
    Bundle authors use @motet.command and @motet.tool, event handlers with
    @motet.on, and the lifecycle hooks @motet.on_hibernate and @motet.on_wake.
    The decorators return the function unchanged and record what it declares,
    so a command, tool or handler is called directly in unit tests. A bundle process (``motet_sdk.process.host``) imports
    the bundle with its namespace active (``active_namespace``): each command is then
    registered under ``<namespace>.<name>`` (``fn.__command_type__``), each
    tool and each event handler under ``<namespace>.<name>``, and the host serves them
    from ``registered_commands`` / ``registered_tools`` /
    ``registered_handlers``. A tool's ``schema=`` model validates each call's
    parameters before the function runs (``checked_tool_params``; a
    mismatch raises ``ToolInputError`` naming the fields). The hooks are recorded for
    ``motet_sdk.testing.run_hibernate_wake_cycle`` and for the host.

    ``@motet.command(activity="Looking up orders")`` names the command's row
    in a client's activity view; the label is checked when the decorator
    runs (``motet_sdk.streams.activity_label_problem``) and travels in the
    command's descriptor. ``@motet.tool(..., presentation={"activity":
    "Looking up orders"})`` names a tool's row the same way, under the same
    rule; a tool without one shows its name.

    An event handler::

        @motet.on("core.tool_execution_completed", where={"tool_name": "mcp.github.*"},
                  batch=20, window_seconds=5, run_as="reviewer")
        def review(events: EventBatch[CommandCompleted], motet: MotetContext) -> None: ...

    takes the kinds it receives (globs within one namespace), ``where``
    (field conditions the platform evaluates before anything wakes),
    ``batch`` and ``window_seconds`` (up to ``batch`` events per call, or what
    arrived within the window), ``run_as`` (one of the manifest's ``run_as``
    principals; the bundle's own service principal by default) and
    ``concurrency`` (batches in flight at once, default 1). The event model
    is the ``T`` of the first parameter's ``EventBatch[T]`` annotation.
"""

from __future__ import annotations

import inspect
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional

from motet_sdk.streams import activity_label_problem


# The namespace of the bundle whose modules are being imported (the process host sets it).
_active_namespace: Optional[str] = None


@contextmanager
def active_namespace(namespace: Optional[str]) -> Iterator[None]:
    """Register what is declared while the block runs under ``namespace`` (``<namespace>.<name>``)."""
    global _active_namespace
    previous = _active_namespace
    _active_namespace = (namespace or "").strip() or None
    try:
        yield
    finally:
        _active_namespace = previous


def current_namespace() -> Optional[str]:
    return _active_namespace


@dataclass
class CommandSpec:
    """What ``@motet.command`` declared for one function."""

    name: str
    function: Callable[..., Any]
    data_class: Optional[type]
    description: str
    timeout_seconds: Optional[int]
    priority: Optional[int]
    streaming_enabled: bool
    stream_key: Optional[str]
    resumable: bool
    takes_context: bool
    activity: Optional[str] = None


class ToolInputError(ValueError):
    """A tool call's parameters do not match the tool's ``schema=`` model; the tool did not run."""


@dataclass
class ToolSpec:
    """What ``@motet.tool`` declared for one function."""

    name: str
    function: Callable[..., Any]
    description: str
    schema: Any
    category: str
    options: Dict[str, Any] = field(default_factory=dict)

    def checked_params(self, data: Any) -> Dict[str, Any]:
        """The parameters the function receives (``checked_tool_params`` with this tool's schema)."""
        return checked_tool_params(self.name, self.schema, data)


def checked_tool_params(name: str, schema: Any, data: Any) -> Dict[str, Any]:
    """A tool call's parameters, validated by ``schema`` when it is a pydantic model.

    The model's dump is returned (defaults filled in). A mismatch raises
    ``ToolInputError`` naming each field, and the tool must not run. Without
    a model the parameters pass as given. The bundle process host,
    ``LocalRuntime`` and the runtime's tool registry all call this.
    """
    params = dict(data or {}) if isinstance(data, dict) or data is None else data
    validate = getattr(schema, "model_validate", None)
    if not (isinstance(schema, type) and callable(validate)):
        return params if isinstance(params, dict) else {}
    try:
        return dict(validate(params).model_dump())
    except Exception as exc:
        errors = getattr(exc, "errors", None)
        if not callable(errors):
            raise
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err.get('loc') or ()) or '(input)'}: {err.get('msg')}" for err in errors()
        )
        raise ToolInputError(f"tool {name!r} input does not match {schema.__name__}: {problems}") from None


@dataclass
class HandlerSpec:
    """What ``@motet.on`` declared for one function."""

    name: str
    function: Callable[..., Any]
    kinds: List[str]
    where: Dict[str, Any]
    batch: int
    window_seconds: float
    run_as: Optional[str]
    concurrency: int
    event_model: Optional[type]

    @property
    def event_model_name(self) -> str:
        return getattr(self.event_model, "__name__", None) or "MotetEvent"

    def descriptor(self) -> Dict[str, Any]:
        """The handler as ``describe`` reports it and a catalog carries it."""
        return {"kind": "handler", "name": self.name, "kinds": list(self.kinds), "where": dict(self.where),
                "batch": self.batch, "window_seconds": self.window_seconds, "run_as": self.run_as or "",
                "concurrency": self.concurrency, "event_model": self.event_model_name}


_commands: Dict[str, CommandSpec] = {}
_tools: Dict[str, ToolSpec] = {}
_handlers: Dict[str, HandlerSpec] = {}


def _data_class_of(fn: Callable[..., Any]) -> Optional[type]:
    """The annotation of the function's first parameter, resolved; None when it has none."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return None
    params = list(sig.parameters.values())
    if not params:
        return None
    annotation = params[0].annotation
    if annotation is inspect.Parameter.empty:
        return None
    if isinstance(annotation, str):
        try:
            from typing import get_type_hints

            annotation = get_type_hints(fn, globalns=getattr(fn, "__globals__", None)).get(params[0].name, annotation)
        except (NameError, TypeError, AttributeError, SyntaxError):
            return None  # a name only the module's runtime resolves, or a malformed string annotation
    return annotation if isinstance(annotation, type) else None


def _takes_context(fn: Callable[..., Any]) -> bool:
    try:
        names = list(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        return False
    return len(names) >= 2 and names[1] in ("motet", "context", "motet_context")


def _first_line(text: Optional[str]) -> str:
    for line in (text or "").strip().splitlines():
        if line.strip():
            return line.strip()
    return ""


def _command_register(
    timeout_seconds: Optional[int] = None,
    priority: Optional[int] = None,
    streaming_enabled: bool = False,
    stream_key: Optional[str] = None,
    resumable: bool = False,
    description: Optional[str] = None,
    namespace: Optional[str] = None,
    activity: Optional[str] = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """
    @motet.command: declare a distributed command.

    Use this on command functions that take (data: YourData, motet: MotetContext).
    The function is returned unchanged, so unit tests call it directly or
    with MockMotetContext. In a bundle process the command is registered
    under ``<bundle>.<function name>`` and runs there when the seat calls it:
    a bundle's commands run on its own bundle seat (the bundle's own
    component), so the decorator takes no routing arguments. Work another
    worker does goes through a core tool or
    command (``motet.tools.execute("core.device_shell", ...)``).

    Args:
        timeout_seconds: Command timeout in seconds.
        priority: Execution priority.
        streaming_enabled: Enable streaming support.
        stream_key: The stream a streaming command writes to: ``"auto"`` for
            its own stream, a key (``{task_id}`` is filled in), or None for
            the task's stream. A caller's ``data.stream_key`` wins.
        resumable: Opt-in to journaled re-entry. The body may pass
            ``suspend=True`` to ``motet.do`` / ``motet.join`` / ``motet.apply``
            to release the worker slot while children run. The body must route
            side effects through child commands and keep composition-call
            order stable across re-entry.
        description: Optional help/discovery summary; defaults to the first
            line of the function docstring when omitted.
        namespace: Explicit namespace prefix for command type.
        activity: The command's row in a client's activity view while it
            runs ("Looking up orders"): plain text on one line, at most 80
            characters. The runtime writes the row when the command starts
            and ends; without a label the command shows no row.

    Returns:
        The function, unchanged.
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        prefix = namespace if namespace is not None else current_namespace()
        name = f"{prefix}.{fn.__name__}" if prefix else fn.__name__
        setattr(fn, "__command_type__", name)
        if activity is not None:
            problem = activity_label_problem(activity)
            if problem:
                raise ValueError(f"@motet.command(activity=...) on '{name}': the label {problem}")
        _commands[name] = CommandSpec(
            name=name,
            function=fn,
            data_class=_data_class_of(fn),
            description=(description or "").strip() or _first_line(getattr(fn, "__doc__", "")),
            timeout_seconds=timeout_seconds,
            priority=int(getattr(priority, "value", priority)) if priority is not None else None,
            streaming_enabled=bool(streaming_enabled),
            stream_key=stream_key,
            resumable=bool(resumable),
            takes_context=_takes_context(fn),
            activity=activity.strip() if activity is not None else None,
        )
        return fn

    return decorator


def _tool_register(
    description: str,
    name: Optional[str] = None,
    *,
    category: str = "general",
    schema: Optional[Any] = None,
    **kwargs: Any,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """@motet.tool: declare a bundle tool (``<bundle>.<name>``); the function is returned unchanged."""

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        bare = name if name is not None else fn.__name__
        prefix = current_namespace()
        qualified = f"{prefix}.{bare}" if prefix else bare
        options = dict(kwargs)
        presentation = options.get("presentation")
        if isinstance(presentation, dict) and "activity" in presentation:
            # The tool's row label in a client's activity view, held to the command label's rule.
            problem = activity_label_problem(presentation["activity"])
            if problem:
                raise ValueError(f"@motet.tool(presentation={{'activity': ...}}) on '{qualified}': the label {problem}")
            options["presentation"] = {**presentation, "activity": presentation["activity"].strip()}
        _tools[qualified] = ToolSpec(
            name=qualified,
            function=fn,
            description=str(description or ""),
            schema=schema,
            category=str(category or "general"),
            options=options,
        )
        return fn

    return decorator


def _event_model_of(fn: Callable[..., Any]) -> Optional[type]:
    """The ``T`` of the first parameter's ``EventBatch[T]`` annotation; None without one."""
    from typing import get_args, get_type_hints

    try:
        params = list(inspect.signature(fn).parameters.values())
    except (TypeError, ValueError):
        return None
    if not params:
        return None
    annotation = params[0].annotation
    if isinstance(annotation, str):
        try:
            annotation = get_type_hints(fn, globalns=getattr(fn, "__globals__", None)).get(params[0].name, annotation)
        except (NameError, TypeError, AttributeError, SyntaxError):
            pass  # left as the string; read as a catalog model's name below
    if isinstance(annotation, str):
        # Not resolvable here (a name imported inside a function): a catalog model by name.
        from motet_sdk import event_catalog

        inner = annotation.partition("[")[2].rstrip("]").strip().rsplit(".", 1)[-1]
        model = getattr(event_catalog, inner, None) if inner else None
        return model if isinstance(model, type) and issubclass(model, event_catalog.MotetEvent) else None
    args = get_args(annotation)
    return args[0] if args and isinstance(args[0], type) else None


def _handler_register(
    *kinds: str,
    where: Optional[Dict[str, Any]] = None,
    batch: int = 10,
    window_seconds: float = 0.0,
    run_as: Optional[str] = None,
    concurrency: int = 1,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """
    @motet.on: declare an event handler.

    The function takes ``(events: EventBatch[T], motet: MotetContext)``; the
    platform calls it with batches of the events it matches, as ``run_as``,
    at least once per event (key on ``event.event_id`` when an action must
    not repeat). Its return value is ignored. The function is returned
    unchanged, so unit tests call it directly, and ``LocalRuntime.emit``
    runs it with the platform's matching rules.

    Args:
        *kinds: The event kinds it receives, e.g. ``core.tool_execution_completed``
            or ``shop.order_*`` (globs within one namespace).
        where: Field conditions on the event's ``data`` (or ``provenance.<field>``):
            text equality, a glob, or a list of values.
        batch: The most events one call receives.
        window_seconds: How long the oldest waiting event waits for a fuller batch.
        run_as: The principal it runs as: the bundle's name (the default) or a name
            under ``<bundle>/`` listed in the manifest's ``run_as``.
        concurrency: How many of its batches may run at once.

    Returns:
        The function, unchanged.
    """
    wanted = [str(k).strip() for k in kinds if str(k or "").strip()]
    if not wanted:
        raise ValueError("@motet.on needs at least one event kind")
    if int(batch) < 1 or int(concurrency) < 1 or float(window_seconds) < 0:
        raise ValueError("@motet.on: batch and concurrency are at least 1, window_seconds at least 0")

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        prefix = current_namespace()
        name = f"{prefix}.{fn.__name__}" if prefix else fn.__name__
        spec = HandlerSpec(
            name=name, function=fn, kinds=wanted, where=dict(where or {}), batch=int(batch),
            window_seconds=float(window_seconds), run_as=(str(run_as).strip() or None) if run_as else None,
            concurrency=int(concurrency), event_model=_event_model_of(fn),
        )
        _handlers[name] = spec
        setattr(fn, "__motet_handler__", spec)
        return fn

    return decorator


def registered_handlers() -> Dict[str, HandlerSpec]:
    """The event handlers declared so far, by registered name (a copy)."""
    return dict(_handlers)


def registered_commands() -> Dict[str, CommandSpec]:
    """The commands declared so far, by registered name (a copy)."""
    return dict(_commands)


def registered_tools() -> Dict[str, ToolSpec]:
    """The tools declared so far, by registered name (a copy)."""
    return dict(_tools)


def clear_registrations(namespace: Optional[str] = None) -> None:
    """Forget declared commands, tools and event handlers (all, or those under one namespace)."""
    if namespace is None:
        _commands.clear()
        _tools.clear()
        _handlers.clear()
        return
    prefix = f"{namespace}."
    for key in [k for k in _commands if k.startswith(prefix)]:
        del _commands[key]
    for key in [k for k in _tools if k.startswith(prefix)]:
        del _tools[key]
    for key in [k for k in _handlers if k.startswith(prefix)]:
        del _handlers[key]


# Hooks recorded by the SDK decorators, by kind, in registration order.
_recorded_hooks: Dict[str, List[Callable[[], Any]]] = {"on_hibernate": [], "on_wake": []}


def _hook_recorder(kind: str) -> Callable[..., Any]:
    """@motet.on_hibernate / @motet.on_wake: record the function, return it unchanged.

    The runtime calls ``on_hibernate`` hooks before a worker's process state
    stops being live (a seat quiescing for a snapshot, worker shutdown) and
    ``on_wake`` hooks before it takes work again (startup bundle load, resume
    from a snapshot). Hooks take no arguments. Both ``@motet.on_wake`` and
    ``@motet.on_wake()`` work.
    """

    def decorate(fn: Optional[Callable[[], Any]] = None) -> Any:
        def record(f: Callable[[], Any]) -> Callable[[], Any]:
            _recorded_hooks[kind].append(f)
            return f

        return record if fn is None else record(fn)

    decorate.__name__ = kind
    return decorate


def recorded_lifecycle_hooks() -> Dict[str, List[Callable[[], Any]]]:
    """The hooks the SDK decorators recorded, by kind (a copy)."""
    return {kind: list(fns) for kind, fns in _recorded_hooks.items()}


def clear_lifecycle_hooks() -> None:
    """Forget the recorded hooks (between tests)."""
    for fns in _recorded_hooks.values():
        fns.clear()


class _MotetNamespace:
    """
    Namespace for Motet decorators: @motet.command, @motet.tool, @motet.on, @motet.on_hibernate, @motet.on_wake.
    Set on the instance so @motet.command(...) does not bind self as first argument.
    """

    command: Any
    tool: Any
    on: Any
    on_hibernate: Any
    on_wake: Any


motet = _MotetNamespace()
motet.command = _command_register
motet.tool = _tool_register
motet.on = _handler_register
motet.on_hibernate = _hook_recorder("on_hibernate")
motet.on_wake = _hook_recorder("on_wake")
