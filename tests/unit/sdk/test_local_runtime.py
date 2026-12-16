"""
Motet - Local Runtime Stand-in Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-16

Description:
    ``motet_sdk.testing.LocalRuntime`` against the ``local-probe`` test
    bundle: a real bundle process (plain launcher) and the in-process path
    give the same answers and refusals; state persists in its file and
    ``fresh`` starts empty; every upcall of the interface is served with a
    result that conforms; a malformed upcall is a recorded violation; a
    refusal is the seat's (``motet_sdk.permissions.upcall_refusal``, which
    the seat's servicer asks too, and which places every upcall); the
    bundle's own vault names map to the ids a seat reads (per tenant and per
    user) and a missing required secret is ``BundleSecretMissing``; the vault
    refuses platform credentials and tenant encryption keys whatever the
    manifest names, answered as a seat answers the helper's own
    ``PermissionError``; a published event goes out as the call's tenant
    and one naming another tenant is refused; models
    with a key are refused under CI; the Docker pair's flags are the
    seat's; ``motet bundle run --in-process --json`` reports and exits
    by the outcome; conversation search needs ``conversations: read`` and
    matches the messages seeded in the stand-in; memory forget by description removes only the rows
    that match it, and forget by subject the current fact on it with the
    facts it replaced; a reply that arrives after its request timed out is
    dropped, as a seat drops it, while a reply to a request never sent is a
    violation; ``MOTET_LOCAL_BUNDLE_HOST`` replaces the plain launcher's
    host command and keeps its ``serve`` arguments.

Dependencies:
    - motet_sdk.local_runtime / bundle_build.run / cli.bundle
    - motet_sdk.permissions, motet_sdk.process.interface

Usage:
    pytest tests/unit/sdk/test_local_runtime.py -q

Notes:
    - The plain launcher starts ``python -m motet_sdk.process.host`` with
      this interpreter; the socket lives in a short directory under /tmp.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict, List

import pytest

from motet_sdk import permissions as policy
from motet_sdk import local_runtime
from motet_sdk.local_runtime import ENV_LOCAL_BUNDLE_HOST, LocalRuntime, LocalRuntimeError
from motet_sdk.process.interface import interface, validate_result

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[3]
PROBE = REPO_ROOT / "tests" / "bundles" / "local-probe"
REFUSAL = "bundle 'local-probe' does not declare tools 'core.web_search' under permissions in its manifest"


@pytest.fixture()
def bundle(tmp_path: Path) -> Path:
    copy = tmp_path / "local-probe"
    shutil.copytree(PROBE, copy)
    (copy / ".motet").mkdir()
    (copy / ".motet" / "vault.json").write_text(json.dumps({"api_keys": {"github": "ghp_local"}}))
    return copy


def _probe(runtime: LocalRuntime) -> Dict[str, Any]:
    run = runtime.call("probe", {"text": "hi"})
    assert run.ok, run.error
    return {"data": run.data, "methods": sorted((u.method, u.outcome) for u in run.upcalls)}


def test_a_real_process_and_the_in_process_path_answer_alike(bundle: Path) -> None:
    with LocalRuntime(bundle, launcher="plain", fresh=True) as plain:
        real = _probe(plain)
        assert plain.ready["bundle_id"] == "local-probe" and plain.violations == []
        assert [(e["kind"], e["data"], e["provenance"]["publisher"]) for e in plain.published] == [
            ("local-probe.probe_ran", {"runs": 1, "tenant_id": "local"}, "local-probe")]
    with LocalRuntime(bundle, launcher="in-process", fresh=True) as local:
        quick = _probe(local)
        assert local.violations == []
    assert real == quick
    assert real["data"] == {"runs": 1, "recalled": 1, "shouted": "HI", "doubled": 2,
                            "model": real["data"]["model"], "github_key": True, "refused": REFUSAL}
    assert real["data"]["model"].startswith("[stub ")
    assert ("tools.execute", "refused") in real["methods"] and ("compose.do", "ok") in real["methods"]


def test_state_persists_in_its_file_and_fresh_starts_empty(bundle: Path) -> None:
    state = bundle / ".motet" / "state.json"
    for expected in (1, 2):
        with LocalRuntime(bundle, launcher="in-process") as rt:
            assert rt.call("probe").data["runs"] == expected
    assert json.loads(state.read_text())["project"]["local-probe:default"]["runs"]["value"] == 2
    with LocalRuntime(bundle, launcher="in-process", fresh=True, state_path=bundle / ".motet" / "other.json") as rt:
        assert rt.call("probe").data["runs"] == 1


def test_another_bundles_command_is_refused_or_answered_by_a_stub(bundle: Path) -> None:
    with LocalRuntime(bundle, launcher="in-process", fresh=True, stubs={"core.web_search": {"hits": []}}) as rt:
        answer = rt.serve_upcall("commands.run", {"call": "c1", "command_type": "crm.find", "data": {}})
        assert answer["error"]["name"] == "motet.bundle.PermissionRefused"
        assert "depends_on" in answer["error"]["message"]
        # A stub answers what a seat would run, but never what the policy refuses.
        refused = rt.serve_upcall("tools.execute", {"call": "c1", "name": "core.web_search", "params": {}})
        assert refused["error"]["details"]["reason"] == REFUSAL
        own = rt.serve_upcall("compose.do", {"call": "c1", "command": "local-probe.double", "data": {"n": 4}})
        assert own["result"]["data"] == {"n": 8}


PLATFORM_ROW = "platform credentials and tenant encryption keys belong to the platform"
PLATFORM_IDS = ("encryption:tenant:acme", "encryption:tenant:acme:previous", "openai_api_key", "platform:grant_key")


@pytest.mark.parametrize("launcher", ["plain", "in-process"])
def test_the_vault_refuses_platform_credentials_and_tenant_keys_whatever_the_manifest_names(
    bundle: Path, launcher: str
) -> None:
    """A seat's ``motet.vault`` raises ``PermissionError`` for these ids; ``credentials: ["*"]`` grants none.

    A bundle's own-space names are short words, so a platform id there is
    refused as a name (``ValueError``) and never reaches the vault.
    """
    manifest = bundle / "manifest.yaml"
    manifest.write_text(manifest.read_text().replace('credentials: ["github"]', 'credentials: ["*"]'))
    planted = {"credentials": {**{key: {"secret": key} for key in PLATFORM_IDS}, "github_token": {"token": "ghp"},
                               "bundle:local-probe:api_token": {"value": "tok-12345678"}},
               "api_keys": {"openai": "sk-local", "github": "ghp_local"}}
    (bundle / ".motet" / "vault.json").write_text(json.dumps(planted))
    with LocalRuntime(bundle, launcher=launcher, fresh=True) as rt:
        run = rt.call("vault_probe", {"credential_keys": [*PLATFORM_IDS, "api_token"],
                                      "shared_keys": [*PLATFORM_IDS, "github_token", "bundle:other:key"],
                                      "services": ["openai", "github", "platform:x"]})
        kept = dict(rt.vault["credentials"])
    assert run.ok, run.error
    for key in PLATFORM_IDS:
        if ":" in key:
            for method in ("get_credential", "store_credential", "delete_credential"):
                assert run.data[f"{method}:{key}"]["raised"] == "ValueError", (method, key)
                assert "is not a credential name" in run.data[f"{method}:{key}"]["message"]
        else:  # a short name is the bundle's own (bundle:local-probe:openai_api_key), never the platform's row
            assert run.data[f"get_credential:{key}"] == {"value": None}
        assert run.data[f"get_shared_credential:{key}"] == {
            "raised": "PermissionError",
            "message": f"motet.vault.get_shared_credential() cannot read {key!r}: {PLATFORM_ROW}"}, key
        assert kept[key] == {"secret": key}
    # The check is on the id the vault reads: get_api_key("openai") is openai_api_key.
    assert run.data["get_api_key:openai"] == {
        "raised": "PermissionError", "message": f"motet.vault.get_api_key() cannot read 'openai_api_key': {PLATFORM_ROW}"}
    assert run.data["get_bearer_token:openai"] == {"value": None}
    for method, suffix in (("get_api_key", "api_key"), ("get_bearer_token", "bearer_token")):
        assert run.data[f"{method}:platform:x"]["raised"] == "PermissionError", method
        assert f"'platform:x_{suffix}'" in run.data[f"{method}:platform:x"]["message"]
    # Another bundle's space is never a shared credential.
    assert run.data["get_shared_credential:bundle:other:key"]["raised"] == "PermissionError"
    # The bundle's own space: its secret reads, and store/delete reach bundle:local-probe:api_token.
    assert run.data["get_credential:api_token"] == {"value": {"value": "tok-12345678"}}
    assert run.data["store_credential:api_token"] == {"value": True}
    assert run.data["delete_credential:api_token"] == {"value": True}
    assert "bundle:local-probe:api_token" not in kept
    # Shared credentials and providers read as the tenant's.
    assert run.data["get_shared_credential:github_token"] == {"value": {"token": "ghp"}}
    assert run.data["get_api_key:github"] == {"value": "ghp_local"}


SIGN_IN = "oauth:tokens:google_workspace:local-tenant:default:local-user"
LOCKBOX_ENTRY = "lockbox:entry:github:local-tenant:_all:local-user"


@pytest.mark.parametrize("launcher", ["plain", "in-process"])
@pytest.mark.parametrize("declared", ['["*"]', '["oauth:tokens:*", "lockbox:entry:*"]'], ids=["star", "glob"])
def test_a_persons_sign_in_or_lockbox_entry_is_refused_whatever_the_manifest_names(
        bundle: Path, launcher: str, declared: str) -> None:
    """A seat never gives bundle code a person's own entry; the stand-in answers with the seat's
    ``PermissionError``, so an author finds out in their own tests, even with the row planted."""
    manifest = bundle / "manifest.yaml"
    manifest.write_text(manifest.read_text().replace('credentials: ["github"]', f"credentials: {declared}"))
    planted = {"credentials": {SIGN_IN: {"access_token": "ya29.planted"}, LOCKBOX_ENTRY: {"value": "ghp_planted"},
                               "github_token": {"token": "ghp"}}}
    (bundle / ".motet" / "vault.json").write_text(json.dumps(planted))
    with LocalRuntime(bundle, launcher=launcher, fresh=True) as rt:
        run = rt.call("vault_probe", {"shared_keys": [SIGN_IN, LOCKBOX_ENTRY, "github_token"],
                                      "services": [SIGN_IN]})
    assert run.ok, run.error
    for key, what in ((SIGN_IN, "a person's sign-in"), (LOCKBOX_ENTRY, "a person's Lockbox entry")):
        answer = run.data[f"get_shared_credential:{key}"]
        assert "value" not in answer and "planted" not in json.dumps(answer)
        assert answer["raised"] in ("PermissionError", "BundlePermissionRefused"), answer
        assert f"{what} is that person's own" in answer["message"]
        assert "call an MCP server's tool" in answer["message"]
    for method in ("get_api_key", "get_bearer_token"):
        assert "is that person's own" in run.data[f"{method}:{SIGN_IN}"]["message"], method
    if declared == '["*"]':
        assert run.data["get_shared_credential:github_token"] == {"value": {"token": "ghp"}}  # a shared one still reads


def test_a_persons_entry_is_refused_by_the_policy_before_the_helper(bundle: Path) -> None:
    """On a seat the upcall is judged by the policy first: ``PermissionRefused``, the same under any manifest."""
    with LocalRuntime(bundle, launcher="in-process", fresh=True, vault={"credentials": {SIGN_IN: {"access_token": "x"}}}) as rt:
        for declared in (["*"], [SIGN_IN], []):
            rt.permissions, _ = policy.parse_permissions({"permissions": {"credentials": declared}})
            answer = rt.serve_upcall("vault.get_shared_credential", {"call": "c1", "credential_key": SIGN_IN})
            assert answer["error"]["name"] == "motet.bundle.PermissionRefused", declared
            assert answer["error"]["details"]["area"] == "credentials"
            assert "a person's sign-in is that person's own" in answer["error"]["details"]["reason"]


def test_the_bundle_space_maps_names_as_a_seat_does(bundle: Path) -> None:
    """Own names land at the seat's ids; per-user values carry the principal; a missing required secret names itself."""
    with LocalRuntime(bundle, launcher="in-process", fresh=True, vault={}) as rt:
        run = rt.call("vault_probe", {"credential_keys": ["api_token", "region"], "user_keys": ["oauth"]})
        stored = dict(rt.vault["credentials"])
    assert run.ok, run.error
    assert run.data["get_credential:api_token"]["raised"] == "BundleSecretMissing"
    assert "'api_token' is not set" in run.data["get_credential:api_token"]["message"]
    assert run.data["get_credential:region"] == {"value": None}  # declared, not required
    assert run.data["store_credential:user:oauth"] == {"value": True}
    assert run.data["get_credential:user:oauth"] == {"value": {"value": "mine"}}
    assert run.data["delete_credential:user:oauth"] == {"value": True}
    assert stored == {}


def test_a_platform_vault_row_is_answered_as_a_seat_answers_the_helpers_own_error(bundle: Path) -> None:
    """The seat's servicer replies ``HelperError`` naming the builtin (not ``PermissionRefused``) after the manifest allowed it."""
    with LocalRuntime(bundle, launcher="in-process", fresh=True, vault={"api_keys": {"openai": "sk-local"}}) as rt:
        rt.permissions, _ = policy.parse_permissions({"permissions": {"credentials": ["*"]}})
        answer = rt.serve_upcall("vault.get_api_key", {"call": "c1", "service_name": "openai"})
        assert answer["error"]["name"] == "motet.bundle.HelperError"
        assert answer["error"]["details"] == {
            "exception": "PermissionError",
            "message": f"motet.vault.get_api_key() cannot read 'openai_api_key': {PLATFORM_ROW}"}
        # Undeclared, the manifest refuses first, as on a seat.
        rt.permissions, _ = policy.parse_permissions({"permissions": {"credentials": ["github"]}})
        refused = rt.serve_upcall("vault.get_shared_credential",
                                  {"call": "c1", "credential_key": "encryption:tenant:acme"})
        assert refused["error"]["name"] == "motet.bundle.PermissionRefused"
        # The bundle's own space needs no declaration; a required secret that is missing names itself.
        missing = rt.serve_upcall("vault.get_credential", {"call": "c1", "credential_key": "api_token"})
        assert missing["error"]["name"] == "motet.bundle.HelperError"
        assert missing["error"]["details"]["exception"] == "BundleSecretMissing"
        assert missing["error"]["details"]["name"] == "api_token"
        assert missing["error"]["details"]["bundle_id"] == "local-probe"


def test_every_upcall_is_served_with_a_conforming_answer(bundle: Path) -> None:
    """The stand-in is the conformance harness: no upcall of the interface goes unanswered."""

    def sample(schema: Dict[str, Any]) -> Any:
        if "enum" in schema:
            return schema["enum"][0]
        if "const" in schema:
            return schema["const"]
        if "anyOf" in schema:
            return sample(schema["anyOf"][0])
        kind = schema.get("type")
        kind = kind[0] if isinstance(kind, list) else kind
        return {"string": "x", "integer": 1, "number": 1, "boolean": False, "array": [], "object": {},
                "null": None}.get(kind, "x")

    full = {"memory": "read_write", "artifacts": "read_write", "conversations": "read_write", "models": "infer",
            "events": "publish_observe", "schedules": "manage", "tools": ["*"], "commands": ["*"], "agents": ["*"],
            "workflows": ["*"], "credentials": ["*"]}
    with LocalRuntime(bundle, launcher="in-process", fresh=True, stubs={"x": {"ok": True}}) as rt:
        rt.permissions, _ = policy.parse_permissions({"permissions": full})
        for method in interface().upcalls():
            if method == "events.observe":
                continue  # a streamed reply: served by the session (covered by the plain run)
            schema = interface().methods[method]["params"]
            params = {key: sample(schema["properties"][key]) for key in schema.get("required") or []}
            params["call"] = "c1"
            answer = rt.serve_upcall(method, params)
            if "error" in answer:
                assert answer["error"].get("code") != -32601, method
                assert answer["error"]["name"] != "motet.bundle.Protocol", (method, answer)
            else:
                assert validate_result(method, answer["result"]) == [], method
        assert rt.violations == []


def test_memory_forget_by_description_removes_only_matching_rows(bundle: Path) -> None:
    perms = {"memory": "read_write"}
    with LocalRuntime(bundle, launcher="in-process", fresh=True) as rt:
        rt.permissions, _ = policy.parse_permissions({"permissions": perms})
        for content in ("My favourite fruit is the persimmon", "My favourite colour is blue"):
            assert "result" in rt.serve_upcall("memory.store", {"call": "c1", "text": content})
        answer = rt.serve_upcall("memory.forget", {"call": "c1", "description": "the persimmon"})
        forgot = answer["result"]["result"]
        assert [f["text"] for f in forgot["forgotten"]] == ["My favourite fruit is the persimmon"]
        assert [m.text for m in rt.memory.facts] == ["My favourite colour is blue"]
        assert rt.violations == []


def test_conversation_search_needs_conversations_read_and_matches_seeded_messages(bundle: Path) -> None:
    with LocalRuntime(bundle, launcher="in-process", fresh=True) as rt:
        rt.permissions, _ = policy.parse_permissions({"permissions": {"tools": ["*"], "memory": "read_write"}})
        refused = rt.serve_upcall("conversations.search", {"call": "c1", "query": "boat"})
        assert refused["error"]["details"]["area"] == "commands" and "conversations read" in refused["error"]["message"]
        tool = rt.serve_upcall("tools.execute", {"call": "c1", "name": "core.conversation_search", "params": {}})
        assert tool["error"]["details"]["area"] == "conversations"

        rt.permissions, _ = policy.parse_permissions({"permissions": {"conversations": "read"}})
        rt.conversations["conv-boat"] = {"title": "Boats", "messages": [
            {"role": "user", "content": "Should we buy the blue boat?", "at": "2026-08-12T09:30:00Z"},
            {"role": "assistant", "content": "Yes.", "at": "2026-08-12T09:30:05Z"}]}
        found = rt.serve_upcall("conversations.search", {"call": "c1", "query": "Blue Boat"})["result"]["result"]
        assert found == {"results": [{"conversation_id": "conv-boat", "title": "Boats", "at": "2026-08-12T09:30:00Z",
                                      "date": "2026-08-12", "relevance": 1.0,
                                      "passages": [{"speaker": "you", "text": "Should we buy the blue boat?"}]}],
                         "date_range": None, "older": None}
        later = rt.serve_upcall("conversations.search", {"call": "c1", "query": "boat",
                                                         "since": "2026-09-01T00:00:00Z"})["result"]["result"]
        assert later == {"results": [], "date_range": {"phrase": None, "start": "2026-09-01T00:00:00Z", "end": None},
                         "older": None}
        assert rt.violations == []


def test_a_malformed_upcall_is_a_violation(bundle: Path) -> None:
    with LocalRuntime(bundle, launcher="in-process", fresh=True) as rt:
        answer = rt.serve_upcall("state.get", {"call": "c1"})
        assert answer["error"]["code"] == -32602
        assert any("missing 'key'" in v for v in rt.violations)
        unknown = rt.serve_upcall("state.wipe", {"call": "c1"})
        assert unknown["error"]["code"] == -32601


def test_every_upcall_has_a_place_in_the_policy() -> None:
    """A new upcall must be placed: checked by area, or deliberately free (lookups, state, streaming)."""
    free = {"context.replaying", "state.get", "state.set", "state.delete", "state.keys", "tools.get", "tools.list",
            "tools.describe", "agents.list", "agents.get", "models.list", "models.get", "workflows.list",
            "workflows.get", "schedules.list", "schedules.get", "commands.list", "commands.get",
            # the caller's own background runs: the runtime checks they are its own
            "workflows.status", "workflows.cancel",
            # the bundle's own credential space needs no declaration
            "vault.get_credential", "vault.store_credential", "vault.delete_credential"}
    nothing = policy.EMPTY
    for method in interface().upcalls():
        refused = policy.upcall_refusal("b", method, {"call": "c", "name": "core.x", "agent_id": "core.x",
                                                      "workflow_id": "w", "command": "core.x", "command_type": "core.x",
                                                      "target_command_type": "core.x", "credential_key": "k",
                                                      "service_name": "s", "conversation_id": "other",
                                                      "commands": [{"command": "core.x"}], "inputs": [{}]},
                                        permissions=nothing)
        assert (refused is None) == (method in free), method
    assert policy.upcall_refusal("b", "events.publish", {"event": {}}, permissions=nothing)[0] == "events"
    observing, _ = policy.parse_permissions({"permissions": {"events": {"observe": ["core.tool_execution_*"]}}})
    assert policy.upcall_refusal("b", "events.observe", {"event_types": ["core.tool_execution_completed"]},
                                 permissions=observing) is None
    assert "observe of 'core.agent_turn_completed'" in policy.upcall_refusal(
        "b", "events.observe", {"event_types": ["core.agent_turn_completed"]}, permissions=observing)[1]


def test_models_with_a_key_are_refused_under_ci(bundle: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    with pytest.raises(LocalRuntimeError, match="refused when CI is set"):
        LocalRuntime(bundle, launcher="in-process", models="key")
    LocalRuntime(bundle, launcher="in-process", models="key", allow_ci_models=True)


def test_the_bundle_container_runs_as_a_docker_seats_does() -> None:
    from motet.core.bundles.process import launcher
    from motet.core.distributed.seats import backends_docker as seats
    from motet_sdk.bundle_build import run

    assert (run.BUNDLE_MEMORY_MIB, run.BUNDLE_PIDS_MAX) == (launcher.DEFAULT_MEMORY_MIB, launcher.DEFAULT_PIDS_MAX)
    assert (run.BUNDLE_SOCKET_DIR, run.BUNDLE_CODE_DIR, run.BUNDLE_PROCESS_USER) == (
        seats.BUNDLE_SOCKET_DIR, seats.BUNDLE_CODE_DIR, seats.BUNDLE_PROCESS_USER)
    assert run.EGRESS_PORT == launcher.EGRESS_PORT
    args = run.bundle_container_args("n", volume="v", files_dir="/f", bundle_id="b", image="img", run_label="r")
    joined = " ".join(args)
    for flag in ("--user 65534:65534", "--cap-drop ALL", "--security-opt no-new-privileges", "--read-only",
                 "--network none", "--memory 512m", "--pids-limit 256", "-v /f:/bundle/b:ro"):
        assert flag in joined, flag
    # The command is the one a Docker seat's bundle container runs: the image's own SDK, its init then its host,
    # each on the runtime's interpreter isolated to the image's packages.
    from motet_sdk.bundle_runtimes import DEFAULT_RUNTIME, container_init_argv

    seat_host = launcher.container_host_argv(DEFAULT_RUNTIME, socket_path=f"{run.BUNDLE_SOCKET_DIR}/session.sock",
                                             bundle_dir=f"{run.BUNDLE_CODE_DIR}/b", bundle_id="b", slots=8)
    command = args[args.index("img") + 1:]
    assert command == container_init_argv(DEFAULT_RUNTIME, seat_host)
    assert command[:4] == ["/opt/python/3.14/bin/python3", "-I", "-S", "/opt/bundle/motet_sdk/process/init.py"]
    assert run.standin_argv(DEFAULT_RUNTIME)[:3] == ["/opt/python/3.14/bin/python3", "-I", "-S"]
    node_standin = run.standin_argv("node26")
    assert node_standin[:3] == ["/opt/python/3.14/bin/python3", "-I", "-S"]
    assert node_standin[5:7] == ["/opt/motet/sdk-python", "motet_sdk.local_runtime"]


def test_bundle_run_in_process_reports_and_exits_by_the_outcome(bundle: Path) -> None:
    from click.testing import CliRunner

    from motet_sdk.cli.bundle import bundle_group

    ok = CliRunner().invoke(bundle_group, ["run", "probe", str(bundle), "--in-process", "--fresh", "--json"])
    assert ok.exit_code == 0, ok.output
    report = json.loads(ok.output)
    assert report["result"]["data"]["refused"] == REFUSAL and report["refusals"][0]["method"] == "tools.execute"
    missing = CliRunner().invoke(bundle_group, ["run", "nope", str(bundle), "--in-process", "--fresh", "--json"])
    assert missing.exit_code == 1 and "no command or tool" in missing.output


def test_a_reconnect_the_runtime_drops_before_ready_connects_again(tmp_path: Path) -> None:
    """A listener closing for a quiesce can take a reconnect and drop it unanswered; the process must try again."""
    import socket
    import tempfile
    import threading

    from motet_sdk.process import wire
    from motet_sdk.process.host import Host

    directory = tempfile.mkdtemp(prefix="mrc-", dir="/tmp")
    path = f"{directory}/s.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen(2)
    host = Host("probe", path, slots=1)
    served = threading.Thread(target=host.serve, kwargs={"connect_timeout": 10.0}, daemon=True)
    served.start()
    try:
        dropped, _ = listener.accept()
        assert wire.read_frame(dropped)["method"] == "ready"
        dropped.close()  # no answer: the runtime's listener went away mid-handshake
        listener.settimeout(10.0)
        again, _ = listener.accept()
        ready = wire.read_frame(again)
        assert ready["method"] == "ready"
        again.sendall(wire.encode_frame(wire.result_reply(ready["id"], {"accepted": True, "protocol_version": 1,
                                                                          "interface_version": 1})))
        assert host._connected.wait(5.0)
    finally:
        host.stop()
        listener.close()
        served.join(5.0)
        shutil.rmtree(directory, ignore_errors=True)


def _session_pair() -> Any:
    """A stand-in session on one end of a socket pair; the other end plays the bundle process."""
    import socket

    from motet_sdk.local_runtime import _Session

    ours, theirs = socket.socketpair()
    violations: List[str] = []
    session = _Session(ours, lambda _m: None, lambda _m: None, violations.append)
    session.start()
    return session, theirs, violations


def _reply_then_close(session: Any, theirs: Any, request_id: int) -> None:
    from motet_sdk.process import wire

    theirs.sendall(wire.encode_frame(wire.result_reply(request_id, {"pong": True})))
    theirs.close()  # the reader handles every frame before it sees the end
    assert session.closed.wait(5.0)


def test_a_reply_after_its_request_timed_out_is_dropped_as_a_seat_drops_it() -> None:
    session, theirs, violations = _session_pair()
    try:
        from motet_sdk.process import wire

        with pytest.raises(TimeoutError):
            session.request("ping", {}, timeout=0.05)
        # The bundle process read the request before it answered late; a socket closed with the
        # request still unread resets the connection on Linux instead of ending it.
        assert wire.read_frame(theirs)["method"] == "ping"
        _reply_then_close(session, theirs, 1)
        assert violations == []
    finally:
        session.close()


def test_a_reply_to_a_request_never_sent_is_still_a_violation() -> None:
    session, theirs, violations = _session_pair()
    try:
        _reply_then_close(session, theirs, 99)
        assert violations == ["a reply to request 99, which is not pending"]
    finally:
        session.close()


def test_a_timed_out_call_whose_body_finishes_later_is_no_violation(tmp_path: Path) -> None:
    """The Python host answers a cancelled call once its body ends; the stand-in drops that reply."""
    slow = tmp_path / "slow-probe"
    (slow / "commands").mkdir(parents=True)
    (slow / "manifest.yaml").write_text(
        'format_version: "1"\ntype: tools\nnamespace: "slow-probe"\nname: "slow-probe"\nversion: "0.0.1"\n'
        "permissions: {}\n")
    (slow / "commands" / "slow.py").write_text(
        "import time\n"
        "from motet_sdk import BaseCommandData, MotetContext, motet\n\n\n"
        "class SlowData(BaseCommandData):\n"
        "    seconds: float = 0.6\n\n\n"
        "@motet.command(timeout_seconds=30)\n"
        "def slow(data: SlowData, motet: MotetContext) -> dict:\n"
        "    time.sleep(data.seconds)\n"
        "    motet.state.get('runs')\n"
        "    return {'done': True}\n")
    with LocalRuntime(slow, launcher="plain", fresh=True, egress=False) as runtime:
        timed_out = runtime.call("slow", {}, timeout=0.2)
        assert (timed_out.error or {}).get("name") == "motet.bundle.Timeout"
        import time

        time.sleep(1.5)  # past the body's end: its late reply has arrived by now
        after = runtime.call("slow", {"seconds": 0})
        assert after.ok, after.error
        assert runtime.report()["violations"] == []


def test_the_plain_launcher_runs_the_bundle_host_the_environment_names(
        bundle: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bundle process in another language: the command stands in for python -m motet_sdk.process.host."""
    seen: Dict[str, Any] = {}

    class _Launched(Exception):
        pass

    def _popen(argv: Any, **_kwargs: Any) -> None:
        seen["argv"] = list(argv)
        raise _Launched()

    monkeypatch.setattr(local_runtime.subprocess, "Popen", _popen)
    monkeypatch.setenv(ENV_LOCAL_BUNDLE_HOST, "node --disable-proto=throw '/opt/sdk/host.ts'")
    runtime = LocalRuntime(bundle, launcher="plain", fresh=True, egress=False)
    try:
        with pytest.raises(_Launched):
            runtime.start()
    finally:
        runtime.stop()
    argv = seen["argv"]
    assert argv[:4] == ["node", "--disable-proto=throw", "/opt/sdk/host.ts", "serve"]
    assert argv[argv.index("--bundle") + 1] == str(bundle.resolve())
    assert argv[argv.index("--socket") + 1] == runtime.socket_path


def test_the_local_proxy_is_held_to_the_hosts_the_bundle_declares(tmp_path: Path) -> None:
    def tree(name: str, exec_yaml: str = "") -> Path:
        root = tmp_path / name
        (root / "config").mkdir(parents=True)
        if exec_yaml:
            (root / "config" / "exec.yaml").write_text(exec_yaml, encoding="utf-8")
        return root

    assert local_runtime.bundle_hosts(tree("undeclared")) is None
    assert local_runtime.bundle_hosts(tree("open", "network: open\n")) is None
    assert local_runtime.bundle_hosts(tree("none", "network: none\n")) == ()
    assert local_runtime.bundle_hosts(tree("listed", "network:\n  hosts: [api.crm.example]\n")) == ("api.crm.example",)
    # A declaration lint would refuse stops the local run with the cause, where a seat leaves the process no network.
    with pytest.raises(LocalRuntimeError, match="network declaration does not read"):
        local_runtime.bundle_hosts(tree("bad", "network:\n  hosts: []\n"))


def test_a_published_event_goes_out_as_the_calls_tenant(bundle: Path) -> None:
    """The stand-in applies the servicer's rule to a notification that skipped the SDK's own check."""
    with LocalRuntime(bundle, launcher="in-process", fresh=True) as rt:
        rt.serve_notification("events.publish", {"call": "c1", "event": {"kind": "x", "data": {"tenant_id": "globex"}}})
        rt.serve_notification("events.publish", {"call": "c1", "event": {"kind": "y", "data": {"n": 1}}})
        rt.serve_notification("events.publish", {"call": "c1", "event": {"kind": "core.x"}})
        assert [(e["kind"], e["data"]) for e in rt.published] == [("local-probe.y", {"n": 1, "tenant_id": "local"})]
        assert rt.published[0]["provenance"]["publisher"] == "local-probe" and rt.published[0]["event_id"]
        refused = [u for u in rt.upcalls if u.method == "events.publish" and u.outcome == "refused"]
        assert len(refused) == 2 and "names tenant 'globex'" in refused[0].detail
        assert "publishes only local-probe" in refused[1].detail


WATCHER_MANIFEST = """format_version: "1"
type: tools
namespace: watcher
name: watcher
version: "1.0.0"
description: "Event handlers for LocalRuntime.emit."
run_as: ["watcher/bot"]
permissions:
  events:
    publish: true
    observe: ["core.tool_execution_*", "watcher.*"]
    observe_scope: tenant
"""

WATCHER_COMMANDS = '''
from typing import Any

from motet_sdk import MotetContext, motet
from motet_sdk.events import CommandCompleted, EventBatch, MotetEvent


@motet.on("core.tool_execution_completed", where={"tool_name": "mcp.github.*"}, batch=5, run_as="watcher/bot")
def on_github(events: EventBatch[CommandCompleted], motet: MotetContext) -> None:
    for event in events:
        motet.state.set(f"seen:{event.event_id}", {"tool": event.data.tool_name, "model": type(event).__name__})
        motet.events.publish({"kind": "noticed", "data": {"tool": event.data.tool_name}})


@motet.on("watcher.noticed")
def on_noticed(events: EventBatch[MotetEvent], motet: MotetContext) -> None:
    motet.state.set("noticed", len(events))


@motet.on("core.agent_turn_completed")
def not_observed(events: EventBatch[MotetEvent], motet: MotetContext) -> None:
    raise AssertionError("the platform would not subscribe this handler")
'''


@pytest.mark.parametrize("launcher", ["plain", "in-process"])
def test_emit_runs_the_handlers_the_platform_would_subscribe_with_its_matching_rules(tmp_path: Path, launcher: str) -> None:
    bundle = tmp_path / "watcher"
    (bundle / "commands").mkdir(parents=True)
    (bundle / "manifest.yaml").write_text(WATCHER_MANIFEST)
    (bundle / "commands" / "watch.py").write_text(WATCHER_COMMANDS)

    def tool_done(tool: str) -> Dict[str, Any]:
        return {"kind": "core.tool_execution_completed",
                "data": {"command_id": "c1", "command_type": "core.tool_execution", "status": "success",
                         "tool_name": tool}}

    with LocalRuntime(bundle, launcher=launcher, fresh=True) as rt:
        assert [h["name"] for h in rt.described["handlers"]] == ["watcher.not_observed", "watcher.on_github",
                                                                 "watcher.on_noticed"]
        results = rt.emit(tool_done("mcp.github.list_prs"), tool_done("mcp.slack.post"),
                          {"kind": "core.agent_turn_completed", "data": {"command_id": "c2", "command_type": "core.agent_turn",
                                                                         "status": "success"}})
        assert [(r.name, r.ok) for r in results] == [("watcher.on_github", True)], [r.error for r in results]
        published = list(rt.published)
        assert [(e["kind"], e["data"]["tool"]) for e in published] == [("watcher.noticed", "mcp.github.list_prs")]
        assert published[0]["provenance"]["publisher"] == "watcher"
        # The bundle's own event, published by the handler, reaches its other handler.
        again = rt.emit(*published)
        assert [(r.name, r.ok) for r in again] == [("watcher.on_noticed", True)]
        assert rt.violations == []


@pytest.mark.parametrize("launcher", ["plain", "in-process"])
def test_emit_runs_one_batch_per_project_in_that_project(tmp_path: Path, launcher: str) -> None:
    """As a seat does: a handler's batch holds one project's events, and its project state is that project's."""
    bundle = tmp_path / "watcher"
    (bundle / "commands").mkdir(parents=True)
    (bundle / "manifest.yaml").write_text(WATCHER_MANIFEST)
    (bundle / "commands" / "watch.py").write_text(WATCHER_COMMANDS)

    def github(event_id: str, project: str = "") -> Dict[str, Any]:
        event: Dict[str, Any] = {"kind": "core.tool_execution_completed", "event_id": event_id,
                                 "data": {"command_id": "c1", "command_type": "core.tool_execution", "status": "success",
                                          "tool_name": "mcp.github.list_prs"}}
        if project:
            event["provenance"] = {"project_id": project}
        return event

    with LocalRuntime(bundle, launcher=launcher, fresh=True) as rt:
        results = rt.emit(github("e-sales", "sales"), github("e-default"), github("e-sales-2", "sales"))
        assert [(r.name, r.ok) for r in results] == [("watcher.on_github", True), ("watcher.on_github", True)]
        # Each call wrote its project's state (scope="project" is the default) and published there.
        assert rt.state.get("project", "watcher:sales", "seen:e-sales") is not None
        assert rt.state.get("project", "watcher:sales", "seen:e-sales-2") is not None
        assert rt.state.get("project", "watcher:default", "seen:e-default") is not None
        assert rt.state.get("project", "watcher:default", "seen:e-sales") is None
        assert sorted(e["provenance"]["project_id"] for e in rt.published) == ["default", "sales", "sales"]
        assert rt.violations == []


def test_memory_facts_supersede_by_subject_and_forget_takes_the_old_one(bundle: Path) -> None:
    with LocalRuntime(bundle, launcher="in-process", fresh=True) as rt:
        rt.permissions, _ = policy.parse_permissions({"permissions": {"memory": "read_write"}})
        rt.serve_upcall("memory.store", {"call": "c1", "text": "Lives in Boston",
                                         "source": "user_stated", "subject": "Home City"})
        moved = rt.serve_upcall("memory.store", {"call": "c1", "text": "Lives in Lisbon",
                                                 "source": "user_stated", "subject": "home city"})
        assert [m["text"] for m in moved["result"]["result"]["superseded"]] == ["Lives in Boston"]
        assert [m["text"] for m in rt.serve_upcall("memory.recall", {"call": "c1", "query": "lives"})["result"]["facts"]] == [
            "Lives in Lisbon"]
        history = rt.serve_upcall("memory.recall", {"call": "c1", "query": "lives",
                                                    "include_superseded": True})["result"]["facts"]
        assert [(f["text"], f["status"]) for f in history] == [("Lives in Lisbon", "current"),
                                                               ("Lives in Boston", "superseded")]
        forgot = rt.serve_upcall("memory.forget", {"call": "c1", "memory_ids": [moved["result"]["result"]["id"]]})
        assert [f["text"] for f in forgot["result"]["result"]["cascaded"]] == ["Lives in Boston"]
        assert rt.memory.facts == []
        refused = rt.serve_upcall("memory.store", {"call": "c1", "text": "x", "source": "admin"})
        assert "error" in refused


def test_memory_forget_by_subject_takes_the_current_fact_and_the_ones_it_replaced(bundle: Path) -> None:
    with LocalRuntime(bundle, launcher="in-process", fresh=True) as rt:
        rt.permissions, _ = policy.parse_permissions({"permissions": {"memory": "read_write"}})
        for content in ("Lives in Boston", "Lives in Lisbon"):
            rt.serve_upcall("memory.store", {"call": "c1", "text": content,
                                             "source": "user_stated", "subject": "home city"})
        rt.serve_upcall("memory.store", {"call": "c1", "text": "Likes mango",
                                         "source": "user_stated", "subject": "favourite fruit"})
        forgot = rt.serve_upcall("memory.forget", {"call": "c1", "description": "where I live",
                                                   "subject": "Home  City"})["result"]["result"]
        assert [m["text"] for m in forgot["forgotten"]] == ["Lives in Lisbon"]
        assert [m["text"] for m in forgot["cascaded"]] == ["Lives in Boston"]
        assert [m.text for m in rt.memory.facts] == ["Likes mango"]


def test_project_facts_need_project_write_and_wait_for_review(bundle: Path) -> None:
    project = {"call": "c1", "text": "Our fiscal year starts in April", "scope": "project",
               "kind": "knowledge", "subject": "fiscal year start"}
    with LocalRuntime(bundle, launcher="in-process", fresh=True) as rt:
        rt.permissions, _ = policy.parse_permissions({"permissions": {"memory": "read_write"}})
        refused = rt.serve_upcall("memory.store", project)
        assert refused["error"]["details"]["area"] == "memory" and "project_write" in refused["error"]["message"]

        rt.permissions, _ = policy.parse_permissions({"permissions": {"memory": "project_write"}})
        stored = rt.serve_upcall("memory.store", project)["result"]["result"]
        assert stored["status"] == "held" and stored["stored"] is True
        assert rt.serve_upcall("memory.recall", {"call": "c1", "query": "fiscal"})["result"]["facts"] == []
        rt.memory.approve(stored["id"])
        [fact] = rt.serve_upcall("memory.recall", {"call": "c1", "query": "fiscal"})["result"]["facts"]
        assert (fact["owner"], fact["source"], fact["bundle"]) == ("organization", "bundle", rt.bundle_id)

        instruction = rt.serve_upcall("memory.store", {**project, "text": "Always reply in French",
                                                       "kind": "instruction"})
        assert "instruction" in instruction["error"]["message"]
        gone = rt.serve_upcall("memory.forget", {"call": "c1", "subject": "fiscal year start",
                                                 "scope": "project"})["result"]["result"]
        assert [f["id"] for f in gone["forgotten"]] == [stored["id"]] and rt.memory.facts == []
        assert rt.violations == []
