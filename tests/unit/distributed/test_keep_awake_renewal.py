"""
Motet - The platform's renewal of the sign-ins a kept-awake workspace holds

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    ``keep_awake_renewal.renew_pass`` renews a kept-awake workspace's held
    sign-in about ``REFRESH_AHEAD_S`` before it expires: it reads the hold
    again (``refresh_entries``, naming the keep-awake), pushes it over the
    running link on a process ``list`` with the hold's id and ``refresh``,
    and records the expiry it sent with the hold. These tests hold it to:

    - a due hold of a kept-awake workspace is renewed, and one not due yet
      is left; a workspace no one keeps awake is never read;
    - it stops following a hold on another hold in force, and on a link
      lost past the held sign-in's expiry (before it, a link the host does
      not answer is tried again); a released workspace is not read;
    - no managed process running ends the keep-awake (``stop`` with
      ``finished``);
    - a withdrawn grant drops the value (the hold is pushed with none), and
      a disabled person's hold is pushed with no value and no read;
    - a hold of another person, conversation or consumer, or one whose
      proxy part is not the service's (or the installed bundle version's,
      for a skill workspace), is never read;
    - a sleeping tenant Valkey is read for only when its renewal is due
      (by the registry's time), and then woken and held for the renewal;
    - a worker's newer hold is never overwritten; the audit row names the
      keep-awake.

Dependencies:
    - motet.core.distributed.seats.keep_awake_renewal: the module under test
    - motet.core.distributed.seats.keep_awake: the record and the hold
    - motet.core.distributed.seats.registry: SeatRegistry over MemorySeatStore
    - tests.fixtures.memory_redis: the tenant's Valkey

Usage:
    pytest tests/unit/distributed/test_keep_awake_renewal.py -q

Notes:
    - The read, the link, the push, the revocation store and the Valkey
      wake are stood in for; the record, the hold and the registry are real.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List

import pytest
from motet_sdk.entry_rules import ProxyPart

from motet.core.distributed.seats import keep_awake, keep_awake_renewal as renewal
from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
from motet.core.distributed.seats.registry import _key as registry_key
from motet.core.execution.workspace_entries import HoldOrigin, _Wanted
from motet.core.execution.workspace_refresh import REFRESH_AHEAD_S
from tests.fixtures.memory_redis import MemoryRedis

SEAT = "workspace_72e83b45c66f"
LINK = {"host": "10.0.0.9", "port": 7000, "secret": "s3", "proof": "tls-psk", "host_id": "fc-host-1"}


class _Valkey:
    """The tenant's Valkey: answers ``ASLEEP`` while it sleeps and nothing holds it awake."""

    def __init__(self) -> None:
        self.redis = MemoryRedis()
        self.asleep = False

    def __getattr__(self, name: str) -> Any:
        if self.asleep:
            def asleep(*_a: Any, **_kw: Any) -> Any:
                raise RuntimeError("ASLEEP the tenant's Valkey sleeps")
            return asleep
        return getattr(self.redis, name)


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).replace(tzinfo=None).isoformat()


def _part(host: str = "www.googleapis.com") -> ProxyPart:
    return ProxyPart.from_dict({"entry": "google", "hosts": [host], "rules": [
        {"host": host, "header": "Authorization", "format": {"scheme": "Bearer"}}]})


def _origin(person: str = "ada", conversation: str = "c1", host: str = "www.googleapis.com",
            consumer: str = "", project: str = "default", fire: Any = ("", ""), authority: str = "") -> HoldOrigin:
    part = _part(host)
    consumer = consumer or f"conversation:{conversation}"
    return HoldOrigin(tenant_id="acme", person=person, project=project, consumer=consumer,
                      workspace=authority or consumer,
                      wanted=(_Wanted(name="google", entry="google", part=part, access="read"),),
                      fire=tuple(fire), conversation_id=conversation, workspace_id="", skill=False, task_id="t1",
                      command_id="cmd1", version="9.9.9")


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    now = time.time()
    valkey = _Valkey()
    reg = SeatRegistry(MemorySeatStore())
    reg.record_start(SEAT, role="workspace", tenant_id="acme", host_id="fc-host-1", owner="core_w1",
                     fields={"conversation_id": "c1", "bundle_id": "", "skill_name": "", "volume_id": "v"})
    set_seat_registry(reg)
    state = SimpleNamespace(now=now, valkey=valkey, registry=reg, reads=[], sent=[], answers=[], fresh_at=now + 3600,
                            fresh_value="ya29.renewed", link=dict(LINK), links=0, woken=[], stopped=[], audit=[],
                            disabled=None, asleep_hint=frozenset(), allowed=True, read_fails=None, on_read=None,
                            probes=[], probe=None)
    monkeypatch.setattr(keep_awake, "_client", lambda: valkey)

    def read(origin: Any, hold_id: str, *, keep_awake: str = "", keep_awake_by: str = "") -> Any:
        state.reads.append((origin, hold_id, keep_awake, keep_awake_by))
        if state.read_fails is not None:
            raise state.read_fails
        if state.on_read is not None:
            state.on_read()
        value = state.fresh_value if origin.person else ""
        row = {"name": "google", "value": value, "expires_at": _iso(state.fresh_at) if value else None}
        return SimpleNamespace(intercepts={"authority": "PEM", "credentials": [row], "hold": hold_id, "refresh": True},
                               origin=origin)

    def exchange(link: Any, header: Any, files: Any, *, timeout_s: float, on_output: Any = None,
                 deadline_s: Any = None) -> Any:
        if "intercepts" not in header:  # the probe before the read: what the push would be answered, unchanged
            state.probes.append(dict(header))
            answer = state.probe if state.probe is not None else (
                state.answers[0] if state.answers else {"type": "result", "hold": "h1", "running": ["train"]})
            if isinstance(answer, Exception):
                raise answer
            return answer, []
        state.sent.append((dict(link), header))
        answer = state.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer, []

    def running_link(tenant_id: str, seat_id: str, *, backend: Any = None) -> Any:
        state.links += 1
        return state.link

    @contextmanager
    def held_awake(tenant_ids: Any, *, holder: str, cause: str, ttl_seconds: int = 3600,
                   registry: Any = None) -> Iterator[List[str]]:
        state.woken.append((list(tenant_ids), holder, cause, valkey.asleep))
        was, valkey.asleep = valkey.asleep, False
        try:
            yield []
        finally:
            valkey.asleep = was

    real_stop = keep_awake.stop

    def stop(*args: Any, **kwargs: Any) -> bool:
        state.stopped.append(kwargs)
        return real_stop(*args, **kwargs)

    monkeypatch.setattr("motet.core.execution.workspace_entries.refresh_entries", read)
    monkeypatch.setattr("motet.core.execution.workspace_entries.proxy_parts", lambda tenant_id: {"google": _part()})
    monkeypatch.setattr("motet.core.execution.workspace_seat_client._exchange", exchange)
    monkeypatch.setattr("motet.core.distributed.seats.lifecycle.running_workspace_link", running_link)
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.held_awake", held_awake)
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.asleep_tenants", lambda: state.asleep_hint)
    monkeypatch.setattr("motet.core.security.user_grant_revocations.principal_refusal",
                        lambda tenant_id, principal_id: state.disabled)
    monkeypatch.setattr(keep_awake, "stop", stop)
    monkeypatch.setattr(keep_awake, "allowed", lambda tenant_id, domain=None: state.allowed)
    monkeypatch.setattr("motet.core.audit.events.record_api_action",
                        lambda envelope, *, strict=False: state.audit.append(envelope))
    yield state
    set_seat_registry(None)


def _keep(world: SimpleNamespace, *, expires_in: float = 100.0, by: str = "ada", hold: str = "h1",
          **origin: Any) -> None:
    """ada keeps the workspace awake for four hours in project default; the seat holds ``hold``, whose sign-in
    expires in ``expires_in``; ``origin`` changes the hold's origin (``_origin``'s names)."""
    until = world.now + 4 * 3600
    world.valkey.redis.hset(keep_awake.record_key("acme"), SEAT, json.dumps({
        "seat_id": SEAT, "conversation_id": "c1", "approved_by": by, "approved_at": world.now, "ends_at": until,
        "choice": "4h"}))
    world.registry.keep_awake(SEAT, until, now=world.now, by="ada", conversation_id="c1", choice="4h",
                              project_id="default")
    keep_awake.note_hold("acme", SEAT, hold, _origin(**origin), expires_at=world.now + expires_in)


def _hold(world: SimpleNamespace) -> Dict[str, Any]:
    raw = world.valkey.redis.hget(keep_awake.holds_key("acme"), SEAT)
    return json.loads(raw) if raw else {}


def _pass(world: SimpleNamespace, at: float = 0.0) -> Dict[str, Any]:
    return renewal.renew_pass(now=at or world.now, registry=world.registry)["outcomes"]


def test_a_due_hold_of_a_kept_awake_workspace_is_renewed_over_its_running_link(world) -> None:
    _keep(world)
    world.answers.append({"type": "result", "hold": "h1", "running": ["train"]})
    assert _pass(world) == {SEAT: "renewed"}
    [(origin, hold_id, kept_for, kept_by)] = world.reads
    assert (origin.person, hold_id, kept_for, kept_by) == ("ada", "h1", SEAT, "ada")
    # The audit rows name the keep-awake and its person, nothing of the hold's command.
    assert (origin.task_id, origin.command_id, origin.version, origin.conversation_id) == ("", "", "", "c1")
    [(link, header)] = world.sent
    assert link == LINK and (header["type"], header["action"]) == ("process", "list")
    assert header["intercepts"]["hold"] == "h1" and header["intercepts"]["refresh"] is True
    held = _hold(world)
    assert held["hold_id"] == "h1" and held["renewed_at"] == world.now
    assert held["expires_at"] == pytest.approx(world.fresh_at, abs=1)
    due = world.registry.keep_awake_renewals([SEAT])[SEAT]
    assert due == pytest.approx(world.fresh_at - REFRESH_AHEAD_S, abs=1)
    # Due again only before the renewed sign-in expires: nothing is read meanwhile.
    assert _pass(world, world.now + 60) == {SEAT: "not_due"} and len(world.reads) == 1


def test_a_hold_not_due_yet_is_not_read(world) -> None:
    _keep(world, expires_in=3600)
    assert _pass(world) == {SEAT: "not_due"}
    assert world.reads == [] and world.links == 0
    assert world.registry.keep_awake_renewals([SEAT])[SEAT] == pytest.approx(world.now + 3600 - REFRESH_AHEAD_S)


def test_a_workspace_no_one_keeps_awake_is_never_read(world) -> None:
    keep_awake.note_hold("acme", SEAT, "h1", _origin(), expires_at=world.now + 100)  # a hold, and no keep-awake
    assert renewal.renew_pass(now=world.now, registry=world.registry) == {"kept": 0, "outcomes": {}, "errors": {},
                                                                          "deferred": []}
    assert world.reads == [] and world.links == 0


def test_a_released_workspace_is_not_read(world) -> None:
    _keep(world)
    world.registry.record_release(SEAT, "stopped")
    assert _pass(world) == {SEAT: "not_running"}
    assert world.reads == [] and world.links == 0


def test_another_hold_in_force_stops_following_and_the_keep_awake_runs_on(world) -> None:
    _keep(world)
    world.answers.append({"type": "result", "hold": "h2", "running": ["train"]})
    assert _pass(world) == {SEAT: "not_the_hold_in_force"}
    assert _hold(world) == {} and world.stopped == []
    assert world.registry.kept_awake_until([SEAT]) and keep_awake.get("acme", SEAT, registry=world.registry)


def test_a_link_the_host_does_not_answer_is_tried_until_the_sign_in_expires(world) -> None:
    _keep(world)
    world.link = None
    assert _pass(world) == {SEAT: "link_unavailable"}
    assert world.reads == [] and _hold(world)["hold_id"] == "h1"
    # Past the held sign-in's expiry: not followed any more, and nothing was read.
    assert _pass(world, world.now + 200) == {SEAT: "link_lost"}
    assert world.reads == [] and world.stopped == [] and _hold(world) == {}
    assert world.registry.keep_awake_renewals([SEAT])[SEAT] == pytest.approx(world.now + 4 * 3600)
    assert world.registry.kept_awake_until([SEAT])  # the keep-awake runs on to its end


@pytest.mark.parametrize("proof", ["", "plaintext"], ids=["no_proof", "another_protocol"])
def test_a_link_that_names_no_proof_is_never_dialled_and_counts_as_no_link(world, proof: str) -> None:
    """A workspace from before the link's proof: the person's values would cross in plaintext, so nothing is sent."""
    _keep(world)
    world.link = {k: v for k, v in {**LINK, "proof": proof}.items() if v}
    assert _pass(world) == {SEAT: "link_unavailable"}
    assert world.reads == [] and world.sent == [] and _hold(world)["hold_id"] == "h1"
    assert _pass(world, world.now + 200) == {SEAT: "link_lost"}
    assert world.reads == [] and world.sent == []


def test_no_managed_process_running_ends_the_keep_awake_as_finished(world) -> None:
    _keep(world)
    world.answers.append({"type": "result", "hold": "h1", "running": []})
    assert _pass(world) == {SEAT: "finished"}
    [stopped] = world.stopped
    assert (stopped["by"], stopped["reason"], stopped["conversation_id"]) == ("platform", "finished", "c1")
    assert world.registry.kept_awake_until([SEAT]) == {} and keep_awake.get("acme", SEAT) is None
    assert _hold(world) == {}


def test_a_withdrawn_grant_drops_the_value_and_the_hold_is_not_followed(world) -> None:
    _keep(world)
    world.fresh_value = ""  # the Lockbox answered no value: consent withdrawn
    world.answers.append({"type": "result", "hold": "h1", "running": ["train"]})
    assert _pass(world) == {SEAT: "nothing_left_to_renew"}
    [(_link, header)] = world.sent
    assert [row["value"] for row in header["intercepts"]["credentials"]] == [""]  # pushed: the proxy drops it
    assert _hold(world) == {}


def test_a_disabled_persons_hold_is_pushed_with_no_value_and_nothing_read(world) -> None:
    _keep(world)
    world.disabled = "principal_disabled"
    world.answers.append({"type": "result", "hold": "h1", "running": ["train"]})
    assert _pass(world) == {SEAT: "principal_disabled"}
    [(origin, _hold_id, _kept, _by)] = world.reads
    assert origin.person == ""  # no person: no Lockbox read
    [(_link, header)] = world.sent
    assert [row["value"] for row in header["intercepts"]["credentials"]] == [""]
    assert _hold(world) == {}


def test_revocations_that_cannot_be_read_send_nothing(world) -> None:
    _keep(world)
    world.disabled = "revocation_unknown"
    assert _pass(world) == {SEAT: "revocations_unknown"}
    assert world.reads == [] and world.sent == [] and _hold(world)["hold_id"] == "h1"


@pytest.mark.parametrize(("change", "why"), [
    ({"person": "bob"}, "other_person"),                     # the hold is another person's
    ({"person": "bob", "by": "bob"}, "other_person"),        # the tenant's record names bob; the platform's, ada
    ({"conversation": "c9"}, "other_conversation"),          # another chat's hold
    ({"consumer": "conversation:c2"}, "other_consumer"),     # read as another chat's code
    ({"consumer": "bundle:reviews"}, "other_consumer"),      # read as a bundle in the chat's own workspace
    ({"host": "attacker.example"}, "parts_changed"),         # the token sent somewhere the service does not go
    ({"project": "other"}, "other_project"),                 # read in another project than the chat's
    ({"fire": ("s1", "digest")}, "a_schedule_fire"),         # a schedule's fire: not a keep-awake's to renew
    ({"authority": "skill:c9:reviews:triage"}, "other_authority"),  # another workspace's certificate authority
])
def test_a_hold_that_is_not_the_keep_awakes_to_renew_is_never_read(world, change, why) -> None:
    _keep(world, **change)
    assert _pass(world) == {SEAT: why}
    assert world.reads == [] and world.sent == [] and _hold(world) == {}
    # On the organization's record, not only in a log.
    [row] = [r for r in world.audit if r["command_type"] == keep_awake.HOLD_REFUSED]
    assert (row["tenant_id"], row["principal_id"], row["conversation_id"]) == ("acme", "ada", "c1")
    assert SEAT in row["detail"] and why in row["detail"]


def test_a_sleeping_tenant_valkey_is_woken_only_for_a_renewal_that_is_due(world) -> None:
    _keep(world, expires_in=3600)
    assert _pass(world) == {SEAT: "not_due"}  # read while awake: the registry keeps when it is next due
    world.valkey.asleep, world.asleep_hint = True, frozenset({"acme"})
    assert _pass(world) == {SEAT: "not_due"}
    assert world.woken == [] and world.reads == [] and world.links == 0
    later = world.now + 3600 - REFRESH_AHEAD_S + 1
    world.answers.append({"type": "result", "hold": "h1", "running": ["train"]})
    world.fresh_at = world.now + 7200
    assert _pass(world, later) == {SEAT: "renewed"}
    assert world.woken == [(["acme"], renewal.WAKE_HOLDER, renewal.WAKE_CAUSE, True)]
    assert world.valkey.asleep  # put back to sleep after the renewal (held_awake)


def test_a_sleeping_tenant_the_renewal_has_no_time_for_is_looked_at_once(world) -> None:
    _keep(world, expires_in=3600)
    world.valkey.asleep, world.asleep_hint = True, frozenset({"acme"})
    assert _pass(world) == {SEAT: "not_due"}
    assert len(world.woken) == 1 and world.reads == []
    assert _pass(world, world.now + 60) == {SEAT: "not_due"} and len(world.woken) == 1


def test_a_tenant_that_fell_asleep_after_the_hint_is_read_by_the_registrys_time(world) -> None:
    _keep(world, expires_in=3600)
    assert _pass(world) == {SEAT: "not_due"}
    world.valkey.asleep = True  # the hint has not caught up: the read answers ASLEEP and wakes nothing
    assert _pass(world) == {SEAT: "not_due"} and world.woken == []


def test_a_workers_newer_hold_is_never_overwritten_by_the_renewal(world) -> None:
    _keep(world)
    kept = keep_awake.get("acme", SEAT, registry=world.registry)
    keep_awake.note_hold("acme", SEAT, "h2", _origin(), expires_at=world.now + 3600)
    assert not keep_awake.renewed_hold("acme", SEAT, kept.hold, expires_at=world.now + 7200)
    assert not keep_awake.drop_hold("acme", SEAT, "h1")
    assert _hold(world)["hold_id"] == "h2"


def test_a_platform_restart_keeps_the_expiry_it_sent(world) -> None:
    _keep(world)
    world.answers.append({"type": "result", "hold": "h1", "running": ["train"]})
    assert _pass(world) == {SEAT: "renewed"}
    # A new process: nothing in memory, the hold and the registry say when it is next due.
    world.registry.store.delete(registry_key("keep_awake_renew", SEAT))
    assert _pass(world, world.now + 60) == {SEAT: "not_due"} and len(world.reads) == 1


def test_a_skill_workspaces_hold_is_renewed_as_its_bundle_with_the_installed_versions_parts(world, monkeypatch) -> None:
    from dataclasses import replace

    from motet_sdk.exec_config import EntryCredential

    world.registry.record_start(SEAT, role="workspace", tenant_id="acme", host_id="fc-host-1", owner="core_w1",
                                fields={"conversation_id": "c1", "bundle_id": "reviews", "skill_name": "triage",
                                        "volume_id": "v"})
    installed = [EntryCredential(name="gh", entry="google", part=_part())]
    monkeypatch.setattr(renewal, "_installed", lambda tenant_id, bundle: (
        SimpleNamespace(bundle_version="1.2.0"), {"credentials": "stood in"}) if bundle == "reviews" else (None, None))
    monkeypatch.setattr("motet.core.bundles.exec_approval.version_credentials", lambda catalog: tuple(installed))
    origin = replace(_origin(consumer="bundle:reviews", authority="skill:c1:reviews:triage"), skill=True,
                     wanted=(_Wanted(name="gh", entry="google", part=_part(), access="read"),))
    until = world.now + 4 * 3600
    world.valkey.redis.hset(keep_awake.record_key("acme"), SEAT, json.dumps({
        "seat_id": SEAT, "conversation_id": "c1", "approved_by": "ada", "approved_at": world.now, "ends_at": until,
        "choice": "4h"}))
    world.registry.keep_awake(SEAT, until, now=world.now, by="ada", conversation_id="c1", project_id="default")
    keep_awake.note_hold("acme", SEAT, "h1", origin, expires_at=world.now + 100)
    world.answers.append({"type": "result", "hold": "h1", "running": ["triage"]})
    assert _pass(world) == {SEAT: "renewed"}
    assert world.reads[0][0].version == "1.2.0"  # the installed version's, never the hold's
    # A republished version that sends the credential elsewhere: the old hold is not read again.
    installed[0] = EntryCredential(name="gh", entry="google", part=_part("other.example"))
    keep_awake.note_hold("acme", SEAT, "h2", origin, expires_at=world.now + 100)
    assert _pass(world, world.now + renewal.MIN_SPACING_S + 1) == {SEAT: "parts_changed"}
    assert len(world.reads) == 1


def test_the_audit_row_of_a_renewals_read_names_the_keep_awake_and_its_person(monkeypatch) -> None:
    from motet.core.audit import events

    rows: List[Dict[str, str]] = []
    monkeypatch.setattr(events, "audit_enabled", lambda: True)
    monkeypatch.setattr(events, "_emit_sync", lambda fields, *, strict=False: rows.append(fields))
    events.record_entry_use(tenant_id="acme", principal_id="ada", project_id="default", entry="google",
                            kind="sign_in", consumer="conversation:c1", keep_awake=SEAT, keep_awake_by="ada")
    [row] = rows
    assert f"keep_awake={SEAT}" in row["detail"] and "keep_awake_by=ada" in row["detail"]
    assert row["task_id"] == "" and row["parent_command_id"] == ""


# --- the security review's findings ---


def test_a_bundle_seat_reaches_neither_the_holds_nor_the_keep_awake_records() -> None:
    from motet.core.valkey_gateway.rules import DENY, Identity, RuleEngine

    engine = RuleEngine()
    bundle = Identity(seat_id="bundle_1", tenant_id="acme", role="bundle", bundle_id="sales", namespace="sales")
    worker = Identity(seat_id="core_ab12cd34", tenant_id="acme", role="worker")
    for key in (keep_awake.holds_key("acme"), keep_awake.record_key("acme")):
        assert engine.matching_rule(bundle, key).access == DENY, key
        assert engine.matching_rule(worker, key).access != DENY, key  # the worker writes the hold it sent


def test_a_hold_whose_expiry_says_always_due_is_tried_at_most_once_a_minute(world) -> None:
    _keep(world, expires_in=-3600)  # a forged expiry long past: due on every pass by its own word
    world.answers.extend([{"type": "result", "hold": "h1", "running": ["train"]}] * 3)
    world.fresh_at = world.now - 7200  # the read renews nothing
    assert _pass(world) == {SEAT: "sign_in_not_renewed"}
    keep_awake.note_hold("acme", SEAT, "h1", _origin(), expires_at=world.now - 3600)  # written again
    for later in (10, 30, 50):
        assert _pass(world, world.now + later) == {SEAT: "not_due"}
    assert len(world.reads) == 1
    assert _pass(world, world.now + renewal.MIN_SPACING_S + 1) != {SEAT: "not_due"} and len(world.reads) == 2


def test_the_organizations_setting_off_sends_no_value_and_stops_following(world) -> None:
    _keep(world)
    world.allowed = False
    world.answers.append({"type": "result", "hold": "h1", "running": ["train"]})
    assert _pass(world) == {SEAT: "organization_setting_off"}
    [(origin, _hold_id, _kept, _by)] = world.reads
    assert origin.person == ""  # nothing read
    [(_link, header)] = world.sent
    assert [row["value"] for row in header["intercepts"]["credentials"]] == [""]  # what the proxy held is dropped
    assert _hold(world) == {}
    assert world.stopped == [] and world.registry.kept_awake_until([SEAT])  # the keep-awake is S1's to end


def test_a_try_that_fails_after_a_wake_moves_the_next_on_and_backs_off(world) -> None:
    _keep(world, expires_in=3600)
    assert _pass(world) == {SEAT: "not_due"}
    world.valkey.asleep, world.asleep_hint = True, frozenset({"acme"})
    due = world.now + 3600 - REFRESH_AHEAD_S + 1
    world.read_fails = RuntimeError("vault down")
    assert _pass(world, due) == {SEAT: "unreadable"} and len(world.woken) == 1
    for later in (30, 59):  # asleep: no wake until the spacing has passed
        assert _pass(world, due + later) == {SEAT: "not_due"}
    assert len(world.woken) == 1
    assert _pass(world, due + 61) == {SEAT: "unreadable"} and len(world.woken) == 2
    assert _pass(world, due + 61 + 100) == {SEAT: "not_due"}  # the second failure waits twice as long
    assert len(world.woken) == 2


def test_an_error_anywhere_in_a_try_moves_the_next_try_on(world, monkeypatch) -> None:
    _keep(world, expires_in=3600)
    world.valkey.asleep, world.asleep_hint = True, frozenset({"acme"})
    monkeypatch.setattr(renewal, "_renew", lambda seat, link, backend: (_ for _ in ()).throw(RuntimeError("boom")))
    report = renewal.renew_pass(now=world.now, registry=world.registry)
    assert report["errors"] == {SEAT: "boom"} and len(world.woken) == 1
    assert _pass(world, world.now + 30) == {SEAT: "not_due"} and len(world.woken) == 1


def test_a_mark_whose_record_is_gone_ends_the_keep_awake(world) -> None:
    _keep(world)
    world.valkey.redis.hdel(keep_awake.record_key("acme"), SEAT)
    assert _pass(world) == {SEAT: "record_lost"}
    [stopped] = world.stopped
    assert (stopped["by"], stopped["reason"]) == ("platform", keep_awake.RECORD_LOST)
    assert world.registry.kept_awake_until([SEAT]) == {} and world.reads == []
    assert renewal.renew_pass(now=world.now + 60, registry=world.registry)["kept"] == 0


def test_a_failed_write_back_is_not_followed_by_another_read_and_push(world, monkeypatch) -> None:
    _keep(world)
    world.answers.append({"type": "result", "hold": "h1", "running": ["train"]})

    def down(*_a: Any, **_kw: Any) -> bool:
        raise RuntimeError("tenant Valkey gone")

    monkeypatch.setattr(keep_awake, "renewed_hold", down)
    assert _pass(world) == {SEAT: "renewed_unrecorded"}
    for later in (60, 600, 3000):  # the hold still says the old expiry; the platform kept the one it sent
        assert _pass(world, world.now + later) == {SEAT: "not_due"}
    assert len(world.reads) == 1 and len(world.sent) == 1


def test_a_keep_awake_stopped_while_reading_is_not_pushed(world) -> None:
    _keep(world)
    world.on_read = lambda: world.registry.end_keep_awake(SEAT)  # the person's Stop, mid-renewal
    assert _pass(world) == {SEAT: "keep_awake_ended"}
    assert len(world.reads) == 1 and world.sent == []


def test_a_link_that_changed_while_reading_is_not_pushed(world) -> None:
    _keep(world)
    world.on_read = lambda: setattr(world, "link", {**LINK, "secret": "another life"})
    assert _pass(world) == {SEAT: "link_changed"}
    assert world.sent == [] and _hold(world)["hold_id"] == "h1"


def test_a_pass_starts_no_seat_past_its_time(world, monkeypatch) -> None:
    _keep(world)
    monkeypatch.setattr(renewal, "PASS_BUDGET_S", -1.0)
    report = renewal.renew_pass(now=world.now, registry=world.registry)
    assert report["deferred"] == [SEAT] and report["outcomes"] == {} and world.reads == []


def test_manage_lists_a_kept_awake_workspace_whose_record_is_gone(world) -> None:
    from motet.interfaces.api.v1 import workspaces

    _keep(world)
    listed = workspaces._tenant_kept("acme")
    assert [(k.seat_id, k.approved_by, k.holds_sign_in) for k in listed.kept] == [(SEAT, "ada", True)]
    world.valkey.redis.hdel(keep_awake.record_key("acme"), SEAT)
    [entry] = workspaces._tenant_kept("acme").kept
    assert (entry.seat_id, entry.approved_by, entry.conversation_id, entry.choice) == (SEAT, "ada", "c1", "4h")
    assert entry.ends_at == pytest.approx(world.now + 4 * 3600) and entry.approved_at == pytest.approx(world.now)


def test_the_start_records_the_conversations_project_on_the_platforms_mark(world) -> None:
    world.registry.keep_awake(SEAT, world.now + 3600, now=world.now, by="ada", conversation_id="c1", choice="1h",
                              project_id="default")
    mark = world.registry.keep_awake_marks([SEAT])[SEAT]
    assert (mark["by"], mark["project_id"], mark["approved_at"]) == ("ada", "default", world.now)


def test_a_job_that_finished_ends_its_keep_awake_with_nothing_read(world: SimpleNamespace) -> None:
    """The probe before the read finds no program running: the keep-awake ends ``finished`` and no sign-in is read
    or pushed (no refresh of a person's token after the work is over)."""
    _keep(world)
    world.probe = {"type": "result", "hold": "h1", "running": []}
    assert _pass(world) == {SEAT: "finished"}
    assert world.reads == [] and world.sent == []
    assert [k.get("reason") for k in world.stopped] == ["finished"]
    assert world.probes and "intercepts" not in world.probes[0]


def test_another_hold_found_by_the_probe_is_not_read(world: SimpleNamespace) -> None:
    _keep(world)
    world.probe = {"type": "result", "hold": "h2", "running": ["train"]}
    assert _pass(world) == {SEAT: "not_the_hold_in_force"}
    assert world.reads == [] and world.sent == []


def test_the_probe_never_dials_a_link_that_names_no_proof(world: SimpleNamespace, monkeypatch) -> None:
    """The push's rule holds for the probe too, even for a link that reached it some other way than ``_link``."""
    _keep(world)
    unproven = {k: v for k, v in LINK.items() if k != "proof"}
    monkeypatch.setattr(renewal, "_link", lambda tenant_id, seat_id, backend: dict(unproven))
    assert _pass(world) == {SEAT: "link_unproven"}
    assert world.probes == [] and world.reads == [] and world.sent == []


def test_a_probe_the_link_does_not_answer_reads_nothing(world: SimpleNamespace) -> None:
    _keep(world)
    world.probe = OSError("connection refused")
    assert _pass(world) == {SEAT: "unreachable"}
    assert world.reads == [] and world.sent == []
