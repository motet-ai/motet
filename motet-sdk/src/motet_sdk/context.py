"""
Motet SDK - MotetContext protocol (type stubs for IDE and type checking).

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-05

Description:
    Bundle authors type-hint the second parameter of commands as MotetContext.
    In a bundle process it is the SDK's RemoteMotetContext, whose every call is an
    upcall the seat's runtime serves; in tests it is MockMotetContext.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Protocol, Tuple, Union, runtime_checkable

from motet_sdk.lockbox import LockboxEntry
from motet_sdk.models import ArtifactMetadata, ConversationSearchResult, Fact, ForgetResult, StoreResult


@runtime_checkable
class MemoryHelper(Protocol):
    """Long-term memory: facts. store / recall / forget.

    A fact is one sentence about the person the command runs for, in this
    project ("You live in Lisbon"), with a ``kind`` (preference, profile,
    instruction, plan, event, knowledge), a ``subject`` (what it is about)
    and a ``source``. The person sees and edits their facts in their memory
    panel, and the agent recalls them in their later conversations. Recall
    also returns the project's facts (``owner`` ``"organization"``). A
    bundle whose manifest declares ``memory: project_write`` also writes and
    forgets its own project facts (``scope="project"``): facts every member's
    agent receives, labelled with the bundle's name (``Fact.bundle``). A
    bundle's own data (reports, schedules, progress) belongs in
    ``motet.state`` or the artifact store, not here.

    Every call returns models from ``motet_sdk.models``: ``Fact``,
    ``StoreResult``, ``ForgetResult`` (attributes; ``model_dump()`` for
    JSON). Writes and recall raise CommandExecutionError on transport or
    infrastructure failure. An empty recall list means no matching facts,
    never that the store was unreachable. Unknown arguments raise TypeError.
    """

    def store(
        self,
        text: str,
        *,
        kind: Optional[str] = None,
        subject: Optional[str] = None,
        source: Optional[str] = None,
        entities: Optional[List[str]] = None,
        confidence: Optional[float] = None,
        pinned: Optional[bool] = None,
        evidence_span: Optional[str] = None,
        scope: str = "person",
        safety_critical: Optional[bool] = None,
    ) -> StoreResult:
        """Remember a fact about the person, or (``scope="project"``) a fact about the project.

        ``kind`` defaults to knowledge. ``source`` is ``"user_stated"`` when
        the person said it, ``"user_confirmed"``, ``"tool_result"``, or
        ``"inferred"`` (the default; injected marked unconfirmed);
        ``"admin"`` is refused. A current fact of the person with the same
        ``subject`` is superseded (kept, with its end date), never deleted.
        Third-person text is written to the person ("The user lives in
        Lisbon" is stored as "You live in Lisbon"). ``entities``,
        ``confidence`` and ``evidence_span`` are hints: the runtime may
        ignore or recompute them.

        ``pinned=True`` gives the fact to the person's agent in every turn,
        whatever they ask: pass it only when the person asked for that.
        ``safety_critical=True`` marks an allergy, or a dietary restriction
        kept for a health or religious reason: it is pinned (unless
        ``pinned=False``) and comes before other pinned facts. With
        ``pinned`` unset, a profile fact the person stated or confirmed is
        pinned too, after the explicit pins.

        ``scope="project"`` (manifest ``memory: project_write``) writes a
        project fact every member's agent receives, labelled "from <this
        bundle>, project". The runtime sets its source (``"bundle"``) and
        the bundle's name; ``source``, ``pinned`` and ``safety_critical``
        are refused (ValueError). It may be of kind ``"knowledge"``,
        ``"event"``, ``"plan"`` or ``"profile"``. ``"instruction"`` and
        ``"preference"`` are refused (ValueError): a standing instruction
        or a soft one ("we prefer formal replies") to every member's agent
        is an admin's. The organization's memory policy decides whether the fact
        is held for an admin's review (the default: ``status`` ``"held"``,
        not used until approved), current at once, or refused
        (PermissionError). It replaces only this bundle's own current fact
        with the same ``subject``; a fact on that subject an admin or
        another bundle wrote holds the write for review instead. Past 200
        project facts, or 50 writes in 24 hours, per bundle and project,
        writes are refused (ValueError).

        Returns a ``StoreResult``: ``id``, ``stored`` (False when the text
        was already a current fact, named by ``duplicate_of``), ``status``
        (``"current"``, or ``"held"`` for review: not used as true until
        confirmed or approved) and ``superseded`` (``FactRef`` of each fact
        it replaced).
        """
        ...

    def recall(
        self,
        query: str = "",
        limit: int = 10,
        *,
        include_superseded: bool = False,
    ) -> List[Fact]:
        """The person's and the project's current facts, most relevant first.

        With ``query``, facts that match it by meaning, keywords or names,
        best first, each with a ``relevance`` for ordering within this
        result. Without one, the newest facts first (``relevance`` None).
        ``include_superseded=True`` also returns facts a newer one replaced
        (``status`` ``"superseded"``). Held facts are never returned as
        current. ``owner`` tells the person's facts (``"you"``) from the
        project's (``"organization"``).
        """
        ...

    def forget(
        self,
        memory_ids: Optional[List[str]] = None,
        *,
        description: Optional[str] = None,
        subject: Optional[str] = None,
        scope: str = "person",
    ) -> ForgetResult:
        """Forget the person's facts by id, by ``description`` (meaning) or by ``subject``.

        ``description`` forgets the facts that match it by meaning, and
        ``subject`` (e.g. ``"home city"``) the current facts stored with that
        subject. Returns a ``ForgetResult``: ``forgotten`` (``FactRef`` of
        each fact deleted), ``cascaded`` (the older facts they had
        superseded, deleted with them) and, when nothing matched,
        ``candidates`` (the closest current facts, best first).

        ``scope="project"`` (manifest ``memory: project_write``) forgets this
        bundle's own project facts, by ``memory_ids`` or by ``subject`` (one
        of them; ``description`` is refused with ValueError). An id naming
        a fact another writer owns is skipped.
        """
        ...


@runtime_checkable
class ToolInfo(Protocol):
    """What ``tools.get`` and ``tools.list`` report about a tool.

    ``json_schema`` is the tool's parameters as JSON Schema, empty when it
    declares none.
    """

    name: str
    description: str
    category: str
    keywords: List[str]
    priority: int

    @property
    def json_schema(self) -> Dict[str, Any]: ...


@runtime_checkable
class ToolsHelper(Protocol):
    """Tools helper. get / list / describe / execute. Use canonical tool names.

    get() returns the tool or None, and list() every tool by name.
    describe() returns the tool as a dict of JSON values (``name``,
    ``description``, ``category``, ``keywords``, ``priority``,
    ``json_schema``, ``timeout_seconds``, ``cost_class``, ``presentation``,
    ``bundle_id``), or None.

    execute() returns a tool observation dict. Tool-level failure is
    ``{"status": "error", "error": ...}``. Transport and other
    infrastructure errors raise. ``timeout`` is how long the call waits,
    in seconds: when it passes, execute() answers ``{"status": "timeout",
    "error": ...}``; the tool's own run is not interrupted. A call from
    inside a tool, or one that passes ``allow``, ``deny`` or ``role``, runs
    the tool in the calling thread, where ``timeout`` does not apply.
    """

    def get(self, name: str) -> Optional[ToolInfo]: ...

    def list(self) -> Dict[str, ToolInfo]: ...

    def describe(self, name: str) -> Optional[Dict[str, Any]]: ...

    def execute(
        self,
        name: str,
        params: Dict[str, Any],
        *,
        allow: Optional[set] = None,
        deny: Optional[set] = None,
        timeout: Optional[float] = None,
        role: Optional[str] = None,
    ) -> Dict[str, Any]: ...


@runtime_checkable
class AgentsHelper(Protocol):
    """Agents helper. list / get / turn.

    An agent is a dict: ``qualified_id`` (``<bundle>.<agent>``, the id to
    pass to turn), ``agent_id`` (the bare id), ``bundle_id``,
    ``display_name``, ``description``, ``allowed_roles``, ``selectable``,
    ``aliases`` and its model and loop settings. get() returns the row
    list() has for the agent, or None only when the agent is absent.
    list() may fall back to local discovery after a command-transport
    failure.
    """

    def list(self, principal_roles: Optional[List[str]] = None) -> List[Dict[str, Any]]: ...

    def get(self, agent_id: str) -> Optional[Dict[str, Any]]: ...

    def turn(self, agent_id: str, messages: List[Any], *, context: Optional[Dict[str, Any]] = None,
             overrides: Optional[Dict[str, Any]] = None) -> Any:
        """A turn of the agent over ``messages``.

        ``context`` holds what you ask of the turn (``mode``, ``page_context``, ``handback_tools``,
        ``handback_tool_names``, ``max_tools``, ``continue_after_budget``, ``prefilled_tool_calls``);
        ``overrides`` its model (``model_provider``, ``model_name``, ``model_profile_name``,
        ``enable_thinking``, ``reasoning_effort``), ``temperature`` and lower limits (``max_cost_usd``,
        ``max_prompt_tokens``, ``max_model_calls``, each a positive number). Any other key is refused.
        """
        ...


@runtime_checkable
class ModelsHelper(Protocol):
    """Models helper. list / get / infer / stream.

    A model is a dict: ``provider``, ``name``, ``display_name``,
    ``capabilities`` (sorted), ``max_output_tokens`` and ``released_at``
    (ISO date or None). list() raises on infrastructure failure; an empty
    list means none exist. get() returns None only when the spec is absent.
    """

    def list(self, provider: Optional[str] = None) -> List[Dict[str, Any]]: ...

    def get(self, provider: str, name: str) -> Optional[Dict[str, Any]]: ...

    def infer(
        self,
        provider: str,
        model_name: str,
        messages: List[Any],
        *,
        model_settings: Optional[Dict[str, Any]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        stop: Any = None,
        enable_thinking: Optional[bool] = None,
        reasoning_effort: Optional[str] = None,
        tools: Optional[List[Any]] = None,
        request_context: Optional[Dict[str, Any]] = None,
        stream: bool = False,
    ) -> Any:
        """One completion (``core.model_inference``): a dict with ``content``, ``finish_reason`` and usage.

        The options are the model settings (``model_settings`` first, the
        named ones over it), the ``tools`` the model may call and the
        ``request_context``; None leaves one unset. An unknown keyword is a
        TypeError.
        """
        ...

    def stream(
        self,
        provider: str,
        model_name: str,
        messages: List[Any],
        *,
        model_settings: Optional[Dict[str, Any]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        stop: Any = None,
        enable_thinking: Optional[bool] = None,
        reasoning_effort: Optional[str] = None,
        tools: Optional[List[Any]] = None,
        request_context: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Streamed completion (``core.model_stream``): tokens go to the task stream; returns the final result.

        The options of ``infer``.
        """
        ...


@runtime_checkable
class WorkflowsHelper(Protocol):
    """Workflows helper. list / get / run / start / status / cancel.

    run() waits for the workflow's result. start() returns a run id at
    once; status(run_id) gives ``status`` (queued, executing, completed,
    failed, cancelled, ...) and, when done, ``result`` or ``error``;
    cancel(run_id) stops every step of the run at its next cancel check.
    status() and cancel() act only on runs the caller started (the same
    principal and the same bundle) and raise LookupError for any other.

    list() returns workflow ids; it raises on infrastructure failure and
    an empty list means none exist. get() returns the workflow as a dict
    (``workflow_id``, ``name``, ``description``, ``step_count``,
    ``source``, ``bundle_id``, ``input_parameters``, ``required_inputs``,
    ``use_for``, ``output_field``, ``presentation``), or None only when
    the workflow is absent.
    """

    def list(self) -> List[str]: ...

    def get(self, workflow_id: str) -> Optional[Dict[str, Any]]: ...

    def run(
        self,
        workflow_id: str,
        context: Optional[Dict[str, Any]] = None,
        *,
        workflow_name: Optional[str] = None,
        description: Optional[str] = None,
        max_parallel_steps: Optional[int] = None,
        enable_parallel_execution: Optional[bool] = None,
        retry_failed_steps: Optional[bool] = None,
        max_step_retries: Optional[int] = None,
        handback_tools: Optional[List[Dict[str, Any]]] = None,
        conversation_scope: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Run the workflow with ``context`` and wait for its result.

        The options are the run's settings (parallelism, step retries,
        ``handback_tools``, ``conversation_scope`` ``inherit`` or ``run``,
        ``metadata``); None keeps the default.
        """
        ...

    def start(
        self,
        workflow_id: str,
        context: Optional[Dict[str, Any]] = None,
        *,
        workflow_name: Optional[str] = None,
        description: Optional[str] = None,
        max_parallel_steps: Optional[int] = None,
        enable_parallel_execution: Optional[bool] = None,
        retry_failed_steps: Optional[bool] = None,
        max_step_retries: Optional[int] = None,
        handback_tools: Optional[List[Dict[str, Any]]] = None,
        conversation_scope: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Start the workflow without waiting (the options of ``run``); returns the run id."""
        ...

    def status(self, run_id: str) -> Dict[str, Any]: ...

    def cancel(self, run_id: str, *, reason: Optional[str] = None) -> Dict[str, Any]: ...


@runtime_checkable
class SchedulesHelper(Protocol):
    """Schedules helper. create / list / get / suspend / resume / cancel / delete.

    A schedule runs as the caller. ``run_as`` runs it as one of the bundle's
    own service principals instead: a name the bundle's manifest lists under
    ``run_as``, which is the bundle's name or a name under ``<bundle>/``. A
    principal that is not declared raises CommandExecutionError. Every
    method takes ``run_as``, so a bundle manages the schedules it created as
    a service principal.

    A bundle sees and changes only the schedules it created: list() returns
    them, get() returns None for any other, and a change to any other
    raises. cancel() keeps the schedule's record and never fires it again;
    delete() removes it. Changes raise on failure (a schedule that is not
    the caller's, or a status that does not allow the change).
    """

    def create(
        self,
        target_command_type: str,
        target_command_data: Dict[str, Any],
        schedule_type: str,
        *,
        run_as: Optional[str] = None,
        max_executions: Optional[int] = None,
        recurring_until: Optional[Any] = None,
        name: Optional[str] = None,
        scheduled_at: Optional[Any] = None,
        delay_seconds: Optional[int] = None,
        cron_expression: Optional[str] = None,
        interval_seconds: Optional[int] = None,
        timezone: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        priority: Optional[int] = None,
        max_retries: Optional[int] = None,
        schedule_context: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Schedule ``target_command_type``. ``max_executions`` stops a recurring
        schedule after that many runs, ``recurring_until`` (datetime or ISO 8601)
        after that time; ``cron_expression`` or ``interval_seconds`` set a
        recurring schedule's cadence, at most once a minute (an interval of at
        least 60, a cron of five fields; ``timezone``, an IANA name, is the zone a
        cron expression is read in; UTC when None), ``scheduled_at`` or ``delay_seconds`` a
        delayed one's time; ``name``, ``timeout_seconds``, ``priority``,
        ``max_retries`` and ``schedule_context`` are the run's; None keeps the
        default."""
        ...

    def list(self, *, run_as: Optional[str] = None, status: Optional[str] = None) -> List[Any]: ...

    def get(self, schedule_id: str, *, run_as: Optional[str] = None) -> Optional[Dict[str, Any]]: ...

    def suspend(self, schedule_id: str, *, run_as: Optional[str] = None) -> Dict[str, Any]: ...

    def resume(self, schedule_id: str, *, run_as: Optional[str] = None) -> Dict[str, Any]: ...

    def cancel(self, schedule_id: str, *, run_as: Optional[str] = None) -> Dict[str, Any]: ...

    def delete(self, schedule_id: str, *, run_as: Optional[str] = None) -> Dict[str, Any]: ...


@runtime_checkable
class CommandHandle(Protocol):
    """A command by its registered name: what ``commands.get`` returns.

    Pass a handle to do / join / apply / maybe / dispatch where you would
    pass a command function you imported, with the data as a dict. It is how
    a bundle calls a command of another bundle, whose code it cannot import.
    The worker that runs the command validates the data against ``schema``.
    """

    name: str
    description: str
    schema: Dict[str, Any]
    timeout_seconds: Optional[int]
    bundle_id: Optional[str]


@runtime_checkable
class CommandsHelper(Protocol):
    """Commands helper. list / get / run, by registered name.

    list() names the commands of ``core`` and of every bundle the tenant has.
    get() returns a handle for composition, or None when no command has the
    name. run(name, data) is do(get(name), data).
    """

    def list(self, bundle_id: Optional[str] = None) -> List[str]: ...

    def get(self, command_type: str) -> Optional[CommandHandle]: ...

    def run(
        self,
        command_type: str,
        data: Any,
        *,
        timeout_seconds: Optional[int] = None,
        priority: Optional[int] = None,
        max_retries: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """do(get(command_type), data) with the child's options (see ``do``)."""
        ...


@runtime_checkable
class ConversationsHelper(Protocol):
    """Conversations helper. list / get / clear / register / rename / search."""

    def list(
        self,
        limit: int = 100,
        agent_id: Optional[str] = None,
        surface_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]: ...

    def get(self, conversation_id: str, cursor: Optional[str] = None, page_size: int = 50) -> Dict[str, Any]:
        """One of the person's conversations: a page of ``history``, ``next_cursor``, ``counts`` and ``summary``.

        ``history`` is the newest ``page_size`` turns (1 to 200), oldest
        message first; pass the answer's ``next_cursor`` as ``cursor`` for
        the turns before them. ``next_cursor`` is None on the page that
        starts the conversation.

        Needs ``conversations: own`` for the conversation the command runs
        in, ``read`` for the person's others. ``summary`` is ``text``,
        ``sentences`` (each ``{"text", "fact_ids"}``) and ``summarized_at``
        (ISO 8601, UTC), or None before the conversation has gone quiet,
        with summaries off, or after "don't remember this chat".
        """
        ...

    def clear(self, conversation_id: str) -> Dict[str, Any]: ...

    def register(
        self,
        conversation_id: str,
        title: Optional[str] = None,
        agent_id: Optional[str] = None,
        surface_id: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    def rename(self, conversation_id: str, title: str) -> Dict[str, Any]: ...

    def search(
        self,
        query: str,
        *,
        limit: int = 5,
        since: Optional[Union[datetime, str]] = None,
        until: Optional[Union[datetime, str]] = None,
        include_current: bool = False,
        include_older: bool = False,
    ) -> ConversationSearchResult:
        """Passages from the person's own past conversations in this project.

        Needs ``conversations: read`` in the manifest. Returns a
        ``ConversationSearchResult`` (``motet_sdk.models``): ``results``,
        best first, each a ``ConversationMatch`` (``conversation_id``,
        ``title``, ``at``, ``date``, ``passages`` of ``speaker`` "you" |
        "agent" | "summary" and ``text``, and ``relevance`` for ordering
        within this result), and ``date_range`` (the window applied, or
        None). ``since`` / ``until`` (a datetime or ISO 8601 string, UTC
        without an offset) bound when it was said; without them, date words
        in ``query`` ("last week", "in August") put what was said then
        first (and bound it, for a query about what was said then: "what did
        we decide last week?"). The conversation the
        command runs in is left out unless ``include_current``. A
        conversation with no turn for 30 days is shelved: ``include_older``
        also compares every exchange of the person's shelved conversations
        with the query (a few seconds), which runs on its own when nothing
        else matches; ``older`` in the result says whether it ran, or which
        limit refused it (one at a time per person).
        """
        ...


@runtime_checkable
class VaultHelper(Protocol):
    """Vault helper. Identity is the current MotetContext.

    Do not pass tenant, principal, or a context object. None means the
    secret is absent.

    In a bundle's code, ``get_credential``, ``store_credential`` and
    ``delete_credential`` take a short name (``"api_key"``: letters,
    digits, ``_``, ``.``, ``-``, no ``:``) in the bundle's own space,
    which no other bundle can reach and which needs no declaration:
    ``scope="tenant"`` (the default) is one value for the tenant,
    ``scope="user"`` one value for the user running the command. A secret
    the manifest's ``secrets:`` declares is read the same way
    (``get_credential("api_key")`` returns ``{"value": "..."}``); a
    required one that is not set raises ``BundleSecretMissing``
    (``motet_sdk.bundle_credentials``), a ``LookupError`` naming it.

    The tenant's shared credentials are the values the organization
    stored in its vault for its bundles to share: a service's API key, a
    bearer token, a credential under a name it chose. They are read-only:
    ``get_shared_credential``, ``get_api_key`` and ``get_bearer_token``,
    for names the manifest's
    ``permissions.credentials`` declares. They are not people's accounts.
    No vault method reads a person's sign-in to a service or a token a
    person saved in their Lockbox: every one raises PermissionError for
    one (``oauth:tokens:…``, ``lockbox:entry:…``), whatever the manifest
    declares. To act as a person at a service, call an MCP server's tool
    (``motet.tools.execute("mcp.github.list_issues", {...})``), or use the
    person's entry in your own code with ``motet.lockbox.use(entry)``
    (``LockboxHelper``): either way only when the person has allowed it.

    Every method raises PermissionError for a platform credential (the
    platform's shared provider keys such as ``openai_api_key``, so
    ``get_api_key("openai")`` too, and ``platform:`` ids), a tenant
    encryption key (``encryption:tenant:…``), a tenant's own provider
    key (``provider:…``) or a person's own entry, whatever the manifest
    declares; call a model through the model commands instead. Code outside a bundle keeps the
    tenant's namespace and is refused a bundle's space (``bundle:…``).
    """

    def get_credential(
        self,
        credential_key: str,
        *,
        scope: Optional[str] = None,
        credential_type: Optional[str] = None,
        required_scopes: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """The value under ``credential_key`` (``scope="tenant"`` or ``"user"`` in a bundle), or None.

        ``credential_type`` (``api_key``, ``bearer_token``, ``oauth_token``,
        ``database_password``, ``ssh_key``, ``certificate``,
        ``service_account_key`` or ``custom``) checks the row's type;
        ``required_scopes`` names the scopes the read needs.
        """
        ...

    def store_credential(
        self,
        credential_key: str,
        credential_data: Dict[str, Any],
        *,
        scope: Optional[str] = None,
        credential_type: Optional[str] = None,
    ) -> bool:
        """Store ``credential_data`` under ``credential_key`` (``scope="tenant"`` or ``"user"`` in a bundle).

        ``credential_type`` (``custom`` by default; the values ``get_credential``
        lists) is the row's type.
        """
        ...

    def delete_credential(self, credential_key: str, *, scope: Optional[str] = None) -> bool:
        """Delete the value under ``credential_key`` (``scope="tenant"`` or ``"user"`` in a bundle)."""
        ...

    def get_shared_credential(
        self, name: str, *, credential_type: Optional[str] = None, required_scopes: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """A shared tenant credential the manifest's ``permissions.credentials`` declares (read-only), or None;
        ``credential_type`` and ``required_scopes`` as for ``get_credential``."""
        ...

    def get_api_key(self, service_name: str) -> Optional[str]:
        """The shared API key for ``service_name`` (``{service}_api_key``), or None when absent."""
        ...

    def get_bearer_token(self, service_name: str) -> Optional[str]:
        """A shared bearer token for ``service_name``, or None when absent."""
        ...


@runtime_checkable
class LockboxHelper(Protocol):
    """The Lockbox of the person the call runs as, for a tools bundle's code.

    ``use(entry)`` returns that person's entry (``LockboxEntry``: the
    value, the account, when it expires) when the manifest names the entry
    under ``permissions.entries``, ``config/exec.yaml`` declares the hosts
    the code reaches, and the person allowed this bundle in the project.
    Anything else raises: ``PermissionError`` when the bundle may not read
    the entry at all, ``motet_sdk.LockboxEntryUnavailable`` (with the
    entry's ``state``) when the person has to connect, allow or reconnect
    first, or when the call runs as no person. Let that one propagate in a
    person's turn: the platform shows them the card. Read the entry when
    you need it; nothing is kept between calls.
    """

    def use(self, entry: str) -> LockboxEntry:
        """The calling person's Lockbox entry ``entry`` for this bundle; raises when it cannot be used."""
        ...


@runtime_checkable
class StateHelper(Protocol):
    """The namespace's own key-value state, shared by its bundles. get / set / delete / keys.

    A value is JSON under a string key. ``scope`` names who shares it:
    ``"namespace"`` (every project in the tenant), ``"project"`` (one
    project, the default), ``"user"`` (one user in one project) or
    ``"conversation"`` (one conversation). The scope's ids come from the
    command's identity, so a key names only the value. The bundles of one
    namespace (a product's ``tools`` and ``app`` bundles) share its state;
    no scope is visible to another namespace.

    get() returns None when the key holds nothing. set() returns True when
    the value was stored; with ``if_absent=True`` it stores only when the key
    holds nothing, atomically, which makes a claim or a lock. A key is at
    most 512 characters and a value at most 256 KB of JSON
    (``motet_sdk.state_rules``); a larger one raises ValueError.
    ``"conversation"`` state always expires: without ``ttl_seconds`` it lasts
    30 days. A scope whose id the command lacks (no conversation, for
    example) raises ValueError.
    """

    def get(self, key: str, scope: str = "project") -> Any: ...

    def set(
        self,
        key: str,
        value: Any,
        ttl_seconds: Optional[int] = None,
        scope: str = "project",
        if_absent: bool = False,
    ) -> bool: ...

    def delete(self, key: str, scope: str = "project") -> bool: ...

    def keys(self, prefix: str = "", scope: str = "project") -> List[str]: ...


@runtime_checkable
class EventBus(Protocol):
    """The event bus. publish.

    publish() sends an event to the tenant's event channel; it is the same
    as ``motet.publish_event``. An event is a dict with ``kind`` and
    ``data``, and usually ``task_id``, ``source`` and ``timestamp``. A
    bundle publishes only ``{bundle}.*`` kinds (a kind without a dot is put
    under the bundle's name), and the runtime stamps ``event_id`` and
    ``provenance``. To receive events, use ``motet.observe_events``.
    """

    def publish(self, event: Dict[str, Any]) -> None: ...


@runtime_checkable
class ArtifactStore(Protocol):
    """The artifact store, bound to the command's tenant, project and user.

    put() returns the new artifact's id. get() returns the payload as it
    was stored (bytes, str or dict), and get_range() an inclusive byte
    range of it. None or False means the artifact does not exist or is not
    this identity's; infrastructure failure raises. ``kind`` is a string
    such as ``"user_upload"`` or ``"derived_text"``.
    """

    def put(
        self,
        payload: Union[Dict[str, Any], str, bytes],
        content_type: str = "application/json",
        metadata: Optional[Dict[str, Any]] = None,
        ttl_seconds: Optional[int] = None,
        kind: str = "unknown",
        source_artifact_id: Optional[str] = None,
    ) -> str: ...

    def get(self, artifact_id: str) -> Optional[Any]: ...

    def get_range(self, artifact_id: str, start: int, end: int) -> Optional[bytes]: ...

    def get_metadata(self, artifact_id: str) -> Optional[ArtifactMetadata]: ...

    def update_metadata(
        self, artifact_id: str, metadata_patch: Dict[str, Any]
    ) -> Optional[ArtifactMetadata]: ...

    def list(
        self,
        kind: Optional[str] = None,
        conversation_id: Optional[str] = None,
        source_artifact_id: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[ArtifactMetadata]: ...

    def delete(self, artifact_id: str) -> bool: ...

    def find_derived(self, source_artifact_id: str, kind: str) -> Optional[ArtifactMetadata]: ...


class MotetContext(Protocol):
    """
    Protocol for the context injected into distributed commands.

    Use this type for the second parameter of your command function so that
    IDEs and type checkers understand motet.*. The real implementation
    is provided by the Motet runtime.

    Resource helpers raise on infrastructure failure. Absence is data:
    an empty list or None means the item does not exist. tools.execute
    is the exception — tool-level failure is returned as an observation
    dict. Soft error handling uses motet.maybe(...).
    """

    # --- Context identifiers ---
    @property
    def task_id(self) -> str:
        """Current task identifier."""
        ...

    @property
    def conversation_id(self) -> str:
        """Current conversation identifier."""
        ...

    @property
    def command_id(self) -> str:
        """Current command identifier."""
        ...

    @property
    def tenant_id(self) -> str:
        """Tenant context."""
        ...

    @property
    def principal_id(self) -> str:
        """User/principal context."""
        ...

    @property
    def project_id(self) -> str:
        """The project inside the organization this command runs in."""
        ...

    @property
    def metadata(self) -> Dict[str, Any]:
        """Command metadata (e.g. model_provider, model_name)."""
        ...

    @property
    def stream_key(self) -> str:
        """Redis stream key for this command (streaming)."""
        ...

    # --- Resource access ---
    @property
    def state(self) -> StateHelper:
        """The bundle's key-value state. get()/set()/delete()/keys(), by scope."""
        ...

    @property
    def memory(self) -> MemoryHelper:
        """Memory helper: the person's and the project's facts. store() / recall() / forget()."""
        ...

    @property
    def tools(self) -> ToolsHelper:
        """Tools helper. execute()/get()/list(); use canonical tool names."""
        ...

    @property
    def agents(self) -> AgentsHelper:
        """Agents helper. list()/get()/turn()."""
        ...

    @property
    def models(self) -> ModelsHelper:
        """Models helper. list()/get()/infer()/stream()."""
        ...

    @property
    def workflows(self) -> WorkflowsHelper:
        """Workflows helper. list()/get()/run()."""
        ...

    @property
    def schedules(self) -> SchedulesHelper:
        """Schedules helper. create()/list()."""
        ...

    @property
    def commands(self) -> CommandsHelper:
        """Commands helper. list()/get()/run() for discovery and run-by-type."""
        ...

    @property
    def conversations(self) -> ConversationsHelper:
        """Conversations helper. list()/get()/clear()/register()/rename()/search()."""
        ...

    @property
    def vault(self) -> VaultHelper:
        """Vault helper. get_credential / store_credential / get_api_key."""
        ...

    @property
    def lockbox(self) -> LockboxHelper:
        """The calling person's Lockbox, for a tools bundle's code. use(entry)."""
        ...

    @property
    def events(self) -> EventBus:
        """Event bus. publish(); receive with observe_events()."""
        ...

    @property
    def artifact_store(self) -> ArtifactStore:
        """Artifact store for this identity. put/get/get_range/get_metadata/update_metadata/list/delete/find_derived."""
        ...

    @property
    def replaying(self) -> bool:
        """True while a resumable body is fast-forwarding its journal on re-entry.

        The runtime already skips ``stream_event`` / ``publish_event`` during
        replay; check this before any other side effect that must not repeat
        (external writes not routed through commands). Always False in
        non-resumable commands and on the first slice.
        """
        ...

    # --- Helpers ---
    def resolve_conversation_id(self, explicit_id: Optional[str] = None) -> str:
        """Resolve conversation ID (explicit override or context fallback)."""
        ...

    def log_fields(self, **extra: Any) -> Dict[str, Any]:
        """Standard logging fields for distributed context."""
        ...

    # --- Event observation ---
    def observe_events(
        self,
        event_types: Any,  # Set[str] at runtime
        callback: Any,     # Callable[[Any], None] at runtime
        priority: Optional[int] = None,
        custom_filter: Optional[Any] = None,
    ) -> Any:
        """Observe specific events during command execution (context manager).

        Needs ``events: observe`` covering every kind named. Unless the
        manifest declares ``observe_scope: tenant``, only events of the
        bundle's own commands and of the conversation or task the command
        runs in reach the callback.
        """
        ...

    # --- Streaming ---
    def ensure_stream(self, ttl_seconds: int = 3600, stream_key: Optional[str] = None) -> None:
        """Set the stream's TTL; later events from this context set the same TTL (one hour without it)."""
        ...

    def stream_event(self, event_type: str, stream_key: Optional[str] = None, **fields: Any) -> None:
        """Emit an event to the command stream."""
        ...

    def stream_token(self, token: str, stream_key: Optional[str] = None) -> None:
        """Stream an LLM token to the command stream."""
        ...

    def tool_output(self, text: str, stream: str = "stdout") -> None:
        """A running tool's live output, shown on its call's card (``stdout`` or ``stderr``); the model never sees it.

        Sent about every quarter second; a piece keeps its last 4 KiB and the
        call's output stops at 1 MiB. Outside a tool call it goes nowhere.
        """
        ...

    def publish_event(self, event: Dict[str, Any]) -> None:
        """Publish event to the event bus (``events: publish``; only ``{bundle}.*`` kinds)."""
        ...

    # --- Response helpers ---
    def add_warning(self, message: str) -> None:
        """Attach a non-fatal warning copied onto the command envelope."""
        ...

    @property
    def last_metadata(self) -> Optional[Any]:
        """Metadata from the most recent do / join / apply / maybe."""
        ...

    def dispatch(
        self,
        commands: List[Any],
        max_parallel: Optional[int] = None,
        *,
        timeout_seconds: Optional[int] = None,
        priority: Optional[int] = None,
        max_retries: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """Dispatch commands without waiting (fire-and-forget). Returns command IDs.

        ``timeout_seconds``, ``priority``, ``max_retries`` and ``metadata`` are
        the child's own; None keeps the runtime's default.
        """
        ...

    # --- Command composition ---
    def do(
        self,
        command: Any,
        data: Any,
        *,
        suspend: bool = False,
        command_template: Optional[Dict[str, Any]] = None,
        timeout_seconds: Optional[int] = None,
        priority: Optional[int] = None,
        max_retries: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Execute command and return unwrapped data, or raise on error.

        ``suspend=True`` (commands declared ``resumable=True`` only) releases
        the worker slot while the child runs; the body re-enters when the
        child completes, with this call returning the recorded result.
        ``timeout_seconds``, ``priority``, ``max_retries`` and ``metadata`` are
        the child's own; None keeps the runtime's default.
        """
        ...

    def join(
        self,
        command_data_pairs: List[Tuple[Any, Any]],
        *,
        raise_on_first_error: bool = True,
        suspend: bool = False,
        timeout_seconds: Optional[int] = None,
        priority: Optional[int] = None,
        max_retries: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> List[Any]:
        """Execute multiple commands in parallel; return list of unwrapped results.

        ``suspend=True`` (resumable commands only) releases the worker slot
        for the whole barrier and re-enters once every child has completed.
        ``timeout_seconds``, ``priority``, ``max_retries`` and ``metadata`` are
        the child's own; None keeps the runtime's default.
        """
        ...

    def apply(
        self,
        command: Any,
        inputs: List[Any],
        *,
        command_template: Optional[Dict[str, Any]] = None,
        batch_size: Optional[int] = None,
        suspend: bool = False,
        timeout_seconds: Optional[int] = None,
        priority: Optional[int] = None,
        max_retries: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> List[Any]:
        """Apply the same command to multiple inputs in parallel; returns unwrapped list.

        ``suspend=True`` (resumable commands only) releases the worker slot
        while the batch runs; ``batch_size`` is not applied on that path.
        ``timeout_seconds``, ``priority``, ``max_retries`` and ``metadata`` are
        the child's own; None keeps the runtime's default.
        """
        ...

    def maybe(
        self,
        command: Any,
        data: Any,
        *,
        suspend: bool = False,
        command_template: Optional[Dict[str, Any]] = None,
        timeout_seconds: Optional[int] = None,
        priority: Optional[int] = None,
        max_retries: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Optional[Any], Optional[Dict[str, Any]]]:
        """Execute command; return (data, error) tuple. No exception on failure.

        ``suspend=True`` (resumable commands only) releases the worker slot
        for the wait, exactly as it does for ``do``.
        ``timeout_seconds``, ``priority``, ``max_retries`` and ``metadata`` are
        the child's own; None keeps the runtime's default.
        """
        ...
