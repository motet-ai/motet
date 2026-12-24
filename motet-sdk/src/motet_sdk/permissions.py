"""
Motet SDK - Bundle permission policy

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-22

Description:
    The one policy for what a bundle's code may reach through
    ``MotetContext``: the ``permissions`` block of its ``manifest.yaml``
    parsed, and the checks that answer "may this bundle reach that". A
    bundle gets nothing it does not name, except what is its own: its own
    commands, tools, agents and workflows, its ``state``, its credential
    space (``motet_sdk.bundle_credentials``), and the metadata surfaces
    (``list`` / ``get`` / ``describe``). ``credentials`` names the tenant's
    shared credentials the code may read. No name there grants a person's
    own entry (their sign-in to a service, a token in their Lockbox): the
    policy refuses one before it reads the manifest. ``entries`` names the
    Lockbox entries of the person a call runs as that the code may use
    through ``motet.lockbox.use``: exact entry ids, never a glob, and each
    person still allows the bundle before their entry is given to it. An
    item is an id, or ``{entry, scopes_needed}`` when the person's sign-in
    to that service has to hold scopes (``Permissions.scopes_needed``); a
    catalog carries those scopes beside the ids (``entry_scopes``).
    Another bundle's commands and tools come from ``depends_on``.

    The block::

        permissions:
          tools: ["core.web_search", "mcp.github.*"]   # tools it may execute (a glob per name)
          commands: ["core.create_artifact"]           # core commands it may run
          agents: ["core.default", "sales.*"]          # agents it may turn
          workflows: ["google_workspace.research_to_sheets"]            # workflows it may run
          credentials: ["jira_token"]                  # shared tenant credentials it may read
          entries:                                     # Lockbox entries of the calling person it may use (exact ids)
            - github
            - {entry: google_workspace, scopes_needed: ["https://www.googleapis.com/auth/gmail.send"]}
          models: infer                                # none | infer
          memory: read_write                           # none | read | read_write | project_write
          artifacts: own                               # none | own | read | read_write
          conversations: own                           # none | own | read | read_write
          events: publish_observe                      # none | publish | observe | publish_observe
          schedules: manage                            # none | manage

    ``own`` is what the bundle itself stored (artifacts) or the
    conversation the command runs in (conversations). Names are matched
    with ``fnmatch`` globs; ``*`` alone names everything.

    ``schedules: manage`` lets the code create and change its schedules
    (listing and getting them is free); a schedule's target is judged as a
    command the code sends itself (its own commands, a ``depends_on``
    bundle's, the core commands it declares), a bare target name being a
    core command (``schedule_target``). One rule (``schedule_refusal``)
    judges ``motet.schedules`` on both paths: the platform request the
    runtime's helper sends (``core.schedule``, ``core.schedule_change``,
    ``core.schedule_list``) and the upcall a bundle process sends
    (``SCHEDULE_UPCALL_COMMANDS``).

    A core tool that reaches a governed area needs that area too, however
    the bundle reaches it (``TOOL_AREAS``). Core tools run as runtime code,
    so they reach what the call's scope holds, never only the bundle's own:
    ``core.conversation_search`` needs ``conversations: read``;
    ``core.memory_recall`` ``memory: read``; ``core.memory_store`` and
    ``core.memory_forget`` ``memory: read_write``; ``core.artifact_read``,
    ``core.artifact_list``, ``core.artifact_view`` and
    ``core.search_artifacts`` ``artifacts: read``; ``core.code_shell`` and
    ``core.skill_shell`` ``artifacts: read`` for ``input_artifacts`` and
    ``own`` (a put) for ``output_paths`` (the files a call writes into
    ``/scratch/outputs``, and an image a workspace file read shows, are
    put through the call's artifact store, which checks the same);
    ``core.image_generation`` ``models: infer`` and ``artifacts: own`` (it
    stores the images), and ``artifacts: read`` for
    ``source_image_artifact_ids`` (it reads the images it edits); the
    ``core.image_generation`` command by handle needs ``artifacts: read``
    when it names ``input_image_artifact_ids``; ``core.web_search`` ``models: infer`` when the
    call names a ``provider`` or ``model_name`` (that model's native
    search); ``core.handoff`` ``agents`` naming its
    ``agent_id``; ``core.spawn_agents`` ``agents`` naming
    ``core.subagent`` (the agent its children run as);
    ``core.lockbox_ask`` ``credentials`` naming its ``service_id``;
    ``core.lockbox_list``
    ``credentials: ["*"]`` (it reports every service). Naming the tool in
    ``tools``, or a glob that covers it, is not enough. Bundle code never
    runs the tools in ``BUNDLE_REFUSED_TOOLS``, whatever it declares: the
    schedule tools (``motet.schedules`` acts on the bundle's own
    schedules), ``core.workflow_builder``, ``core.lockbox_remove`` and the
    platform's ``motet_admin.*`` tools. A call through the dispatcher
    (``core.tool_call``) is judged as a call to the tool or workflow it
    names.

    ``events`` also takes a mapping::

        events:
          publish: true                                # it may publish {bundle}.* events
          observe: ["core.tool_execution_*"]           # kinds it may observe (globs); true = every kind
          observe_scope: own                           # own (the default) | tenant
          publishes:                                   # the events it declares, for other bundles' handlers
            - kind: order_placed                       # bare (it is {bundle}.order_placed) or {bundle}.order_placed
              schema: schemas/order_placed.json        # a JSON Schema file in the bundle

    An observer in the ``own`` scope sees an event only when the bundle
    published it, when the event is in the bundle's namespace (its own
    commands' lifecycle), or when it names the conversation or the task
    the observing command runs in (``event_in_own_scope``). ``tenant``
    sees every event of the tenant, and the install screen says so.

    Pure: no I/O, no environment, no runtime. The seat's runtime (its
    context helpers, composition and the bundle process's upcall servicer),
    the linter and the local runtime stand-in
    (``motet_sdk.testing.LocalRuntime``) all call these functions, so a
    refusal on a laptop is the refusal a seat gives.

Dependencies:
    - fnmatch: globs in the declared names
    - re: the shape of a Lockbox entry id
    - motet_sdk.tool_description: the dispatcher's name and how its target
      name is read (``normalize_tool_name``), one copy with the runtime

Usage:
    from motet_sdk.permissions import (bundle_refused_tool, command_refusal, parse_permissions, refusal,
                                      tool_refusal, upcall_refusal)

    declared, problems = parse_permissions(manifest_dict)
    declared.scopes_needed("google_workspace")   # the scopes its permissions.entries mapping names, or ()
    reason = refusal("sales", "credentials", name="github", permissions=declared)
    reason = observe_refusal("sales", ["core.tool_execution_completed"], permissions=declared)
    event_in_own_scope("sales", event, conversation_id="conv-1", task_id="t-1")  # True / False
    reason = command_refusal("sales", "core.agent_turn", {"agent_id": "core.default"},
                             permissions=declared, conversation_id="conv-1")
    # None when allowed, else the reason a seat would give
    tool_refusal("sales", "core.conversation_search", {"query": "boat"}, permissions=declared)
    # None, or (area, reason): ``tools`` names it, and ``conversations: read``
    tool_refusal("sales", "core.handoff", {"agent_id": "core.default", "message": "hi"}, permissions=declared)
    # ``tools`` names it, and ``agents`` names core.default
    bundle_refused_tool("sales", "core.schedule_command")  # (area, reason): never from bundle code
    upcall_refusal("sales", "memory.store", {"call": "c1", "text": "x"}, permissions=declared)
    # None, or (area, reason): what a seat's upcall servicer refuses
    dataclasses.replace(declared, resolve=catalog_lookup)  # the runtime: name → installed bundle

Notes:
    - Runtime code (no bundle, or ``core``) is never refused.
    - ``memory: project_write`` includes ``read_write`` and adds writing
      and forgetting the bundle's own project facts (``memory.store`` /
      ``memory.forget`` with ``scope: project``); ``read_write`` never
      implies it.
    - A tool, command, agent or workflow in a namespace (``sales.lookup``)
      is the bundle's that serves it: the runtime resolves it in the
      tenant's installed catalog (``Permissions.resolve``). The caller's
      own parts are free; another bundle's need it in ``depends_on``,
      also within the caller's namespace, since a namespace never grants
      access by itself. A name in the caller's own namespace that no
      installed bundle serves is the caller's. ``motet_sdk.bundle_types.namespace_of`` reads
      a name's namespace; ``RESERVED_NAMESPACES`` are never a bundle's.
    - ``command_refusal`` maps the core commands the context helpers route
      through (``core.agent_turn``, ``core.tool_execution``,
      ``core.model_inference``, ...) to the same areas, so a bundle that
      reaches a core command by handle is judged as one that used the
      helper. ``core.tool_execution`` and the ``tools.execute`` upcall are
      judged by ``tool_refusal``, so a tool reaching a governed area is
      held to that area on every path.
    - ``ToolReach`` reads a named target from the call's parameters, so a
      tool that names an agent or a credential is judged by that name.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Callable, Dict, List, Optional, Tuple

from .bundle_types import RESERVED_NAMESPACES, declared_namespace, namespace_of
from .tool_description import DISPATCH_TOOL_NAME, normalize_tool_name
from .vault_ids import is_organization_entry_credential, is_person_entry_credential, is_person_sign_in_credential

MANIFEST_KEY = "permissions"

NONE = "none"
READ = "read"
OWN = "own"
READ_WRITE = "read_write"
PROJECT_WRITE = "project_write"
INFER = "infer"
PUBLISH = "publish"
OBSERVE = "observe"
PUBLISH_OBSERVE = "publish_observe"
MANAGE = "manage"

# The ``events`` area: its level shorthands, and the observe scopes.
EVENT_LEVELS: Tuple[str, ...] = (NONE, PUBLISH, OBSERVE, PUBLISH_OBSERVE)
SCOPE_OWN = "own"
SCOPE_TENANT = "tenant"
OBSERVE_SCOPES: Tuple[str, ...] = (SCOPE_OWN, SCOPE_TENANT)
EVENT_KEYS: Tuple[str, ...] = ("publish", "observe", "observe_scope", "publishes")
_LIFECYCLE_ENDINGS: Tuple[str, ...] = ("_started", "_completed", "_failed")

# Areas declared as a level, and the levels each accepts (in order of reach).
LEVEL_AREAS: Dict[str, Tuple[str, ...]] = {
    "memory": (NONE, READ, READ_WRITE, PROJECT_WRITE),
    "artifacts": (NONE, OWN, READ, READ_WRITE),
    "conversations": (NONE, OWN, READ, READ_WRITE),
    "models": (NONE, INFER),
    "schedules": (NONE, MANAGE),
}
# Areas declared as a list of names (globs).
NAMED_AREAS: Tuple[str, ...] = ("tools", "commands", "agents", "workflows", "credentials")
# The Lockbox entries of the calling person the code may use: exact entry ids, no globs. An item is an id, or
# a mapping that adds the scopes the person's sign-in has to hold (``SCOPES_NEEDED_KEY``).
ENTRIES_AREA = "entries"
SCOPES_NEEDED_KEY = "scopes_needed"
ENTRY_KEYS: Tuple[str, ...] = ("entry", SCOPES_NEEDED_KEY)
# Where a catalog carries those scopes, beside the ids: ``{entry: [scope, ...]}``.
ENTRY_SCOPES_KEY = "entry_scopes"
AREAS: Tuple[str, ...] = NAMED_AREAS + (ENTRIES_AREA,) + tuple(LEVEL_AREAS) + ("events",)
# An entry id as a manifest names it: the id a Lockbox template or a sign-in service has.
_ENTRY_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

# The areas whose names are other bundles' parts: reaching one needs that bundle in ``depends_on``.
BUNDLE_AREAS: Tuple[str, ...] = ("tools", "commands", "agents", "workflows")

def _bundle_serving(name: str, caller: str, permissions: "Permissions") -> str:
    """The bundle that serves ``name``: the installed catalog's answer (``permissions.resolve``), else the
    caller's for a name in its own namespace that no installed bundle serves."""
    found = permissions.resolve(name) if permissions.resolve is not None else None
    if found:
        return str(found)
    if permissions.namespace and namespace_of(name) == permissions.namespace:
        return caller
    return ""


# The metadata surfaces: what a bundle worker asks a standard worker for when it lists or gets.
FREE_COMMANDS = frozenset({"core.agent_list", "core.model_list", "core.workflow_list", "core.tool_list"})
# Core commands the helpers route through, judged by what they reach.
MEMORY_WRITES = frozenset({"core.memory_store", "core.memory_forget", "core.memory_vector_index"})
MEMORY_READS = frozenset({"core.memory_recall"})
# ``motet.schedules``: the upcall each method sends from a bundle process, and the platform request the
# runtime's helper sends for it on a worker that runs the bundle's code. Both paths judge the request
# (``schedule_refusal``): creating and changing need ``schedules: manage``, listing and getting are free,
# and the runtime holds every one to the bundle's own schedules (``owner_bundle``).
SCHEDULE_UPCALL_COMMANDS: Dict[str, str] = {
    "schedules.create": "core.schedule",
    "schedules.suspend": "core.schedule_change",
    "schedules.resume": "core.schedule_change",
    "schedules.cancel": "core.schedule_change",
    "schedules.delete": "core.schedule_change",
    "schedules.list": "core.schedule_list",
    "schedules.get": "core.schedule_list",
}
# The level each schedule request needs in ``schedules`` (None: free).
SCHEDULE_COMMANDS: Dict[str, Optional[str]] = {
    "core.schedule": MANAGE, "core.schedule_change": MANAGE, "core.schedule_list": None,
}


@dataclass(frozen=True)
class ToolReach:
    """One area a core tool reaches, checked as ``refusal(area, ...)`` when bundle code runs the tool.

    A level area takes ``level`` (and ``own`` when what it reaches is a
    new thing the bundle stores, which a declared ``own`` covers). A named
    area takes a fixed ``name``, or ``name_param``: the call parameter that
    names the target (an agent id, a credential's service). ``when_param``
    limits the check to calls that set that parameter.
    """

    area: str
    level: str = ""
    own: bool = False
    name: str = ""
    name_param: str = ""
    when_param: str = ""

    def applies(self, params: Any) -> bool:
        return not self.when_param or bool(_raw_field(params, self.when_param))

    def target(self, params: Any) -> str:
        return self.name or (_field_of(params, self.name_param) if self.name_param else "")


# Core tools that reach an area besides ``tools``: a bundle needs the tool under ``tools`` and each of these.
# The tools run as runtime code, so they reach everything the call's scope holds, never only the bundle's own.
TOOL_AREAS: Dict[str, Tuple[ToolReach, ...]] = {
    "core.conversation_search": (ToolReach("conversations", READ),),
    "core.memory_recall": (ToolReach("memory", READ),),
    "core.memory_store": (ToolReach("memory", READ_WRITE),),
    "core.memory_forget": (ToolReach("memory", READ_WRITE),),
    "core.artifact_read": (ToolReach("artifacts", READ),),
    "core.artifact_list": (ToolReach("artifacts", READ),),
    "core.artifact_view": (ToolReach("artifacts", READ),),
    "core.search_artifacts": (ToolReach("artifacts", READ),),
    "core.skill_shell": (ToolReach("artifacts", READ, when_param="input_artifacts"),
                         ToolReach("artifacts", READ_WRITE, own=True, when_param="output_paths")),
    "core.code_shell": (ToolReach("artifacts", READ, when_param="input_artifacts"),
                        ToolReach("artifacts", READ_WRITE, own=True, when_param="output_paths")),
    "core.image_generation": (ToolReach("models", INFER), ToolReach("artifacts", READ_WRITE, own=True),
                              ToolReach("artifacts", READ, when_param="source_image_artifact_ids")),
    # A search that names a model runs that model's native search; without one it searches with no model.
    "core.web_search": (ToolReach("models", INFER, when_param="provider"),
                        ToolReach("models", INFER, when_param="model_name")),
    "core.handoff": (ToolReach("agents", name_param="agent_id"),),
    "core.spawn_agents": (ToolReach("agents", name="core.subagent"),),
    "core.ask_agent": (ToolReach("agents", name="core.subagent"),),
    "core.lockbox_ask": (ToolReach("credentials", name_param="service_id"),),
    "core.lockbox_list": (ToolReach("credentials", name="*"),),
}
# Tools bundle code never runs, whatever its manifest declares (globs): {tool: (area, why, and what to use)}.
BUNDLE_REFUSED_TOOLS: Dict[str, Tuple[str, str]] = {
    "core.schedule_command": ("schedules", "use motet.schedules, which makes the bundle the schedule's owner"),
    "core.manage_schedule": ("schedules", "use motet.schedules, which acts only on the bundle's own schedules"),
    "core.scheduled_commands_list": ("schedules", "use motet.schedules, which lists only the bundle's own schedules"),
    "core.workflow_builder": ("workflows", "ship the workflow in the bundle"),
    "core.lockbox_remove": ("credentials", "bundle code reads shared credentials and never revokes them"),
    "motet_admin.*": ("tools", "the platform admin tools are for the platform's own agent"),
}
# A tool name the dispatcher runs as a workflow: ``workflow_<id>``.
_WORKFLOW_TOOL_PREFIX = "workflow_"


@dataclass(frozen=True)
class DeclaredEvent:
    """One event a bundle declares it emits: its kind (bare, within the bundle) and its schema file."""

    kind: str
    schema: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"kind": self.kind, "schema": self.schema}


@dataclass(frozen=True)
class EventPermissions:
    """The ``events`` area: may the bundle publish, which kinds may it observe, in which scope, what it declares."""

    publish: bool = False
    observe: Tuple[str, ...] = ()
    observe_scope: str = SCOPE_OWN
    publishes: Tuple[DeclaredEvent, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {"publish": self.publish, "observe": list(self.observe), "observe_scope": self.observe_scope,
                "publishes": [d.to_dict() for d in self.publishes]}

    def observes(self, kind: str) -> bool:
        """True when ``kind`` is covered by one of the declared observe globs."""
        return _matches(str(kind or ""), self.observe)


NO_EVENTS = EventPermissions()


@dataclass(frozen=True)
class Permissions:
    """A bundle's declared reach, parsed from its manifest; every field defaults to nothing."""

    tools: Tuple[str, ...] = ()
    commands: Tuple[str, ...] = ()
    agents: Tuple[str, ...] = ()
    workflows: Tuple[str, ...] = ()
    credentials: Tuple[str, ...] = ()
    entries: Tuple[str, ...] = ()
    # The scopes the person's sign-in has to hold, for each entry that names any: ``((entry, scopes), ...)``.
    entry_scopes: Tuple[Tuple[str, Tuple[str, ...]], ...] = ()
    memory: str = NONE
    artifacts: str = NONE
    conversations: str = NONE
    models: str = NONE
    schedules: str = NONE
    events: EventPermissions = field(default=NO_EVENTS)
    depends_on: Tuple[str, ...] = field(default=())
    namespace: str = ""
    # Which installed bundle serves a qualified name: the runtime binds the tenant's installed catalog.
    resolve: Optional[Callable[[str], Optional[str]]] = field(default=None, compare=False, repr=False)

    def to_dict(self) -> Dict[str, Any]:
        """The block as a catalog and an install screen carry it (``depends_on`` is its own key)."""
        return {
            **{area: list(getattr(self, area)) for area in NAMED_AREAS},
            ENTRIES_AREA: list(self.entries),
            ENTRY_SCOPES_KEY: {entry: list(scopes) for entry, scopes in self.entry_scopes},
            **{area: getattr(self, area) for area in LEVEL_AREAS},
            "events": self.events.to_dict(),
        }

    def names(self, area: str) -> Tuple[str, ...]:
        return tuple(getattr(self, area))

    def scopes_needed(self, entry: str) -> Tuple[str, ...]:
        """The scopes the person's sign-in for ``entry`` has to hold; () when the manifest names none."""
        return next((scopes for name, scopes in self.entry_scopes if name == entry), ())

    def level(self, area: str) -> str:
        return str(getattr(self, area))


EMPTY = Permissions()


# --- the manifest ---


def _names(area: str, raw: Any, problems: List[str]) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        problems.append(f"permissions.{area} is a list of names")
        return ()
    out: List[str] = []
    for entry in raw:
        name = str(entry or "").strip() if isinstance(entry, str) else ""
        if not name or any(ch.isspace() for ch in name):
            problems.append(f"permissions.{area} entry {entry!r} is not a name")
            continue
        if name not in out:
            out.append(name)
    return tuple(out)


def _entry_id(raw: Any, problems: List[str]) -> str:
    """One entry id as ``permissions.entries`` names it; "" (and a problem) for a glob or anything else."""
    name = raw.strip() if isinstance(raw, str) else ""
    if not _ENTRY_ID.match(name):
        problems.append(
            f"permissions.{ENTRIES_AREA} entry {raw!r} is not a Lockbox entry id: name each entry exactly "
            "(lowercase letters, digits, '_' and '-', such as github); a glob or '*' names none")
        return ""
    return name


def _entries(raw: Any, problems: List[str]) -> Tuple[Tuple[str, ...], Tuple[Tuple[str, Tuple[str, ...]], ...]]:
    """``permissions.entries``: exact Lockbox entry ids, each an id or ``{entry, scopes_needed}``.

    Returns the ids and, for each that names any, the scopes the person's
    sign-in has to hold. A glob, anything that is not an id, a mapping with
    other keys and a ``scopes_needed`` that is not a list of scopes are
    problems; so is naming one entry twice when either names scopes.
    """
    from .exec_config import scopes_problem

    if raw is None:
        return (), ()
    if not isinstance(raw, (list, tuple)):
        problems.append(f"permissions.{ENTRIES_AREA} is a list of Lockbox entry ids, or of "
                        "{entry, scopes_needed} for an entry whose sign-in has to hold scopes")
        return (), ()
    out: List[str] = []
    scoped: Dict[str, Tuple[str, ...]] = {}
    for item in raw:
        scopes: Tuple[str, ...] = ()
        if isinstance(item, dict):
            unknown = sorted(str(k) for k in item if k not in ENTRY_KEYS)
            if unknown:
                problems.append(f"permissions.{ENTRIES_AREA} entry {item!r} names {', '.join(unknown)}: an entry "
                                f"takes {', '.join(ENTRY_KEYS)} only")
                continue
            name = _entry_id(item.get("entry"), problems)
            needed = item.get(SCOPES_NEEDED_KEY)
            needed = [] if needed is None else needed
            problem = scopes_problem(needed)
            if problem:
                problems.append(f"permissions.{ENTRIES_AREA} entry {name or item.get('entry')!r}: {problem}")
                continue
            scopes = tuple(needed)
        else:
            name = _entry_id(item, problems)
        if not name:
            continue
        if name in out:
            if scopes or name in scoped:
                problems.append(f"permissions.{ENTRIES_AREA} names {name} twice: name it once, with the scopes its "
                                "sign-in has to hold")
            continue
        out.append(name)
        if scopes:
            scoped[name] = scopes
    return tuple(out), tuple((name, scoped[name]) for name in out if name in scoped)


def _level(area: str, raw: Any, problems: List[str]) -> str:
    """The level an area declares: a name from its ladder, or ``true`` / ``false`` for the top / none."""
    if raw is None:
        return NONE
    ladder = LEVEL_AREAS[area]
    if isinstance(raw, bool):
        return ladder[-1] if raw else NONE
    value = str(raw).strip().lower() if isinstance(raw, str) else ""
    if value not in ladder:
        problems.append(f"permissions.{area} is one of {', '.join(ladder)} (got {raw!r})")
        return NONE
    return value


def _events(raw: Any, problems: List[str]) -> EventPermissions:
    """The ``events`` area: a level shorthand, ``true`` / ``false``, or a mapping."""
    if raw is None:
        return NO_EVENTS
    if isinstance(raw, bool):
        return EventPermissions(publish=True, observe=("*",)) if raw else NO_EVENTS
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value not in EVENT_LEVELS:
            problems.append(f"permissions.events is one of {', '.join(EVENT_LEVELS)} or a mapping (got {raw!r})")
            return NO_EVENTS
        return EventPermissions(
            publish=value in (PUBLISH, PUBLISH_OBSERVE),
            observe=("*",) if value in (OBSERVE, PUBLISH_OBSERVE) else (),
        )
    if not isinstance(raw, dict):
        problems.append("permissions.events is a level or a mapping of publish, observe and observe_scope")
        return NO_EVENTS
    for key in raw:
        if key not in EVENT_KEYS:
            problems.append(f"permissions.events names an unknown key {key!r} (keys: {', '.join(EVENT_KEYS)})")
    publish = raw.get("publish", False)
    if not isinstance(publish, bool):
        problems.append("permissions.events.publish is true or false")
        publish = False
    observe_raw = raw.get("observe")
    if isinstance(observe_raw, bool):
        observe: Tuple[str, ...] = ("*",) if observe_raw else ()
    else:
        observe = _names("events.observe", observe_raw, problems)
    scope = str(raw.get("observe_scope") or SCOPE_OWN).strip().lower()
    if scope not in OBSERVE_SCOPES:
        problems.append(f"permissions.events.observe_scope is one of {', '.join(OBSERVE_SCOPES)} (got {raw.get('observe_scope')!r})")
        scope = SCOPE_OWN
    return EventPermissions(publish=publish, observe=observe, observe_scope=scope,
                            publishes=_declared_events(raw.get("publishes"), problems))


def _declared_events(raw: Any, problems: List[str]) -> Tuple[DeclaredEvent, ...]:
    """``events.publishes``: each entry a kind (bare: the bundle's own) and an optional schema path."""
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        problems.append("permissions.events.publishes is a list of {kind, schema}")
        return ()
    out: List[DeclaredEvent] = []
    for entry in raw:
        kind = str((entry or {}).get("kind") or "").strip() if isinstance(entry, dict) else ""
        schema = str((entry or {}).get("schema") or "").strip() if isinstance(entry, dict) else ""
        bare = kind.split(".", 1)[1] if "." in kind else kind
        if not kind or any(ch.isspace() or ch in "*?[" for ch in kind) or not bare:
            problems.append(f"permissions.events.publishes entry {entry!r} needs a kind (a name, no globs)")
            continue
        if bare.endswith(_LIFECYCLE_ENDINGS) or "." in bare:
            problems.append(f"permissions.events.publishes kind {kind!r}: a bundle's kind has one part after its "
                            f"name and does not end in {', '.join(_LIFECYCLE_ENDINGS)}")
            continue
        if any(d.kind.split(".")[-1] == bare for d in out):
            problems.append(f"permissions.events.publishes declares {kind!r} twice")
            continue
        out.append(DeclaredEvent(kind=kind, schema=schema))
    return tuple(out)


def parse_permissions(manifest: Any) -> Tuple[Permissions, List[str]]:
    """The manifest's block as ``Permissions``, and what is wrong with it (empty when nothing)."""
    problems: List[str] = []
    if not isinstance(manifest, dict):
        return EMPTY, problems
    raw = manifest.get(MANIFEST_KEY)
    depends = manifest.get("depends_on")
    depends_on = tuple(
        str(d).strip().lower() for d in (depends if isinstance(depends, (list, tuple)) else []) if str(d or "").strip()
    )
    namespace = declared_namespace(manifest)
    if raw is None:
        return Permissions(depends_on=depends_on, namespace=namespace), problems
    if not isinstance(raw, dict):
        return (Permissions(depends_on=depends_on, namespace=namespace),
                ["permissions is a mapping of area to names or level"])
    for key in raw:
        if key not in AREAS:
            problems.append(f"permissions names an unknown area {key!r} (areas: {', '.join(AREAS)})")
    fields: Dict[str, Any] = {area: _names(area, raw.get(area), problems) for area in NAMED_AREAS}
    fields[ENTRIES_AREA], fields["entry_scopes"] = _entries(raw.get(ENTRIES_AREA), problems)
    fields.update({area: _level(area, raw.get(area), problems) for area in LEVEL_AREAS})
    fields["events"] = _events(raw.get("events"), problems)
    return Permissions(depends_on=depends_on, namespace=namespace, **fields), problems


def permission_problems(manifest: Any) -> List[str]:
    """Lint: what is wrong with the manifest's ``permissions`` block."""
    return parse_permissions(manifest)[1]


def declared_permissions_of(manifest: Any) -> Dict[str, Any]:
    """The block for a catalog: parsed, with invalid parts dropped."""
    return parse_permissions(manifest)[0].to_dict()


# --- the checks ---


def _matches(name: str, declared_names: Tuple[str, ...]) -> bool:
    return any(fnmatchcase(name, pattern) for pattern in declared_names)


def refusal(
    bundle_id: Optional[str], area: str, *, permissions: Permissions, name: str = "", level: str = "",
    own: bool = False,
) -> Optional[str]:
    """Why ``bundle_id``'s code may not reach ``area`` under ``permissions``, or None when it may.

    A named area takes ``name`` (a tool, command, agent, workflow or
    credential); a level area takes the ``level`` needed (``read``,
    ``read_write``, ``infer``, ``publish``, ``manage``) and ``own`` when the
    target is the bundle's own (its artifact, the running conversation),
    which a declared ``own`` covers at either level. ``events`` takes
    ``level="publish"``, or ``level="observe"`` with the event kind as
    ``name``. Runtime code (no bundle, or ``core``) is never refused.

    ``entries`` takes the Lockbox entry's id as ``name`` and matches it
    exactly.

    A credential name that is a person's own entry (their sign-in,
    ``oauth:tokens:…``, or a token in their Lockbox, ``lockbox:entry:…``)
    is refused before the manifest is read, so the answer is the same
    whether ``credentials`` names ``"*"``, a glob or the id itself.
    """
    bundle = str(bundle_id or "").strip()
    if not bundle or bundle == "core":
        return None
    if area not in AREAS:
        return f"bundle '{bundle}' reached an unknown permission area {area!r}"
    if area == "events":
        return _event_refusal(bundle, permissions.events, level=level, kind=name)
    if area == ENTRIES_AREA:
        target = str(name or "").strip()
        if not target:
            return f"bundle '{bundle}' reached {area} without a name"
        if target in permissions.entries:
            return None
        return (f"bundle '{bundle}' does not declare the Lockbox entry {target!r} under permissions.{ENTRIES_AREA} "
                "in its manifest")
    if area in NAMED_AREAS:
        target = str(name or "").strip()
        if not target:
            return f"bundle '{bundle}' reached {area} without a name"
        if area == "credentials" and is_person_entry_credential(target):
            # Before the manifest is read: no declaration ("*", a glob, the id itself) grants one.
            what = "a person's sign-in" if is_person_sign_in_credential(target) else "a person's Lockbox entry"
            return (
                f"bundle '{bundle}' may not read credentials {target!r}: {what} is that person's own and is "
                "never read as a shared credential, whatever its manifest declares; to act as the person at the "
                "service, call an MCP server's tool or use motet.lockbox.use(), each only when the person has "
                "allowed it"
            )
        if area == "credentials" and is_organization_entry_credential(target):
            # The organization's own entry: no declaration grants it either.
            return (
                f"bundle '{bundle}' may not read credentials {target!r}: an organization's Lockbox entry is used "
                "only through the Lockbox, by the MCP servers an admin allowed; call that server's tool"
            )
        if area in BUNDLE_AREAS and namespace_of(target):
            other = _bundle_serving(target, bundle, permissions)
            if other == bundle or (other and other in permissions.depends_on):
                return None
            if other:
                return (
                    f"bundle '{bundle}' may not reach {area} {target!r}: bundle '{other}' is not in its "
                    f"manifest's depends_on"
                )
            return f"bundle '{bundle}' may not reach {area} {target!r}: no installed bundle serves it"
        if _matches(target, permissions.names(area)):
            return None
        return f"bundle '{bundle}' does not declare {area} {target!r} under permissions in its manifest"
    have = permissions.level(area)
    ladder = LEVEL_AREAS[area]
    need = str(level or ladder[-1]).strip().lower()
    if need not in ladder or need in (NONE, OWN):
        return f"bundle '{bundle}' reached {area} with an unknown level {level!r}"
    allowed = (
        have == PROJECT_WRITE
        or (have == READ_WRITE and need != PROJECT_WRITE)
        or have == need
        or (have == READ and need == READ)
        or (have == OWN and own)
    )
    if allowed:
        return None
    what = f"{area} {need}" + (" of its own" if own else "")
    return (
        f"bundle '{bundle}' does not declare {what} under permissions in its manifest "
        f"(it declares {area}: {have})"
    )


def _event_refusal(bundle: str, events: EventPermissions, *, level: str, kind: str) -> Optional[str]:
    need = str(level or PUBLISH).strip().lower()
    if need == PUBLISH:
        if events.publish:
            return None
        return (f"bundle '{bundle}' does not declare events publish under permissions in its manifest "
                f"(events: publish, or publish: true in the events mapping)")
    if need == OBSERVE:
        target = str(kind or "").strip()
        if not target:
            return f"bundle '{bundle}' observed events without naming a kind"
        if events.observes(target):
            return None
        if not events.observe:
            return (f"bundle '{bundle}' does not declare events observe under permissions in its manifest "
                    f"(events: observe, or observe: [kinds] in the events mapping)")
        return (f"bundle '{bundle}' does not declare events observe of {target!r} under permissions in its "
                f"manifest (it observes: {', '.join(events.observe)})")
    return f"bundle '{bundle}' reached events with an unknown level {level!r}"


def observe_refusal(bundle_id: Optional[str], kinds: Any, *, permissions: Permissions) -> Optional[str]:
    """Why ``bundle_id``'s code may not observe ``kinds``, or None when it may observe every one of them.

    An observer that names no kind would see every event: it needs ``*``.
    """
    wanted = [str(k).strip() for k in (kinds or []) if str(k or "").strip()] or ["*"]
    for kind in wanted:
        reason = refusal(bundle_id, "events", permissions=permissions, level=OBSERVE, name=kind)
        if reason:
            return reason
    return None


def _event_field(event: Any, key: str) -> str:
    """``key`` from the event's ``data`` mapping, else from the event itself."""
    if not isinstance(event, dict):
        return ""
    data = event.get("data")
    if isinstance(data, dict) and data.get(key):
        return str(data.get(key))
    return str(event.get(key) or "")


def event_in_own_scope(namespace: Optional[str], event: Any, *, conversation_id: str = "", task_id: str = "") -> bool:
    """True when ``event`` (a mapping) is in the own observe scope of a bundle in ``namespace``.

    A bundle of the namespace published it (``provenance.publisher`` is
    the publishing bundle's namespace), its kind is in the namespace
    (``{namespace}.*``: what its bundles published and their commands'
    lifecycle), it is the lifecycle event of one of the namespace's
    commands (``data.command_type``), or it names the conversation or the
    task the observing command runs in. Runtime code sees everything.
    """
    owner = str(namespace or "").strip()
    if not owner or owner == "core":
        return True
    if not isinstance(event, dict):
        return False
    provenance = event.get("provenance") if isinstance(event.get("provenance"), dict) else {}
    if str(provenance.get("publisher") or "") == owner:
        return True
    prefix = f"{owner}."
    if str(event.get("kind") or "").startswith(prefix):
        return True
    if _event_field(event, "command_type").startswith(prefix):
        return True
    conversation = str(conversation_id or "").strip()
    if conversation and _event_field(event, "conversation_id") == conversation:
        return True
    task = str(task_id or "").strip()
    if task and _event_field(event, "task_id") == task:
        return True
    return False


def _field_of(data: Any, *keys: str) -> str:
    for key in keys:
        if isinstance(data, dict):
            value = data.get(key)
        else:
            value = getattr(data, key, None) if data is not None else None
        if value:
            return str(value)
    return ""


def _raw_field(data: Any, key: str) -> Any:
    if isinstance(data, dict):
        return data.get(key)
    return getattr(data, key, None) if data is not None else None


def _dispatch_target(tool_name: str, params: Any) -> Tuple[str, Any]:
    """The tool a call to the dispatcher (``core.tool_call``) runs, and that call's parameters; else the call itself."""
    if tool_name != DISPATCH_TOOL_NAME:
        return tool_name, params
    return normalize_tool_name(_field_of(params, "tool_name")), _raw_field(params, "parameters")


def bundle_refused_tool(bundle_id: Optional[str], tool_name: str, params: Any = None) -> Optional[Tuple[str, str]]:
    """``(area, reason)`` when ``tool_name`` is one bundle code never runs (``BUNDLE_REFUSED_TOOLS``), else None.

    The dispatcher is judged as the tool it names. The manifest does not
    enter into it, so the runtime refuses these in every permission mode.
    """
    bundle = str(bundle_id or "").strip()
    if not bundle or bundle == "core":
        return None
    name, _ = _dispatch_target(str(tool_name or "").strip(), params)
    for pattern, (area, why) in BUNDLE_REFUSED_TOOLS.items():
        if fnmatchcase(name, pattern):
            return area, f"bundle '{bundle}' may not run the tool {name!r} from its code: {why}"
    return None


def tool_refusal(
    bundle_id: Optional[str], tool_name: str, params: Any = None, *, permissions: Permissions,
) -> Optional[Tuple[str, str]]:
    """``(area, reason)`` when ``bundle_id``'s code may not execute ``tool_name`` with ``params``, else None.

    A tool in ``BUNDLE_REFUSED_TOOLS`` is refused whatever the block says.
    Otherwise the tool must be under ``tools`` (or the bundle's own, or a
    ``depends_on`` bundle's), and a core tool in ``TOOL_AREAS`` needs each
    area it reaches too, read from the call's ``params`` where the target
    is named there (``core.handoff``'s ``agent_id``). The dispatcher
    (``core.tool_call``) needs ``tools`` naming it and is judged again as
    the tool its ``tool_name`` names, with that call's ``parameters`` (a
    ``workflow_<id>`` target by ``workflows``).
    """

    def check(area: str, **kwargs: Any) -> Optional[Tuple[str, str]]:
        reason = refusal(bundle_id, area, permissions=permissions, **kwargs)
        return (area, reason) if reason else None

    name = str(tool_name or "").strip()
    refused = bundle_refused_tool(bundle_id, name, params) or check("tools", name=name)
    if refused:
        return refused
    if name == DISPATCH_TOOL_NAME:
        target, target_params = _dispatch_target(name, params)
        if not target:
            return None
        if target.startswith(_WORKFLOW_TOOL_PREFIX):
            return check("workflows", name=target[len(_WORKFLOW_TOOL_PREFIX):])
        return tool_refusal(bundle_id, target, target_params, permissions=permissions)
    for reach in TOOL_AREAS.get(name, ()):
        if not reach.applies(params):
            continue
        if reach.area in NAMED_AREAS:
            refused = check(reach.area, name=reach.target(params))
        else:
            refused = check(reach.area, level=reach.level, own=reach.own)
        if refused:
            return refused
    return None


def command_refusal(
    bundle_id: Optional[str], command_type: str, data: Any = None, *, permissions: Permissions,
    conversation_id: str = "",
) -> Optional[str]:
    """Why ``bundle_id``'s code may not send ``command_type`` (with ``data``), or None when it may.

    ``conversation_id`` is the conversation the calling command runs in:
    a conversation command on it is the bundle's own.
    """
    bundle = str(bundle_id or "").strip()
    if not bundle or bundle == "core":
        return None
    command = str(command_type or "").strip()
    if not command:
        return None

    def check(area: str, **kwargs: Any) -> Optional[str]:
        return refusal(bundle, area, permissions=permissions, **kwargs)

    if not command.startswith("core."):
        return check("commands", name=command)
    if command in FREE_COMMANDS:
        return None
    if command in ("core.agent_turn", "core.resume_agent_turn"):
        return check("agents", name=_field_of(data, "agent_id") or "core.default")
    if command in ("core.model_inference", "core.model_stream"):
        return check("models", level=INFER)
    if command == "core.tool_execution":
        refused = tool_refusal(bundle, _field_of(data, "tool_name"), _raw_field(data, "parameters"),
                               permissions=permissions)
        return refused[1] if refused else None
    if command == "core.workflow_execution":
        return check("workflows", name=_field_of(data, "workflow_id"))
    if command in MEMORY_READS:
        return check("memory", level=READ)
    if command in MEMORY_WRITES:
        return check("memory", level=READ_WRITE)
    if command in ("core.conversations_list", "core.conversation_search"):
        return check("conversations", level=READ)
    if command in ("core.conversation_get", "core.conversation_clear", "core.conversation_rename",
                   "core.conversation_analysis"):
        target = _field_of(data, "conversation_id")
        own = bool(target) and target == str(conversation_id or "")
        need = READ if command in ("core.conversation_get", "core.conversation_analysis") else READ_WRITE
        return check("conversations", level=need, own=own)
    if command == "core.conversation_register":
        return check("conversations", level=READ_WRITE)
    if command in SCHEDULE_COMMANDS:
        refused = schedule_refusal(bundle, command, data, permissions=permissions, conversation_id=conversation_id)
        return refused[1] if refused else None
    if command == "core.image_generation" and _raw_field(data, "input_image_artifact_ids"):
        # It reads the images it edits, as the person the call runs for.
        refused_read = check("artifacts", level=READ)
        if refused_read:
            return refused_read
    return check("commands", name=command)


def schedule_refusal(
    bundle_id: Optional[str], command_type: str, data: Any = None, *, permissions: Permissions,
    conversation_id: str = "",
) -> Optional[Tuple[str, str]]:
    """``(area, reason)`` when ``bundle_id``'s code may not send the schedule request ``command_type``, else None.

    The one rule for ``motet.schedules`` on both paths: ``command_refusal``
    for the request the runtime's helper sends, ``upcall_refusal`` for the
    upcall a bundle process sends (``SCHEDULE_UPCALL_COMMANDS``). The level
    is ``SCHEDULE_COMMANDS``'s; a new schedule's target is judged as a
    command the bundle sends itself (``schedule_target``).
    """
    level = SCHEDULE_COMMANDS[command_type]
    if level:
        reason = refusal(bundle_id, "schedules", permissions=permissions, level=level)
        if reason:
            return ("schedules", reason)
    if command_type != "core.schedule":
        return None
    reason = command_refusal(
        bundle_id, schedule_target(_field_of(data, "target_command_type")), _raw_field(data, "target_command_data"),
        permissions=permissions, conversation_id=conversation_id,
    )
    return ("commands", reason) if reason else None


def schedule_target(target_command_type: Any) -> str:
    """The command a schedule runs: a bare name (no dot) is a core command, ``agent_turn`` is ``core.agent_turn``."""
    name = str(target_command_type or "").strip()
    return f"core.{name}" if name and "." not in name else name


# Upcalls (bundle>runtime methods of the bundle process interface) and what each reaches.
# ``memory.store`` and ``memory.forget`` with ``scope: project`` reach the project's facts.
_MEMORY_UPCALLS = {"memory.store": READ_WRITE, "memory.forget": READ_WRITE, "memory.recall": READ}
_ARTIFACT_UPCALLS = {"artifacts.put": READ_WRITE, "artifacts.update_metadata": READ_WRITE,
                     "artifacts.delete": READ_WRITE, "artifacts.get": READ, "artifacts.get_range": READ,
                     "artifacts.get_metadata": READ, "artifacts.list": READ, "artifacts.find_derived": READ}
# The tenant's shared credentials, read-only: each name must be in ``credentials``. The bundle's own
# space (``vault.get_credential`` / ``store_credential`` / ``delete_credential``) needs no declaration.
_VAULT_UPCALLS = {"vault.get_shared_credential": "credential_key", "vault.get_api_key": "service_name",
                  "vault.get_bearer_token": "service_name"}
_CONVERSATION_UPCALLS = {"conversations.get": "core.conversation_get", "conversations.clear": "core.conversation_clear",
                         "conversations.register": "core.conversation_register",
                         "conversations.rename": "core.conversation_rename",
                         "conversations.search": "core.conversation_search"}


def upcall_refusal(
    bundle_id: Optional[str], method: str, params: Any, *, permissions: Permissions, conversation_id: str = "",
) -> Optional[Tuple[str, str]]:
    """``(area, reason)`` when ``bundle_id``'s code may not make the upcall ``method`` with ``params``, else None.

    The checks a seat's upcall servicer makes for each method of the bundle
    process interface (``motet_sdk/process/interface_v1.json``), so the
    local runtime stand-in refuses exactly what a seat refuses. A
    composition upcall is judged per child command (``command_refusal``);
    ``tools.execute`` by ``tool_refusal`` (a core tool that reaches a
    governed area needs that area too); ``conversations.search`` needs
    ``conversations: read``;
    a ``schedules.*`` upcall is judged as the request the runtime's helper
    sends for it (``schedule_refusal``: creating, with its target command,
    and changing need ``schedules: manage``; listing and getting are free);
    ``workflows.start`` needs the
    workflow, as ``workflows.run`` does (``workflows.status`` and
    ``workflows.cancel`` act only on the caller's own runs);
    ``events.publish`` (a notification) needs ``events: publish``;
    ``events.observe`` needs ``events: observe`` covering every kind asked
    for (``observe_refusal``); ``lockbox.use`` needs the entry named in
    ``entries``. Lookups
    (``*.list``, ``*.get``, ``*.describe``), ``state.*`` and the call's own
    streaming are free.
    """
    p = params if isinstance(params, dict) else {}

    def check(area: str, **kwargs: Any) -> Optional[Tuple[str, str]]:
        reason = refusal(bundle_id, area, permissions=permissions, **kwargs)
        return (area, reason) if reason else None

    def command(command_type: Any, data: Any = None) -> Optional[Tuple[str, str]]:
        reason = command_refusal(bundle_id, str(command_type or ""), data, permissions=permissions,
                                 conversation_id=conversation_id)
        return ("commands", reason) if reason else None

    if method in _MEMORY_UPCALLS:
        project = method != "memory.recall" and str(p.get("scope") or "") == "project"
        return check("memory", level=PROJECT_WRITE if project else _MEMORY_UPCALLS[method])
    if method in _ARTIFACT_UPCALLS:
        return check("artifacts", level=_ARTIFACT_UPCALLS[method], own=True)
    if method in _VAULT_UPCALLS:
        return check("credentials", name=str(p.get(_VAULT_UPCALLS[method]) or ""))
    if method == "lockbox.use":
        return check(ENTRIES_AREA, name=str(p.get("entry") or ""))
    if method == "tools.execute":
        return tool_refusal(bundle_id, str(p.get("name") or ""), p.get("params"), permissions=permissions)
    if method == "agents.turn":
        return check("agents", name=str(p.get("agent_id") or ""))
    if method in ("models.infer", "models.stream"):
        return check("models", level=INFER)
    if method == "workflows.run":
        return check("workflows", name=str(p.get("workflow_id") or ""))
    if method in SCHEDULE_UPCALL_COMMANDS:
        return schedule_refusal(bundle_id, SCHEDULE_UPCALL_COMMANDS[method], p, permissions=permissions,
                                conversation_id=conversation_id)
    if method == "workflows.start":
        return check("workflows", name=str(p.get("workflow_id") or ""))
    if method == "events.publish":
        return check("events", level=PUBLISH)
    if method == "events.observe":
        reason = observe_refusal(bundle_id, p.get("event_types"), permissions=permissions)
        return ("events", reason) if reason else None
    if method == "commands.run":
        return command(p.get("command_type"), p.get("data"))
    if method == "conversations.list":
        return command("core.conversations_list")
    if method in _CONVERSATION_UPCALLS:
        return command(_CONVERSATION_UPCALLS[method], {"conversation_id": p.get("conversation_id")})
    if method in ("compose.do", "compose.maybe"):
        return command(p.get("command"), p.get("data"))
    if method in ("compose.join", "compose.dispatch"):
        for child in p.get("commands") or []:
            refused = command((child or {}).get("command"), (child or {}).get("data"))
            if refused:
                return refused
        return None
    if method == "compose.apply":
        for item in list(p.get("inputs") or []) or [None]:
            refused = command(p.get("command"), item)
            if refused:
                return refused
        return None
    return None


__all__ = [
    "AREAS",
    "DeclaredEvent",
    "EMPTY",
    "ENTRIES_AREA",
    "ENTRY_KEYS",
    "ENTRY_SCOPES_KEY",
    "EVENT_LEVELS",
    "EventPermissions",
    "NO_EVENTS",
    "SCOPES_NEEDED_KEY",
    "OBSERVE",
    "OBSERVE_SCOPES",
    "PUBLISH_OBSERVE",
    "SCOPE_OWN",
    "SCOPE_TENANT",
    "event_in_own_scope",
    "observe_refusal",
    "FREE_COMMANDS",
    "INFER",
    "LEVEL_AREAS",
    "MANAGE",
    "MANIFEST_KEY",
    "MEMORY_READS",
    "MEMORY_WRITES",
    "NAMED_AREAS",
    "NONE",
    "OWN",
    "PUBLISH",
    "Permissions",
    "READ",
    "PROJECT_WRITE",
    "READ_WRITE",
    "BUNDLE_AREAS",
    "RESERVED_NAMESPACES",
    "SCHEDULE_COMMANDS",
    "SCHEDULE_UPCALL_COMMANDS",
    "BUNDLE_REFUSED_TOOLS",
    "TOOL_AREAS",
    "ToolReach",
    "bundle_refused_tool",
    "command_refusal",
    "declared_permissions_of",
    "parse_permissions",
    "permission_problems",
    "refusal",
    "schedule_refusal",
    "schedule_target",
    "tool_refusal",
    "upcall_refusal",
]
