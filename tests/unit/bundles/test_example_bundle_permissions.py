"""
Motet - Example bundles reach only what their manifests and the permission rules allow

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    A static lint over every bundle in ``motet-sdk/examples/bundles/``. It
    parses (never imports) the bundle's code, ``commands/``, ``tools/`` and
    ``handlers/``, and finds each call that reaches the runtime through
    ``MotetContext``: ``<ctx>.<helper>.<method>(...)`` for the helpers a
    bundle process sends as upcalls (``tools.execute``, ``commands.run``,
    ``agents.turn``, ``models.infer``, ``schedules.cancel``,
    ``vault.get_api_key``, ``memory.store``, ...), ``commands.get`` with a
    command name, and ``publish_event`` / ``observe_events``. Each call is
    judged against the bundle's manifest with ``motet_sdk.permissions`` on
    both paths a bundle runs on: ``upcall_refusal`` (the check a hosted
    bundle's seat makes of the upcall) and ``command_refusal`` of the
    command the runtime's helper sends for it when the bundle runs
    in-process (``IN_PROCESS_COMMANDS``, held to the runtime's helpers by a
    test here); ``command_refusal`` alone for a name passed to
    ``commands.get``. A refusal fails with the bundle, file, line and path,
    so a change to the permission rules fails here before it breaks an
    example in a tenant.

    It also fails when a manifest's ``permissions.tools`` names a tool that
    bundle code never runs (``BUNDLE_REFUSED_TOOLS``): the declaration
    grants nothing.

Dependencies:
    - ast: reads the bundle code without running it
    - yaml: the bundle manifests
    - motet_sdk.permissions: parse_permissions, upcall_refusal,
      command_refusal, bundle_refused_tool (the rules a seat applies),
      SCHEDULE_UPCALL_COMMANDS (the schedule requests both paths judge)
    - motet.core.commands.context.helpers: the runtime's helpers, whose
      commands ``IN_PROCESS_COMMANDS`` must name

Usage:
    pytest tests/unit/bundles/test_example_bundle_permissions.py -q

Notes:
    - Agents' tool lists and workflow steps run as runtime code and are not
      checked here; only the bundle's Python is.
    - Arguments are read from literals and module-level string constants. A
      name the lint cannot read (a variable, an f-string) is unknown; a
      refusal that turns on an unknown name is not a failure, since the lint
      cannot know the name. A refusal of a level area (``models: infer``,
      ``schedules: manage``) does not depend on names and always fails.
    - ``<ctx>.conversation_id`` passed as a conversation id is read as the
      running conversation (the bundle's own).
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
import yaml

from motet_sdk.permissions import (
    SCHEDULE_UPCALL_COMMANDS,
    Permissions,
    bundle_refused_tool,
    command_refusal,
    parse_permissions,
    upcall_refusal,
)

ROOT = Path(__file__).resolve().parents[3]
EXAMPLES = ROOT / "motet-sdk" / "examples" / "bundles"
CODE_DIRS = ("commands", "tools", "handlers")

# A value the lint cannot read statically, and the running conversation.
UNKNOWN = "<unknown>"
OWN_CONVERSATION = "<own-conversation>"

# ``<ctx>.<helper>.<method>`` → (upcall method, the upcall's names for the positional arguments, keyword aliases).
# Read from motet_sdk.process.remote_context: what each helper sends over the bundle process session.
_SCHEDULE_CHANGE = ["schedule_id"]
HELPER_UPCALLS: Dict[Tuple[str, str], Tuple[str, List[str], Dict[str, str]]] = {
    ("memory", "store"): ("memory.store", ["text"], {}),
    ("memory", "recall"): ("memory.recall", ["query", "limit"], {}),
    ("memory", "forget"): ("memory.forget", ["memory_ids"], {}),
    ("tools", "execute"): ("tools.execute", ["name", "params"], {}),
    ("agents", "turn"): ("agents.turn", ["agent_id", "messages"], {}),
    ("models", "infer"): ("models.infer", ["provider", "model_name", "messages"], {}),
    ("models", "stream"): ("models.stream", ["provider", "model_name", "messages"], {}),
    ("workflows", "run"): ("workflows.run", ["workflow_id", "context"], {}),
    ("workflows", "start"): ("workflows.start", ["workflow_id", "context"], {}),
    ("schedules", "create"): ("schedules.create",
                              ["target_command_type", "target_command_data", "schedule_type"], {}),
    ("schedules", "suspend"): ("schedules.suspend", _SCHEDULE_CHANGE, {}),
    ("schedules", "resume"): ("schedules.resume", _SCHEDULE_CHANGE, {}),
    ("schedules", "cancel"): ("schedules.cancel", _SCHEDULE_CHANGE, {}),
    ("schedules", "delete"): ("schedules.delete", _SCHEDULE_CHANGE, {}),
    ("commands", "run"): ("commands.run", ["command_type", "data"], {}),
    ("conversations", "list"): ("conversations.list", [], {}),
    ("conversations", "get"): ("conversations.get", ["conversation_id"], {}),
    ("conversations", "clear"): ("conversations.clear", ["conversation_id"], {}),
    ("conversations", "register"): ("conversations.register", ["conversation_id"], {}),
    ("conversations", "rename"): ("conversations.rename", ["conversation_id", "title"], {}),
    ("conversations", "search"): ("conversations.search", ["query"], {}),
    ("vault", "get_shared_credential"): ("vault.get_shared_credential", ["credential_key"],
                                         {"name": "credential_key"}),
    ("vault", "get_api_key"): ("vault.get_api_key", ["service_name"], {}),
    ("vault", "get_bearer_token"): ("vault.get_bearer_token", ["service_name"], {}),
    ("lockbox", "use"): ("lockbox.use", ["entry"], {}),
    ("events", "publish"): ("events.publish", ["event"], {}),
    **{("artifact_store", m): (f"artifacts.{m}", [], {})
       for m in ("put", "get", "get_range", "get_metadata", "update_metadata", "list", "delete", "find_derived")},
}
# The command the runtime's helper sends for an upcall when the bundle's code runs in-process
# (motet/core/commands/context/helpers.py); ``commands.run`` sends the command it names.
IN_PROCESS_COMMANDS: Dict[str, str] = {
    **SCHEDULE_UPCALL_COMMANDS,
    "agents.turn": "core.agent_turn",
    "models.infer": "core.model_inference",
    "models.stream": "core.model_stream",
    "workflows.run": "core.workflow_execution",
    "memory.store": "core.memory_store",
    "memory.recall": "core.memory_recall",
    "memory.forget": "core.memory_forget",
    "conversations.list": "core.conversations_list",
    "conversations.get": "core.conversation_get",
    "conversations.clear": "core.conversation_clear",
    "conversations.register": "core.conversation_register",
    "conversations.rename": "core.conversation_rename",
}
# Methods on the context itself.
CONTEXT_UPCALLS: Dict[str, Tuple[str, List[str], Dict[str, str]]] = {
    "publish_event": ("events.publish", ["event"], {}),
    "observe_events": ("events.observe", ["event_types"], {}),
}


@dataclass(frozen=True)
class Reach:
    """One call in a bundle's code that reaches the runtime."""

    file: str
    line: int
    method: str  # the upcall method, or "commands.get"
    params: Dict[str, Any]
    source: str


@dataclass(frozen=True)
class Bundle:
    name: str
    path: Path
    manifest: Dict[str, Any]


def _example_bundles() -> List[Bundle]:
    bundles = []
    for manifest_path in sorted(EXAMPLES.glob("*/manifest.yaml")):
        manifest = yaml.safe_load(manifest_path.read_text()) or {}
        bundles.append(Bundle(name=str(manifest.get("name") or manifest_path.parent.name),
                              path=manifest_path.parent, manifest=manifest))
    return bundles


def _code_files(bundle_dir: Path) -> Iterator[Path]:
    for section in CODE_DIRS:
        yield from sorted((bundle_dir / section).rglob("*.py"))


def _module_constants(tree: ast.Module) -> Dict[str, Any]:
    """Module-level ``NAME = "literal"`` assignments, so a tool name held in a constant is still read."""
    consts: Dict[str, Any] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                consts[stmt.targets[0].id] = stmt.value.value
    return consts


def _value(node: Optional[ast.AST], consts: Dict[str, Any]) -> Any:
    """What the lint can read of an argument; ``UNKNOWN`` where it cannot."""
    if node is None:
        return UNKNOWN
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name) and node.id in consts:
        return consts[node.id]
    if isinstance(node, ast.Attribute) and node.attr == "conversation_id":
        return OWN_CONVERSATION
    if isinstance(node, ast.Dict):
        out: Dict[str, Any] = {}
        for key, val in zip(node.keys, node.values):
            k = _value(key, consts) if key is not None else None
            if isinstance(k, str) and k != UNKNOWN:
                out[k] = _value(val, consts)
        return out
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return [_value(el, consts) for el in node.elts]
    return UNKNOWN


def _helper_of(func: ast.Attribute) -> Optional[str]:
    """``ctx.tools.execute`` → ``tools``; ``tools.execute`` (a helper held in a local) → ``tools``."""
    base = func.value
    if isinstance(base, ast.Attribute):
        return base.attr
    if isinstance(base, ast.Name):
        return base.id
    return None


def _params(call: ast.Call, positional: List[str], aliases: Dict[str, str], consts: Dict[str, Any]) -> Dict[str, Any]:
    params: Dict[str, Any] = {name: UNKNOWN for name in positional}
    for name, arg in zip(positional, call.args):
        params[name] = UNKNOWN if isinstance(arg, ast.Starred) else _value(arg, consts)
    for kw in call.keywords:
        if kw.arg is not None:
            params[aliases.get(kw.arg, kw.arg)] = _value(kw.value, consts)
    return params


def find_reaches(source: str, file: str) -> List[Reach]:
    """Every call in ``source`` that reaches the runtime through a MotetContext helper."""
    tree = ast.parse(source, filename=file)
    consts = _module_constants(tree)
    lines = source.splitlines()
    reaches: List[Reach] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        method = node.func.attr
        helper = _helper_of(node.func)
        text = lines[node.lineno - 1].strip() if node.lineno <= len(lines) else ""
        if helper == "commands" and method == "get":
            params = _params(node, ["command_type"], {}, consts)
            reaches.append(Reach(file, node.lineno, "commands.get", params, text))
            continue
        spec = HELPER_UPCALLS.get((helper or "", method)) or CONTEXT_UPCALLS.get(method)
        if spec is None:
            continue
        upcall, positional, aliases = spec
        reaches.append(Reach(file, node.lineno, upcall, _params(node, positional, aliases, consts), text))
    return reaches


def _in_process_command(reach: Reach) -> Optional[str]:
    if reach.method == "commands.run":
        return str(reach.params.get("command_type") or "")
    return IN_PROCESS_COMMANDS.get(reach.method)


def _refusals(bundle: str, reach: Reach, permissions: Permissions) -> List[str]:
    """Why each path refuses the call: the upcall a hosted bundle sends, and the command an in-process one sends."""
    if reach.method == "commands.get":
        reason = command_refusal(bundle, str(reach.params.get("command_type") or ""), None,
                                 permissions=permissions, conversation_id=OWN_CONVERSATION)
        return [reason] if reason else []
    reasons: List[str] = []
    refused = upcall_refusal(bundle, reach.method, reach.params, permissions=permissions,
                             conversation_id=OWN_CONVERSATION)
    if refused:
        reasons.append(f"upcall: {refused[1]}")
    command = _in_process_command(reach)
    if command:
        reason = command_refusal(bundle, command, reach.params, permissions=permissions,
                                 conversation_id=OWN_CONVERSATION)
        if reason:
            reasons.append(f"in-process {command}: {reason}")
    return reasons


def lint_bundle(bundle: str, manifest: Dict[str, Any], files: Dict[str, str]) -> Tuple[List[str], List[str]]:
    """(failures, unknown): refusals as ``file:line: ...``, and refusals that turn on a name the lint cannot read."""
    permissions, problems = parse_permissions(manifest)
    failures = [f"manifest.yaml: {problem}" for problem in problems]
    for declared in permissions.tools:
        refused = bundle_refused_tool(bundle, declared)
        if refused:
            failures.append(f"manifest.yaml: permissions.tools names {declared!r}, which grants nothing: {refused[1]}")
    unknown: List[str] = []
    for file, source in sorted(files.items()):
        for reach in find_reaches(source, file):
            for reason in _refusals(bundle, reach, permissions):
                line = f"{file}:{reach.line}: {reach.method} ({reach.source}): {reason}"
                (unknown if UNKNOWN in reason else failures).append(line)
    return failures, unknown


def _bundle_files(bundle: Bundle) -> Dict[str, str]:
    return {str(path.relative_to(bundle.path)): path.read_text() for path in _code_files(bundle.path)}


BUNDLES = _example_bundles()


def test_examples_are_found():
    names = {b.name for b in BUNDLES}
    assert {"background-thinker-tools", "app-builder-tools", "hello-world"} <= names


@pytest.mark.parametrize("bundle", BUNDLES, ids=[b.name for b in BUNDLES])
def test_example_bundle_code_reaches_only_what_it_may(bundle: Bundle):
    failures, _ = lint_bundle(bundle.name, bundle.manifest, _bundle_files(bundle))
    assert not failures, f"{bundle.name} would be refused on a seat:\n" + "\n".join(
        f"  {bundle.name}/{f}" for f in failures
    )


def test_the_lint_reads_the_schedule_changes_background_thinker_makes():
    bundle = next(b for b in BUNDLES if b.name == "background-thinker-tools")
    methods = {r.method for path, src in _bundle_files(bundle).items() for r in find_reaches(src, path)}
    assert {"schedules.create", "schedules.cancel", "schedules.suspend", "schedules.resume", "models.infer"} <= methods


# --- the lint itself ---------------------------------------------------------

_REFUSED_SOURCE = '''
from motet_sdk import get_motet_context

MANAGE = "core.manage_schedule"


def stop(motet, sid):
    motet.tools.execute(MANAGE, {"schedule_id": sid, "action": "cancel"})


def search(motet, query):
    tools = motet.tools
    return tools.execute("core.conversation_search", {"query": query})


def think(prompt):
    return get_motet_context().models.infer("openai", "gpt-4o-mini", [prompt])


def hand(motet, agent):
    return motet.tools.execute("core.handoff", {"agent_id": agent, "message": "hi"})


def turn(motet):
    return motet.commands.get("core.agent_turn")


def own(motet):
    motet.tools.execute("shop.lookup", {})
    motet.conversations.get(motet.conversation_id)
    motet.state.set("k", 1)
'''


def test_the_lint_reports_refusals_with_file_and_line():
    manifest = {"name": "shop", "namespace": "shop", "permissions": {"tools": ["core.conversation_search", "core.handoff",
                                                          "core.schedule_command"]}}

    failures, unknown = lint_bundle("shop", manifest, {"commands/shop.py": _REFUSED_SOURCE})

    joined = "\n".join(failures)
    assert "manifest.yaml: permissions.tools names 'core.schedule_command'" in joined
    assert "commands/shop.py:8: tools.execute" in joined and "core.manage_schedule" in joined
    assert "commands/shop.py:13: tools.execute" in joined and "conversations read" in joined
    # A helper is refused on both paths: its upcall, and the command it sends in-process.
    assert "commands/shop.py:17: models.infer" in joined and "in-process core.model_inference" in joined
    assert "commands/shop.py:25: commands.get" in joined and "core.default" in joined
    # The running conversation is the bundle's own, which still needs ``conversations: own``.
    assert "commands/shop.py:30: conversations.get" in joined and "read of its own" in joined
    assert "in-process core.conversation_get" in joined
    assert len(failures) == 8, joined
    # The handoff's agent is a variable: the refusal turns on a name the lint cannot read.
    assert len(unknown) == 1 and "commands/shop.py:21:" in unknown[0]


def test_the_lint_passes_a_bundle_that_declares_what_it_reaches():
    manifest = {"name": "shop", "namespace": "shop", "permissions": {"tools": ["core.conversation_search", "core.handoff"],
                                                "agents": ["*"], "conversations": "read", "models": "infer",
                                                "schedules": "manage"}}
    source = _REFUSED_SOURCE.replace(
        'motet.tools.execute(MANAGE, {"schedule_id": sid, "action": "cancel"})', "motet.schedules.cancel(sid)"
    )

    failures, unknown = lint_bundle("shop", manifest, {"commands/shop.py": source})

    assert failures == [] and unknown == []


def test_a_schedule_change_is_judged_on_both_paths():
    reach = Reach("commands/stop.py", 3, "schedules.cancel", {"schedule_id": "s-1"}, "motet.schedules.cancel(sid)")
    refused = _refusals("shop", reach, parse_permissions({"name": "shop", "namespace": "shop"})[0])
    assert [r.split(":")[0] for r in refused] == ["upcall", "in-process core.schedule_change"]
    assert all("schedules manage" in r for r in refused)
    assert _refusals("shop", reach, parse_permissions({"permissions": {"schedules": "manage"}})[0]) == []
    listing = Reach("commands/stop.py", 4, "schedules.list", {}, "motet.schedules.list()")
    assert _refusals("shop", listing, parse_permissions({"name": "shop", "namespace": "shop"})[0]) == []


# --- the in-process table is what the runtime's helpers send ----------------

def _sent_by(helper_call: Any) -> str:
    """The command type the runtime helper hands to ``motet.do`` (in-process), recorded instead of run."""
    from types import SimpleNamespace

    from motet.core.commands.context import helpers as runtime

    sent: List[str] = []

    def do(command: Any, data: Any = None, **_kw: Any) -> Any:
        # A command instance (the schedule requests), or a decorated command function.
        kind = command.get_command_type() if hasattr(command, "get_command_type") else command.__command_type__
        sent.append(kind)
        return {"schedules": [], "items": [], "messages": []}

    ctx = SimpleNamespace(task_id="t-1", conversation_id="c-1", tenant_id="acme", principal_id="u-1",
                          project_id="", bundle_id="shop", do=do, _worker_context={})
    try:
        helper_call(runtime, ctx)
    except Exception:
        pass  # a stub answer the helper cannot unpack; what it sent is recorded first
    assert sent, "the helper sent nothing"
    return sent[0]


@pytest.mark.parametrize("upcall,call", [
    ("schedules.create", lambda r, c: r.MotetSchedulesHelper(c).create("shop.tick", {}, "recurring",
                                                                       interval_seconds=60)),
    ("schedules.suspend", lambda r, c: r.MotetSchedulesHelper(c).suspend("s-1")),
    ("schedules.resume", lambda r, c: r.MotetSchedulesHelper(c).resume("s-1")),
    ("schedules.cancel", lambda r, c: r.MotetSchedulesHelper(c).cancel("s-1")),
    ("schedules.delete", lambda r, c: r.MotetSchedulesHelper(c).delete("s-1")),
    ("schedules.list", lambda r, c: r.MotetSchedulesHelper(c).list()),
    ("schedules.get", lambda r, c: r.MotetSchedulesHelper(c).get("s-1")),
    ("agents.turn", lambda r, c: r.MotetAgentsHelper(c).turn("core.default", [])),
    ("models.infer", lambda r, c: r.MotetModelsHelper(c).infer("openai", "gpt-4o-mini", [])),
    ("models.stream", lambda r, c: r.MotetModelsHelper(c).stream("openai", "gpt-4o-mini", [])),
    ("workflows.run", lambda r, c: r.MotetWorkflowsHelper(c).run("research", {})),
    ("conversations.get", lambda r, c: r.MotetConversationsHelper(c).get("c-1")),
    ("conversations.clear", lambda r, c: r.MotetConversationsHelper(c).clear("c-1")),
    ("conversations.rename", lambda r, c: r.MotetConversationsHelper(c).rename("c-1", "t")),
])
def test_the_in_process_table_names_what_the_runtime_helpers_send(upcall: str, call: Any):
    assert _sent_by(call) == IN_PROCESS_COMMANDS[upcall]
