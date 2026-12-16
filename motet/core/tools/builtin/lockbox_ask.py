"""
Motet - Lockbox connect tool

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-23

Description:
    Built-in tool ``core.lockbox_ask``: connect a service to the calling
    person's Lockbox from chat ("log in to Google Workspace", "connect my
    GitHub"). It asks the lockbox for the entry's state
    (``Lockbox.state``, for the installed server that would use it) and
    answers one of two things. When the entry can be used, it says so, with
    the account it acts as. Otherwise it answers ``auth_required`` with the
    card's fields (``auth_card_fields``), so the chat shows the one action
    that fixes it: a token field for a service that takes a token, the
    sign-in for one that takes a sign-in, Allow when the entry is there
    and this project's use of it is not yet allowed, Reconnect when it
    stopped working. The tool never receives or returns a token.

    With ``for_code`` the request is for the agent's own code in this
    chat's workspace (a CLI such as ``gh`` said it is not logged in). The
    use asked about is then the chat's own (or the person's own workspace
    attached to it), and the card's one action also gives that chat's
    code the entry, read only: a token field that saves and allows in one
    step, or Give access when the entry is already there. A service no
    workspace can use, and a project that does not let members give
    agents' own code their accounts, are answered in words with no card.
    With ``access`` ``write`` (a command was refused for its level) and the
    entry in use read only, the card raises that code's own use instead
    (``raise_card``): one button, Allow read and write for this chat (or
    this workspace), and a message that says what read and write lets the
    agent do as the person. Only the person's click writes the level,
    through the uses route; a chat that holds the entry through the use for
    all chats is raised on its own, and a schedule's fire is answered in
    words.

    With ``for_schedule`` the request is for one of the person's own
    schedules: code in that schedule's runs uses no account of a person
    until the person allows that schedule. The card's one action allows
    it, read only or read and write, and names the schedule. The use asked
    about is the schedule's (``schedule:{id}``); it is allowed for what the
    schedule runs, so a schedule approved for something else it ran is
    asked for again: its card carries the reason ``schedule_changed`` and
    says the schedule changed, whatever the entry's state, since its
    Allow or a token saved from it approves what the schedule runs now.
    The schedule is the caller's own only when they created it in the
    call's project (``requests.own_schedule``, asked of the platform with
    ``own``): a schedule with no creator raises no card.

    With ``for_skill`` the request is for an activated skill whose
    commands act as the person at the service (its bundle's credential
    names the entry). The use asked about is the bundle's
    (``bundle:{id}``): the card connects the service, or allows the
    bundle, and says who published it, the hosts it acts as the person
    at and the level its installed version declares. A skill that is not
    in the turn, or whose bundle names no credential for the entry, is
    answered in words with no card. When the bundle is allowed and the
    person's sign-in does not hold a scope it needs (``needs_scopes``),
    the card names the missing scopes and offers Reconnect for the ones
    the service's sign-in offers (``required_scopes``); it says of any
    other that the sign-in does not offer it (``scopes_not_offered``).
    ``scopes_card`` builds that card for a skills bundle and for a tools
    bundle whose ``permissions.entries`` mapping names the scopes (the
    bundle seat answers a tool call with it).

    A use the organization narrows (``lockbox_services.Narrowing``: the
    service is not offered here, or not for the agent's own code, or not
    for skills) is answered with a card that says the organization does
    not allow it and has no action (``narrowed_card``): nothing the person
    connects or allows changes that answer.

Dependencies:
    - motet.core.tools.builtin.lockbox_entries: who the call runs as, the known entries, the entry a name means
    - motet.core.security.lockbox: state and describe
    - motet.core.commands.builtin.auth_handler: auth_card_fields, the one list of the card's fields
    - motet.core.security.lockbox_bundles, motet.core.skills.turn_skills: a skill's bundle as a consumer of an
      entry, and the turn's skills
    - motet.core.execution.workspace_exec: the workspace this chat's code runs in, and what it was given
    - motet.core.security.lockbox_services: the services a workspace's code can use (their proxy parts), the
      scopes a service's sign-in offers, and the organization's narrowing words
    - motet.core.workers.platform_request, motet.core.commands.builtin.schedule: the caller's schedule, which the
      platform holds
    - motet.core.utils.async_helpers: Safe async execution in sync tool context

Usage:
    User: "Connect my GitHub"
    Tool: core.lockbox_ask(service_id="github")
    -> {"auth_required": True, "state": "needs_connection", "kind": "token", "entry": "github", ...}

    Agent, after ``gh pr list`` said it is not logged in:
    Tool: core.lockbox_ask(service_id="github", for_code=True)
    -> {"auth_required": True, "state": "needs_consent", "consumer": "conversation:c1", ...}

    Agent, after making a schedule whose work runs ``gh``:
    Tool: core.lockbox_ask(service_id="github", for_schedule="6f1c...")
    -> {"auth_required": True, "state": "needs_consent", "consumer": "schedule:6f1c...", ...}

Notes:
    - A stored entry that is there and does not open reads as
      ``needs_reconnect``: the new sign-in or token replaces it.
    - A vault that cannot be read raises (``VaultUnavailable``): the call
      can be retried, and an entry that was only unreachable is never sent
      through a connect that would replace it.
    - A call that runs as no person is answered with an error.
"""

from typing import Any, Dict, List, Literal, Optional, Sequence
from urllib.parse import urlencode

import structlog
from pydantic import BaseModel, Field

from ..registry import ToolRegistry
from .lockbox_entries import caller, describe, find_entry, held_as, known_entries

logger = structlog.get_logger(__name__)


class Params(BaseModel):
    """Schema for the Lockbox connect tool."""

    service_id: str = Field(
        ...,
        description="The service to connect: an entry or server id from core.lockbox_list "
                    "(e.g. 'github', 'google_workspace')",
    )
    for_code: bool = Field(
        default=False,
        description="Set true when code you run in this chat's workspace needs the user's account for the "
                    "service: a command-line program such as gh or git said it is not logged in, or a request "
                    "was refused for lacking a credential. The user is then asked to let this chat's code use "
                    "the account, read only. Leave it false to connect a service for its tools.",
    )
    access: Literal["read", "write"] = Field(
        default="read",
        description="With for_code: set \"write\" when a command this chat's code ran was refused because the "
                    "account is read only there (network_refused with reason access_level). The user is then asked "
                    "whether this chat's code may also change things as them; only their own click allows it. "
                    "Leave it \"read\" otherwise.",
    )
    for_schedule: Optional[str] = Field(
        default=None,
        description="The schedule_id of one of the user's own schedules whose runs need the user's account for "
                    "the service in code (its work runs gh or git, say). Code in a scheduled run uses no account "
                    "until the user allows that schedule; the user is then asked to allow it, read only or read "
                    "and write. Ask only when the schedule's work needs the account.",
    )
    for_skill: Optional[str] = Field(
        default=None,
        description="The skill_id of an activated skill whose commands act as the user at the service with the "
                    "user's own account (core.activate_skill said the account is not ready, or a command in the "
                    "skill's workspace was refused for it). The user is then asked to connect the service or to "
                    "allow that skill's bundle to use it. Ask only when the skill's work needs the account.",
    )


def _card_message(name: str, state: str, kind: str) -> str:
    """What the card says for one state of the entry, in one line: what happened, or what allowing does."""
    if state == "needs_consent":
        return f"Your {name} account is connected. This lets this tool use it in this project."
    if state == "needs_reconnect":
        if kind == "token":
            return f"Your {name} token stopped working. Paste a new one to continue."
        return f"Your {name} sign-in stopped working. Sign in again to continue."
    if kind == "token":
        return f"Paste a {name} token of your own to continue."
    return f"Sign in to {name} to continue."


def _new_token(name: str, state: str) -> str:
    """The start of a line that asks for a token: a new one for an entry that stopped working."""
    if state == "needs_reconnect":
        return f"Your {name} token stopped working. Paste a new one"
    return f"Paste a {name} token of your own"


def _code_message(name: str, reaches: str, state: str, kind: str, where: str) -> str:
    """What the card says when the agent's own code asks for the entry, in one line; ``where`` is "this chat" or
    "this workspace". What giving access exposes is the card's own "What this allows"."""
    if state == "needs_consent":
        return f"The agent's code in {where} could then use {reaches} as you, read only."
    if kind != "token":
        # A sign-in makes the entry; the code is given it afterwards, from the Workspace view or the agent's next ask.
        again = " again" if state == "needs_reconnect" else ""
        return f"Sign in to {name}{again} first, then give {where} access from its Workspace view."
    return f"{_new_token(name, state)} and the agent's code in {where} can use {reaches} as you, read only."


def _use_card(entry: str, name: str, state: str, kind: str, reason: str, consumer: str, message: str,
              **more: Any) -> Dict[str, Any]:
    """The card's fields when something other than a server asks for ``entry``: ``consumer`` is the use the card
    allows, ``message`` what it says, ``more`` what only that kind of use adds."""
    from motet.core.commands.builtin.auth_handler import auth_card_fields
    from motet.core.security.lockbox_services import REASON_SERVICE_CHANGED, service_changed_words

    if reason == REASON_SERVICE_CHANGED:
        # Allowed before the organization changed where its service sends the credential: the person answers again.
        message = f"{service_changed_words(name)}, so it asks you again. {message}"
    return auth_card_fields({
        "service_id": entry, "display_name": name, "entry": entry, "kind": kind, "state": state, "reason": reason,
        "consumer": consumer, "required_scopes": [], "message": message, **more,
    })


def code_card(entry: str, name: str, state: str, kind: str, reason: str, consumer: str, *,
              tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """The card's fields when the agent's own code asks for ``entry``: ``consumer`` is the use the card gives."""
    from motet.core.execution.workspace_entries import reaches
    from motet.core.security.lockbox_services import proxy_parts
    from motet.core.security.lockbox_uses import code_place

    return _use_card(entry, name, state, kind, reason, consumer,
                     _code_message(name, reaches(proxy_parts(tenant_id)[entry]), state, kind, code_place(consumer)))


def narrowed_card(entry: str, name: str, kind: str, reason: str, consumer: str) -> Dict[str, Any]:
    """The card's fields when the organization narrows the service so that ``consumer`` may not use it (``reason``
    is one of ``lockbox_services.NARROWING_REASONS``): it says so, and has no action."""
    from motet.core.security.lockbox import STATE_NEEDS_CONSENT
    from motet.core.security.lockbox_services import REASON_NOT_PROJECTED, narrowing_words

    if reason == REASON_NOT_PROJECTED:
        # Not a refusal: the organization's settings are being read again, and the use waits for them.
        return _use_card(entry, name, STATE_NEEDS_CONSENT, kind, reason, consumer,
                         f"{narrowing_words(reason, name)}. Ask the agent to try again then.")
    return _use_card(entry, name, STATE_NEEDS_CONSENT, kind, reason, consumer,
                     f"{narrowing_words(reason, name)}. Nothing you connect or allow changes that; an admin of "
                     "your organization decides it.")


def _raise_message(name: str, reaches: str, where: str, through_all_chats: bool) -> str:
    """What the card says, in one line, when the agent's code in ``where`` holds the entry read only and asks to
    change things. The risk is the card's own "What this allows"."""
    alone = " Your other chats stay read only." if through_all_chats else ""
    return (f"A command it ran needs to change something on {name}. With read and write, the agent's code in "
            f"{where} can push, merge, comment or delete as you.{alone}")


def raise_card(entry: str, name: str, consumer: str, *, through_all_chats: bool = False,
               tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """The card's fields when the agent's own code holds ``entry`` read only and asks for read and write.

    ``consumer`` is the chat's own use (or the attached workspace's),
    which the card's one action writes at ``write`` through the uses
    route: only the person's click raises a level. ``through_all_chats``
    says the chat holds the entry through the use for all the person's
    chats, which stays read only.
    """
    from motet.core.commands.builtin.auth_handler import STATE_NEEDS_CONSENT
    from motet.core.execution.workspace_entries import reaches
    from motet.core.security.lockbox_services import proxy_parts
    from motet.core.security.lockbox_uses import ACCESS_WRITE, REASON_ACCESS_LEVEL, code_place

    return _use_card(entry, name, STATE_NEEDS_CONSENT, "", REASON_ACCESS_LEVEL, consumer,
                     _raise_message(name, reaches(proxy_parts(tenant_id)[entry]), code_place(consumer),
                                    through_all_chats),
                     access=ACCESS_WRITE)


def _schedule_message(name: str, reaches: str, title: str, state: str, kind: str, changed: bool) -> str:
    """What the card says, in one line, when one schedule asks for the entry; ``title`` is what the schedule is
    called. That nobody watches a run is said on the card; what that means is its "What this allows"."""
    was = f"Your schedule {title} changed since you allowed it."
    if state == "needs_consent":
        why = f"Your schedule {title} changed since you allowed it" if changed else f"Your schedule {title} needs it"
        return f"{why}: {reaches} would act as you in its runs, with nobody watching."
    if kind != "token":
        again = " again" if state == "needs_reconnect" else ""
        return f"Sign in to {name}{again} first, then ask again to allow your schedule {title}."
    # A token saved from this card allows the schedule for what it runs now, so a changed one is said first.
    return (f"{was + ' ' if changed else ''}{_new_token(name, state)} and your schedule {title} can use {reaches} "
            "as you in its runs, read only.")


def schedule_card(entry: str, name: str, state: str, kind: str, reason: str, consumer: str,
                  title: str, *, tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """The card's fields when one of the person's schedules asks for ``entry``: ``consumer`` is the schedule's use."""
    from motet.core.execution.workspace_entries import reaches
    from motet.core.security.lockbox_services import proxy_parts

    return _use_card(entry, name, state, kind, reason, consumer,
                     _schedule_message(name, reaches(proxy_parts(tenant_id)[entry]), title, state, kind,
                                       reason == REASON_SCHEDULE_CHANGED))


#: Why a schedule that was allowed is asked for again: what it runs is no longer what the person allowed.
REASON_SCHEDULE_CHANGED = "schedule_changed"
#: The installed version of a skills bundle declares more than the person allowed (``lockbox.REASON_BUNDLE_ASKS_MORE``).
REASON_BUNDLE_ASKS_MORE = "bundle_asks_more"


def _skill_message(name: str, bundle: str, level: str, state: str, kind: str, asks_more: bool) -> str:
    """What the card says, in one line, when a skill's bundle asks for the entry; ``level`` is "read only" or "read
    and write". That its scripts never see the token is the card's "What this allows"."""
    if state == "needs_consent":
        if asks_more:
            return f"{bundle}'s skills now ask to act as you at {name}, {level}: more than you allowed."
        return f"{bundle}'s skills would act as you at {name}, {level}."
    if kind != "token":
        # A sign-in makes the entry; the bundle is allowed afterwards, from the next prompt or the Lockbox.
        again = " again" if state == "needs_reconnect" else ""
        return f"Sign in to {name}{again} first, then allow {bundle}'s skills here or in your Lockbox."
    return f"{_new_token(name, state)} and {bundle}'s skills can use it as you, {level}."


def _scopes_message(name: str, bundle: str, kind: str, reason: str, offered: Sequence[str],
                    absent: Sequence[str], *, skills: bool = True) -> str:
    """What the card says when a bundle needs scopes the person's entry does not hold: ``offered`` are the ones a
    reconnect can ask for, ``absent`` the ones the service's sign-in does not offer. ``skills`` words it for a
    skills bundle's skills; otherwise for a tools bundle, by its name."""
    from motet.core.security.lockbox import REASON_SCOPES_NOT_RECORDED

    if not skills:
        return _tools_scopes_message(name, bundle, kind, reason, offered, absent)
    if kind == "token" and not offered:
        return (f"{bundle}'s skills need {', '.join(absent)} from {name}, and a {name} token has no scopes, so "
                "they cannot use it. Their publisher has to change that.")
    said: List[str] = []
    if offered:
        scopes = ", ".join(offered)
        said.append(f"Your {name} sign-in does not record what it was granted, so {bundle}'s skills cannot rely on "
                    f"it for {scopes}. Reconnect to grant that." if reason == REASON_SCOPES_NOT_RECORDED else
                    f"{bundle}'s skills need {scopes} from {name}, and your sign-in does not hold that. Reconnect "
                    "to grant it.")
    if absent:
        who = "They also need" if offered else f"{bundle}'s skills need"
        said.append(f"{who} {', '.join(absent)}, which the {name} sign-in does not offer, so reconnecting cannot add "
                    "it and they cannot run without it.")
    return " ".join(said)


def _tools_scopes_message(name: str, bundle: str, kind: str, reason: str, offered: Sequence[str],
                          absent: Sequence[str]) -> str:
    """``_scopes_message`` for a tools bundle, which acts as the person through its own code."""
    from motet.core.security.lockbox import REASON_SCOPES_NOT_RECORDED

    if kind == "token" and not offered:
        return (f"{bundle} needs {', '.join(absent)} from {name}, and a {name} token has no scopes, so {bundle} "
                "cannot use it. Its publisher has to change that.")
    said: List[str] = []
    if offered:
        scopes = ", ".join(offered)
        said.append(f"Your {name} sign-in does not record what it was granted, so {bundle} cannot rely on it for "
                    f"{scopes}. Reconnect to grant that; what the sign-in already allows is kept."
                    if reason == REASON_SCOPES_NOT_RECORDED else
                    f"{bundle} needs {scopes} from {name}, and your sign-in does not hold that. Reconnect to grant "
                    "it; what the sign-in already allows is kept.")
    if absent:
        who = "It also needs" if offered else f"{bundle} needs"
        said.append(f"{who} {', '.join(absent)}, which the {name} sign-in does not offer, so reconnecting cannot add "
                    f"it and {bundle} cannot do this without it.")
    return " ".join(said)


def scopes_card(entry: str, name: str, kind: str, reason: str, bundle_id: str, missing: Sequence[str], *,
                skills: bool, tenant_id: Optional[str] = None, **facts: Any) -> Dict[str, Any]:
    """The card's fields when a bundle the person allowed needs scopes their ``entry`` does not hold
    (``needs_scopes``): the card's Reconnect asks for those of ``missing`` the service's sign-in offers
    (``required_scopes``), and the sign-in keeps what it holds; the others are ``scopes_not_offered`` and, with
    none to ask for, the card has no action. ``skills`` words the card for a skills bundle; ``facts`` are what
    that kind of use adds. A skill's card (``skill_card``) and a tools bundle's tool call
    (``CallServicer.auth_required``) are both built here."""
    from motet.core.security.lockbox import STATE_NEEDS_SCOPES
    from motet.core.security.lockbox_services import scopes_on_offer
    from motet.core.security.lockbox_templates import KIND_SIGN_IN
    from motet.core.security.lockbox_uses import bundle_consumer

    offered, absent = scopes_on_offer(entry, missing, tenant_id)
    adds = urlencode({"add_scopes": list(offered)}, doseq=True)
    # Only a sign-in can be granted a scope, whatever the entry is now.
    return _use_card(
        entry, name, STATE_NEEDS_SCOPES, KIND_SIGN_IN if offered else kind, reason, bundle_consumer(bundle_id),
        _scopes_message(name, bundle_id, kind, reason, offered, absent, skills=skills), **facts,
        required_scopes=list(offered), missing_scopes=list(missing), scopes_not_offered=list(absent),
        **({"authorization_endpoint": f"/api/v1/oauth/{entry}/initiate?{adds}"} if offered else {}))


def skill_card(entry: str, name: str, state: str, kind: str, reason: str, bundle: Any,
               missing: Sequence[str] = (), *, tenant_id: Optional[str] = None) -> Dict[str, Any]:
    """The card's fields when a skill's bundle asks for ``entry``.

    ``bundle`` is the bundle as a consumer of the entry
    (``lockbox_bundles.AskingBundle``): the card says who published it,
    where it acts as the person and the level its installed version
    declares. ``missing`` are the scopes the entry does not hold, for
    ``needs_scopes`` (``scopes_card``).
    """
    from motet.core.security.lockbox import STATE_NEEDS_SCOPES
    from motet.core.security.lockbox_uses import bundle_consumer, level_words

    facts: Dict[str, Any] = {"bundle_type": "skills", "publisher": bundle.publisher, "hosts": list(bundle.hosts),
                             "access": bundle.access}
    if state == STATE_NEEDS_SCOPES:
        return scopes_card(entry, name, kind, reason, bundle.bundle_id, missing, skills=True, tenant_id=tenant_id,
                           **facts)
    return _use_card(
        entry, name, state, kind, reason, bundle_consumer(bundle.bundle_id),
        _skill_message(name, bundle.bundle_id, level_words(bundle.access), state, kind,
                       reason == REASON_BUNDLE_ASKS_MORE), **facts)


def _state_for(who: Any, entry: str, consumer: str) -> Any:
    """What ``consumer`` could do with the caller's ``entry`` now (``Lockbox.state``)."""
    from motet.core.security.lockbox import get_lockbox

    from ...utils.async_helpers import run_async_safe

    return run_async_safe(get_lockbox().state(entry, who.tenant_id, who.project_id, who.principal_id, consumer))


def _asks(event: str, who: Any, entry: str, service: Dict[str, Any], takes_token: bool, consumer: str, state: str,
          kind: str, reason: str, card: Any) -> Dict[str, Any]:
    """The ``auth_required`` answer for a use that cannot use the entry now, logged as ``event``.

    ``card(state, kind)`` gives the card's fields. A service with no
    entry yet takes what its template says (``takes_token``), and an
    answer with no reason names none. A use the organization narrows gets
    ``narrowed_card`` in place of ``card``.
    """
    from motet.core.commands.builtin.auth_handler import KIND_SIGN_IN, KIND_TOKEN
    from motet.core.security.lockbox import STATE_NEEDS_CONNECTION
    from motet.core.security.lockbox_services import NARROWING_REASONS

    kind = kind or (KIND_TOKEN if takes_token else KIND_SIGN_IN)
    logger.info(event, entry=entry, state=state, kind=kind, consumer=consumer, reason=reason,
                principal_id=who.principal_id, tenant_id=who.tenant_id, project_id=who.project_id)
    if reason in NARROWING_REASONS:
        name = str(service.get("title") or entry)
        card = lambda _state, kind: narrowed_card(entry, name, kind, reason, consumer)  # noqa: E731
    answer = {"auth_required": True, **card(state or STATE_NEEDS_CONNECTION, kind),
              "description": str(service.get("description") or "")}
    if not reason:
        del answer["reason"]
    return answer


def _no_part(name: str, where: str, tenant_id: Optional[str]) -> Dict[str, Any]:
    """The answer for an entry no workspace's proxy can add to a request; ``where`` is the code that asked."""
    from motet.core.security.lockbox_services import proxy_parts

    return {"connected": False, "error": (
        f"Code in {where} cannot use {name}: only {', '.join(sorted(proxy_parts(tenant_id)))} can be used that way. "
        f"Use {name}'s tools instead, and do not ask the user for a token.")}


def _for_skill(who: Any, entry: str, service: Dict[str, Any], takes_token: bool, skill_id: str) -> Dict[str, Any]:
    """The answer when an activated skill's commands need the person's entry."""
    from motet.core.commands.context import get_motet_context_optional
    from motet.core.distributed.redis_manager import get_sync_redis_client
    from motet.core.security.lockbox import STATE_CONNECTED, STATE_NOT_A_PERSON
    from motet.core.security.lockbox_bundles import asking_bundle
    from motet.core.security.lockbox_uses import bundle_consumer, level_words
    from motet.core.skills.turn_skills import SkillRefused, turn_skills_for

    name = str(service["title"])
    motet = get_motet_context_optional()
    try:
        # A skill of this turn, as the skill tools resolve one: the model names it and never a bundle.
        rec = turn_skills_for(motet).resolve(skill_id) if motet is not None else None
    except SkillRefused as refused:
        return {"connected": False, "error": f"No skill {skill_id} to ask for: {refused}"}
    if rec is None or not rec.bundle_id:
        return {"connected": False, "error": f"The skill {skill_id} is not a bundle's, so it uses no account."}
    bundle = asking_bundle(get_sync_redis_client("lockbox_bundles"), who.tenant_id, rec.bundle_id, entry)
    if not bundle.ok or not bundle.skills:
        why = bundle.refusal or f"{rec.bundle_id} is not a skills bundle"
        return {"connected": False, "error": (
            f"The skill {skill_id} does not use {name} as the user: {why}. Do not ask the user for a token.")}
    consumer = bundle_consumer(bundle.bundle_id)
    asked = _state_for(who, entry, consumer)
    state, kind, reason = asked.state, asked.kind, asked.reason
    if state == STATE_NOT_A_PERSON:
        return _not_a_person(reason)
    if state == STATE_CONNECTED:
        logger.info("lockbox_skill_already_allowed", entry=entry, consumer=consumer,
                    principal_id=who.principal_id, tenant_id=who.tenant_id)
        return {"connected": True, "service_id": entry, "entry": entry, "display_name": name, "consumer": consumer,
                "message": (f"The user allowed {bundle.bundle_id}'s skills to use {name} as them, "
                            f"{level_words(asked.access or bundle.access)}. Nothing more to do: run the skill's "
                            "command again.")}
    return _asks("lockbox_skill_card", who, entry, service, takes_token, consumer, state, kind, reason,
                 lambda state, kind: skill_card(entry, name, state, kind, reason, bundle, asked.missing_scopes,
                                                tenant_id=who.tenant_id))


def _own_schedule(who: Any, schedule_id: str) -> Optional[Dict[str, Any]]:
    """The caller's own schedule as the platform lists it (its name, what it runs, the digest of that), or None.

    The platform holds the schedules; a seat asks it, as the schedule
    tools do, with ``own``: the schedule is listed only when the caller
    created it in the call's project (``requests.own_schedule``), so a
    schedule with no creator raises no card.
    """
    from ...commands.builtin.schedule import schedule_list
    from ...commands.command_data_classes import ScheduleListData
    from ...workers.platform_request import ask_platform

    listing = ask_platform(schedule_list, ScheduleListData(schedule_id=schedule_id, include_metadata=False, own=True),
                           tenant_id=who.tenant_id, project_id=who.project_id, principal_id=who.principal_id)
    found = (listing or {}).get("schedules") or []
    return dict(found[0]) if found and isinstance(found[0], dict) else None


def _for_schedule(who: Any, entry: str, service: Dict[str, Any], takes_token: bool, schedule_id: str) -> Dict[str, Any]:
    """The answer when code in one of the person's schedules needs their entry in its runs."""
    from motet.core.execution.workspace_entries import reaches
    from motet.core.security import lockbox_uses as uses
    from motet.core.security.lockbox import STATE_CONNECTED, STATE_NEEDS_CONSENT, STATE_NOT_A_PERSON
    from motet.core.security.lockbox_services import NARROWING_REASONS, proxy_part

    name = str(service["title"])
    part = proxy_part(entry, who.tenant_id)
    if part is None:
        return _no_part(name, "a scheduled run", who.tenant_id)
    try:
        schedule = _own_schedule(who, schedule_id)
    except Exception as exc:
        logger.error("lockbox_schedule_not_read", schedule_id=schedule_id, tenant_id=who.tenant_id,
                     principal_id=who.principal_id, error=str(exc), error_type=type(exc).__name__, exc_info=True)
        return {"connected": False, "error": f"The schedule could not be read ({exc}). Try again."}
    if schedule is None:
        return {"connected": False, "error": (
            f"There is no schedule {schedule_id} of the user's in this project. core.scheduled_commands_list "
            "shows theirs.")}
    title = f'"{schedule.get("name")}"' if schedule.get("name") else schedule_id
    consumer = uses.schedule_consumer(schedule_id)
    asked = _state_for(who, entry, consumer)
    state, kind, reason = asked.state, asked.kind, asked.reason
    if state == STATE_NOT_A_PERSON:
        return _not_a_person(reason)
    if reason in NARROWING_REASONS:
        return _asks("lockbox_schedule_card", who, entry, service, takes_token, consumer, state, kind, reason,
                     lambda state, kind: {})
    target = str(schedule.get("target") or "")
    # Allowed, for something else it ran: whatever the entry's state, the card says so and its answer approves
    # what the schedule runs now (the API refuses one that does not say it).
    changed = uses.approval_changed(
        uses.record(who.tenant_id, entry, who.project_id, who.principal_id, consumer), target)
    if state == STATE_CONNECTED:
        level = uses.schedule_use(who.tenant_id, entry, who.project_id, who.principal_id, schedule_id, target)
        if level is not None:
            logger.info("lockbox_schedule_already_allowed", entry=entry, consumer=consumer,
                        principal_id=who.principal_id, tenant_id=who.tenant_id)
            return {"connected": True, "service_id": entry, "entry": entry, "display_name": name,
                    "consumer": consumer,
                    "message": (f"The user allowed schedule {title} to use {reaches(part)} as them in its runs, "
                                f"{uses.level_words(level)}. Nothing more to do.")}
        # Switched off, or allowed for something else it ran: the person is asked for what it runs now.
        state = STATE_NEEDS_CONSENT
    if changed:
        reason = REASON_SCHEDULE_CHANGED
    return _asks("lockbox_schedule_card", who, entry, service, takes_token, consumer, state, kind, reason,
                 lambda state, kind: schedule_card(entry, name, state, kind, reason, consumer, title,
                                                   tenant_id=who.tenant_id))


def _not_a_person(reason: str) -> Dict[str, Any]:
    return {"connected": False, "error": "Only a signed-in person has a Lockbox, and this call does not "
                                         f"run as one ({reason or 'no person'})."}


def _for_code(who: Any, entry: str, service: Dict[str, Any], takes_token: bool, access: str = "read") -> Dict[str, Any]:
    """The answer when the agent's own code in this chat's workspace needs the person's entry.

    ``access`` is ``write`` when a command was refused for its level: a
    use that is in force read only then gets the card that raises it
    (``raise_card``), and one already at ``write`` is answered as given.
    """
    from motet.core.commands.context import get_motet_context_optional
    from motet.core.execution.workspace_entries import acts_line
    from motet.core.execution.workspace_exec import CONVERSATION, WorkspaceRefused, conversation_workspace
    from motet.core.security.lockbox import (
        PROJECT_SETTING_OFF_WORDS, REASON_PROJECT_SETTING_OFF, STATE_CONNECTED, STATE_NEEDS_CONSENT,
        STATE_NOT_A_PERSON,
    )
    from motet.core.security.lockbox_services import proxy_part
    from motet.core.security.lockbox_uses import ACCESS_WRITE, code_consumer, code_place

    name = str(service["title"])
    part = proxy_part(entry, who.tenant_id)
    if part is None:
        return _no_part(name, "a workspace", who.tenant_id)
    motet = get_motet_context_optional()
    try:
        # Derived from the call as a command's is: its parent's for a sub-agent, the person's own workspace when
        # one is attached.
        workspace = conversation_workspace(
            who.tenant_id, getattr(motet, "conversation_id", None), who.principal_id,
            command_id=getattr(motet, "command_id", None))
    except WorkspaceRefused as exc:
        return {"connected": False, "error": str(exc)}
    if workspace.kind != CONVERSATION:
        return {"connected": False, "error": "This call has no conversation, so there is no chat whose code could "
                                             "be given an account."}
    consumer = code_consumer(conversation_id=workspace.conversation_id, workspace_id=workspace.workspace_id)
    where = code_place(consumer)
    asked = _state_for(who, entry, consumer)
    state, kind, reason = asked.state, asked.kind, asked.reason
    if state == STATE_NOT_A_PERSON:
        return _not_a_person(reason)
    if state == STATE_NEEDS_CONSENT and reason == REASON_PROJECT_SETTING_OFF:
        return {"connected": False, "error": (
            f"{PROJECT_SETTING_OFF_WORDS}. An admin of the organization can turn that on for the project. Tell "
            f"the user; do not ask them for a {name} token.")}
    if state == STATE_CONNECTED and access == ACCESS_WRITE and asked.access != ACCESS_WRITE:
        return _raise_level(who, entry, name, consumer, workspace)
    if state == STATE_CONNECTED:
        # Only an entry that can be used now: one that was given and has since been removed or stopped working
        # gets the card that connects it again.
        logger.info("lockbox_code_already_given", entry=entry, consumer=consumer, principal_id=who.principal_id,
                    tenant_id=who.tenant_id)
        return {"connected": True, "service_id": entry, "entry": entry, "display_name": name, "consumer": consumer,
                "message": f"In {where}, {acts_line(part, asked.access, 'the user')}. Run the command again."}
    return _asks("lockbox_code_card", who, entry, service, takes_token, consumer, state, kind, reason,
                 lambda state, kind: code_card(entry, name, state, kind, reason, consumer, tenant_id=who.tenant_id))


def _raise_level(who: Any, entry: str, name: str, consumer: str, workspace: Any) -> Dict[str, Any]:
    """The answer when the agent's code holds ``entry`` read only and a command needs to change something.

    A schedule's fire is answered in words: nobody watches it, and its
    level is the person's to change in the Lockbox and the Workspace view.
    A service the organization holds to read is answered in words too: no
    card offers a level the person cannot give.
    """
    from motet.core.execution.workspace_entries import in_a_fire
    from motet.core.security import lockbox_uses as uses
    from motet.core.security.lockbox_services import (
        REASON_NOT_PROJECTED, NarrowingUnknown, narrowing_of, narrowing_words,
    )

    try:
        held_to_read = narrowing_of(who.tenant_id, entry).read_only
    except NarrowingUnknown:
        return {"connected": False, "error": (
            f"{narrowing_words(REASON_NOT_PROJECTED, name)}. Run the command again shortly; do not ask for a token.")}
    if held_to_read:
        return {"connected": False, "error": (
            f"Your organization holds {name} to read only, so the agent's code cannot change anything there as the "
            "user, and the user cannot give it more. Tell the user; do not ask for a token or retry another way.")}
    if in_a_fire():
        return {"connected": False, "error": (
            f"This is a scheduled run, so nobody can be asked now. {name} is read only for it: say in the run's "
            "result that the person can raise the level for this schedule in the Lockbox and for the chat's code in "
            "the Workspace view. Do not ask for a token or retry another way.")}
    use = uses.workspace_use(who.tenant_id, entry, who.project_id, who.principal_id,
                             conversation_id=workspace.conversation_id, workspace_id=workspace.workspace_id)
    through_all_chats = bool(use and use["consumer"] == uses.ALL_CONVERSATIONS_CONSUMER)
    logger.info("lockbox_code_raise_card", entry=entry, consumer=consumer, through_all_chats=through_all_chats,
                principal_id=who.principal_id, tenant_id=who.tenant_id, project_id=who.project_id)
    return {"auth_required": True, **raise_card(entry, name, consumer, through_all_chats=through_all_chats,
                                                     tenant_id=who.tenant_id),
            "description": ""}


def run(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Connect a service to the calling person's Lockbox.

    Answers ``connected`` when the entry can be used now; otherwise
    ``auth_required`` with the card's fields for the entry's state.
    """
    from motet.core.commands.builtin.auth_handler import KIND_SIGN_IN, KIND_TOKEN, auth_card_fields
    from motet.core.security.lockbox import (
        STATE_CONNECTED, STATE_NEEDS_CONNECTION, STATE_NOT_A_PERSON, get_lockbox,
    )
    from motet.core.security.lockbox_uses import mcp_consumer

    from ...utils.async_helpers import run_async_safe

    who, refused = caller()
    if who is None:
        return refused or {"error": "Runtime stack not available"}
    service_id = str(params.get("service_id") or "").strip()
    if not service_id:
        return {"error": "service_id is required"}

    services, asking = known_entries(who.tenant_id)
    found = find_entry(service_id, services, asking)
    if found is None:
        return {
            "connected": False,
            "error": (f"There is no service '{service_id}' to connect in this organization. "
                      f"Your Lockbox can hold: {sorted(services)}"),
        }
    entry, server = found
    service = services.get(entry) or {"title": entry, "kinds": [KIND_SIGN_IN]}
    name = str(service["title"])
    takes_token = KIND_TOKEN in service["kinds"]
    if str(params.get("for_schedule") or "").strip():
        return _for_schedule(who, entry, service, takes_token, str(params["for_schedule"]).strip())
    if str(params.get("for_skill") or "").strip():
        return _for_skill(who, entry, service, takes_token, str(params["for_skill"]).strip())
    if params.get("for_code"):
        access = "write" if str(params.get("access") or "").strip() == "write" else "read"
        return _for_code(who, entry, service, takes_token, access)
    if not asking.get(entry):
        # A service the organization does not offer, which nothing installed asks for (a server or a bundle), is
        # not one to add.
        from motet.core.security.lockbox import entry_askers
        from motet.core.security.lockbox_services import (
            REASON_NOT_OFFERED, Narrowing, NarrowingUnknown, narrowing_of, narrowing_words,
        )

        try:
            narrowed = narrowing_of(who.tenant_id, entry)
        except NarrowingUnknown:
            narrowed = Narrowing()  # adding an entry is not a use the switches govern
        if (narrowed.not_offered and not entry_askers(who.tenant_id).get(entry)
                and describe(entry, who).state == STATE_NEEDS_CONNECTION):
            return {"connected": False, "error": (f"{narrowing_words(REASON_NOT_OFFERED, name)}. Tell the user; do "
                                                  "not ask them for a token.")}

    # What the server that would use the entry could do with it now; with no server, whether it is there.
    reason = ""
    if server:
        asked = run_async_safe(get_lockbox().state(entry, who.tenant_id, who.project_id, who.principal_id,
                                                   mcp_consumer(server)))
        state, kind, reason = asked.state, asked.kind, asked.reason
    else:
        described = describe(entry, who)
        state, kind, reason = described.state, described.kind, described.reconnect_reason
    if state == STATE_NOT_A_PERSON:
        return _not_a_person(reason)

    if state == STATE_CONNECTED:
        described = describe(entry, who)
        logger.info("lockbox_connect_already_connected", entry=entry, principal_id=who.principal_id,
                    tenant_id=who.tenant_id)
        answer: Dict[str, Any] = {
            "connected": True, "service_id": server or entry, "entry": entry, "display_name": name,
            "kind": described.kind, "account": described.account,
            "message": f"{name} is connected in your Lockbox ({held_as(described)}). Nothing more to do.",
        }
        if described.kind == KIND_TOKEN and described.last4:
            answer["last4"] = described.last4
        return answer

    # Not usable now: the card for the state. A service with no entry yet takes what its template says.
    kind = kind or (KIND_TOKEN if takes_token else KIND_SIGN_IN)
    logger.info("lockbox_connect_card", entry=entry, state=state, kind=kind, server=server or "",
                principal_id=who.principal_id, tenant_id=who.tenant_id, project_id=who.project_id)
    provider: Optional[Dict[str, Any]] = None
    if kind == KIND_SIGN_IN:
        from motet.core.security.lockbox import sign_in_provider

        provider = sign_in_provider(entry, who.tenant_id)
    card = auth_card_fields({
        # A sign-in starts at its own service's address, which is the entry's id.
        "service_id": entry if kind == KIND_SIGN_IN else (server or entry),
        "display_name": name, "entry": entry, "kind": kind,
        "state": state or STATE_NEEDS_CONNECTION, "reason": reason,
        "consumer": mcp_consumer(server or entry),
        "message": _card_message(name, state, kind),
        "required_scopes": (provider or {}).get("scopes", []),
    })
    answer = {"auth_required": True, **card, "description": str(service.get("description") or "")}
    if provider is not None:
        answer["provider"] = provider.get("provider", entry)
    if not reason:
        del answer["reason"]
    return answer


def _fmt(res: Dict[str, Any]) -> str:
    """Format result for observation."""
    if "error" in res:
        return f"lockbox_ask(error={res['error']})"
    if res.get("connected"):
        return f"lockbox_ask(connected=True, service={res.get('service_id')})"
    if res.get("auth_required"):
        return (f"lockbox_ask(auth_required=True, service={res.get('service_id')}, state={res.get('state')}, "
                f"kind={res.get('kind')})")
    return f"lockbox_ask(service={res.get('service_id', 'unknown')})"


def register(registry: ToolRegistry) -> None:
    """Register the Lockbox connect tool."""
    description = (
        "Connect a service to the user's Lockbox so tools can act as them: GitHub, Google Workspace, Gmail, "
        "Google Calendar, Slack, Linear and other services this organization installed. A service takes a "
        "sign-in or a token of the user's own; this tool works for both. Use when the user wants to log in, "
        "sign in, connect, authorize, link an account, add a token or credential, allow a service in this "
        "project, or reconnect one that stopped working. Returns connected=true with the account when it "
        "is already usable; otherwise returns auth_required with its state, and the chat shows the user a "
        "prompt with the one action that fixes it (a sign-in, a token field, Allow or Reconnect), so tell "
        "them to complete it there. Never ask the user to paste a token into the chat. When a command you ran "
        "in this chat's workspace needs the user's account (gh or git said it is not logged in), call it with "
        "for_code=true: the user is asked to let this chat's code use the account, read only, and the code "
        "never holds the token. When such a command was refused because the account is read only in this chat "
        "(network_refused with reason access_level) and the user asked for that change, call it with for_code=true "
        "and access=\"write\": the user is asked whether this chat's code may also change things as them. When a "
        "schedule you made for the user runs code that needs their account, call "
        "it with for_schedule set to that schedule_id: code in a scheduled run uses no account until the user "
        "allows that schedule. When an activated skill's commands act as the user at a service and the account "
        "is not ready (core.activate_skill or core.skill_shell said so), call it with for_skill set to that "
        "skill_id: the user is asked to connect the service or to allow that skill's bundle. Do not use it to "
        "check what is connected; call core.lockbox_list instead."
    )

    registry.register(
        name="core.lockbox_ask",
        description=description,
        func=run,
        tool_schema=Params,
        triggers=["connect:", "login:", "authorize:", "lockbox_ask:", "lockbox:"],
        priority=8,
        observation_formatter=_fmt,
        category="oauth",
        keywords=[
            "lockbox_ask", "lockbox", "login", "sign in", "sign-in", "log in", "authenticate", "connect",
            "authorize", "oauth", "token", "credential", "link", "account", "integration", "google", "gmail",
            "calendar", "drive", "github", "slack", "zoom", "workspace", "grant", "access", "enable", "allow",
            "reconnect",
        ],
        presentation={"activity": "Connecting a service"},
    )


__all__ = ["register"]
