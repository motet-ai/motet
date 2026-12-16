"""
Motet - Command API exposure: who may run a core command through the execute route, and what a schedule runs

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-01

Description:
    ``POST /api/v1/commands/{command_type}/execute`` runs a command as its
    caller. Every core command is in exactly one of three groups here, and
    the route holds a caller to its group:

    - ``MEMBER_COMMANDS``: what any member of an organization may run there:
      model calls, tools, memory, conversations, artifacts, agents and
      workflows. Each still checks its own data (the caller's tenant,
      project and principal) on its worker.
    - ``PLATFORM_ONLY_COMMANDS``: the platform component (seat lifecycle,
      tenants, schedules, bundle deployment, admin reads), the two seat
      commands that run elsewhere (``core.claim_tenant_worker``,
      ``core.tenant_domain_list``) and the notice the platform sends a
      person's device (``core.device_notify``). Each has its own route with its own
      check (seats, tenants, schedules, deploy); through execute only a
      platform admin runs them.
    - ``RUNTIME_COMMANDS``: steps the runtime runs on its own behalf
      (join and apply coordinators, turn phases and resumes, handler
      delivery, derivations and indexing) and the platform's own probe of a
      seat (``core.loop_sample``). Only a platform admin runs them
      through execute, to debug.

    A core command in no group is refused to everyone but a platform admin,
    so a new command is not exposed until it is classified (the unit suite
    holds every registered core command to one group). Bundle commands are
    not core commands: their own targeting decides who runs them.

    A schedule is held to the same groups (``schedule_target_refusal``): its
    core target must be a member command, whoever makes the schedule. The
    platform worker sends a schedule's target under the schedule's
    organization with no gateway stamp, which the worker-side caller checks
    read as the platform acting for that organization; a platform or runtime
    command as a target would run where a seat that sent it itself is
    refused.

Dependencies:
    - motet.core.workers.components: ``PLATFORM_COMMANDS``, the platform component

Usage:
    from motet.core.commands.api_exposure import api_access, execute_refusal

    api_access("core.model_stream")            # "member"
    api_access("core.release_tenant_seats")    # "platform"
    reason = execute_refusal("core.worker_lifecycle", platform_admin=False)  # a sentence, or None
    reason = schedule_target_refusal("core.claim_tenant_worker")             # a sentence, or None

Notes:
    - The worker-side caller checks (``motet.core.tenancy.caller``) still
      run: this table keeps a member from reaching them through the generic
      route or a schedule, where "a tenant asking for itself" would
      otherwise pass.
    - ``schedule_target_refusal`` has no platform-admin exception: a
      schedule belongs to an organization, and its target runs there.
"""

from __future__ import annotations

from typing import FrozenSet, Optional

from motet.core.workers.components import PLATFORM_COMMANDS

MEMBER = "member"
PLATFORM = "platform"
RUNTIME = "runtime"

MEMBER_COMMANDS: FrozenSet[str] = frozenset({
    # agents and turns
    "core.agent_list",
    "core.agent_turn",
    # models
    "core.embedding_generation",
    "core.image_generation",
    "core.model_inference",
    "core.model_list",
    "core.model_stream",
    # analysis (model calls over the caller's text)
    "core.complexity_analysis",
    "core.context_analysis",
    "core.conversation_analysis",
    "core.intent_analysis",
    "core.tone_analysis",
    "core.user_profile_analysis",
    # tools
    "core.tool_discovery",
    "core.tool_execution",
    "core.tool_list",
    "core.transform",
    # memory, conversations, artifacts, retrieval
    "core.conversation_clear",
    # The owner's wake of a sleeping preview; the command refuses anyone but the preview's owner.
    "core.preview_wake",
    "core.conversation_get",
    "core.conversation_register",
    "core.conversation_rename",
    "core.conversation_search",
    "core.conversations_list",
    "core.artifact_share",
    "core.create_artifact",
    "core.memory_forget",
    "core.memory_recall",
    "core.memory_store",
    "core.rag_retrieve_context",
    # workflows
    "core.workflow_execution",
    "core.workflow_list",
    "core.workflow_runs_list",
})

PLATFORM_ONLY_COMMANDS: FrozenSet[str] = PLATFORM_COMMANDS | frozenset({
    "core.claim_tenant_worker",
    "core.device_notify",
    "core.tenant_domain_list",
})

RUNTIME_COMMANDS: FrozenSet[str] = frozenset({
    "core.agent_loop",
    "core.derive_office_embedded_images",
    "core.derive_pdf_page_images",
    "core.derive_upload_image",
    "core.derive_upload_text",
    "core.derive_video_transcript",
    "core.derive_video_visuals",
    "core.event_handler_invoke",
    "core.finalize_turn",
    "core.gather",
    "core.loop_sample",
    "core.map",
    "core.memory_after_turn",
    "core.memory_extract",
    "core.memory_index_exchange",
    "core.memory_summarize",
    "core.memory_vector_index",
    "core.ocr_embedded_image",
    "core.ocr_image_page",
    "core.page_context",
    "core.prepare_artifact_index",
    "core.prepare_context",
    "core.provider_key_check",
    "core.resume_agent_turn",
    "core.resume_subagent",
    "core.resume_workflow",
    "core.sync_user_workflow",
    "core.workflow_run_control",
})


def api_access(command_type: str) -> Optional[str]:
    """``member``, ``platform`` or ``runtime`` for a classified core command; None for any other."""
    name = str(command_type or "")
    if name in MEMBER_COMMANDS:
        return MEMBER
    if name in PLATFORM_ONLY_COMMANDS:
        return PLATFORM
    if name in RUNTIME_COMMANDS:
        return RUNTIME
    return None


def execute_refusal(command_type: str, *, platform_admin: bool) -> Optional[str]:
    """Why the caller may not run ``command_type`` through the execute route, or None when it may.

    A non-core command (a bundle's) is not decided here.
    """
    name = str(command_type or "")
    if platform_admin or not name.startswith("core."):
        return None
    access = api_access(name)
    if access == MEMBER:
        return None
    if access == PLATFORM:
        return f"{name} is a platform command: it runs through its own route, or for a platform admin"
    if access == RUNTIME:
        return f"{name} is a step the runtime runs on its own behalf; only a platform admin runs it here"
    return f"{name} is not open to callers of this route"


def schedule_target_refusal(command_type: str) -> Optional[str]:
    """Why a schedule may not run the core command ``command_type``, or None when it may.

    Only a member command is a schedule's core target, for every maker: a
    seat's request, the API, an agent's tool, a bundle's declared schedule.
    A non-core command (a bundle's) is not decided here.
    """
    name = str(command_type or "")
    if not name.startswith("core."):
        return None
    access = api_access(name)
    if access == MEMBER:
        return None
    if access == PLATFORM:
        why = "it is a platform command"
    elif access == RUNTIME:
        why = "it is a step the runtime runs on its own behalf"
    else:
        why = "it is not open to callers"
    return (f"{name} cannot be scheduled: a schedule runs what a member of the organization may run "
            f"(an agent turn, a tool, a workflow, a model call), and {why}")


__all__ = [
    "MEMBER",
    "MEMBER_COMMANDS",
    "PLATFORM",
    "PLATFORM_ONLY_COMMANDS",
    "RUNTIME",
    "RUNTIME_COMMANDS",
    "api_access",
    "execute_refusal",
    "schedule_target_refusal",
]
