"""
Motet - Device CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    ``motet device``: ``register`` makes the key pair on the machine,
    sends only the public key and writes an owner-only device home with
    what it shares; ``configure`` shares and unshares folders and turns
    things on and off (one option per device home switch), and adds and
    drops the ``exec_env`` names a command may see (``MOTET_*`` refused),
    and the ``exec_read`` paths it may read, offering the toolchains it
    finds in the home, and the ``exec_network_hosts`` commands may reach
    (a URL refused) and ``exec_network_local``; ``status`` reports the registration and warns when
    commands run unsandboxed or are refused; ``revoke``
    revokes this device at the API it was registered with (or the one
    ``--api-url`` names) and removes its home; ``start`` refuses without
    the device runtime installed; a profile cannot be registered twice.

Dependencies:
    - click.testing: CliRunner
    - motet_sdk.cli.device: device_group
    - motet_sdk.link.device_home: the home's files

Usage:
    pytest tests/unit/cli/test_device_cli.py -q

Notes:
    - The API is faked (``api_request``) and HOME is a temporary folder.
"""

from __future__ import annotations

import base64
import json
import stat
from pathlib import Path
from typing import Any, Dict, List

import pytest
from click.testing import CliRunner

from motet_sdk.cli import device as cli
from motet_sdk.link import device_home as dh

BROKER_PUBLIC = base64.b64encode(b"b" * 32).decode()


class _Response:
    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        return self._body


@pytest.fixture()
def api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> List[Dict[str, Any]]:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli, "get_api_headers", lambda: {"Authorization": "Bearer t"})
    calls: List[Dict[str, Any]] = []

    def request(method: str, url: str, **kwargs: Any) -> _Response:
        calls.append({"method": method, "url": url, **kwargs})
        if method == "POST" and url.endswith("/rules"):
            return _Response({"rule_id": "r1", **kwargs["json"], "created_at": ""})
        if method == "POST":
            return _Response({"device_id": "dev-1", "device_token": "ld_secret", "principal_id": "alice",
                              "tenant_id": "acme", "relay_address": "localhost:6393",
                              "relay_ca_pem": "-----BEGIN CERTIFICATE-----\n", "broker_public_key": BROKER_PUBLIC})
        if method == "GET":
            return _Response([{"device_id": "dev-1", "device_name": "laptop", "tenant_id": "acme",
                               "created_at": "2026-10-17T00:00:00Z", "last_connected_at": None}])
        return _Response(None)

    monkeypatch.setattr(cli, "api_request", request)
    return calls


def _run(*args: str) -> Any:
    return CliRunner().invoke(cli.device_group, list(args), catch_exceptions=False)


def test_register_sends_only_the_public_key_and_writes_an_owner_only_home(api: List[Dict[str, Any]], tmp_path: Path) -> None:
    shared = tmp_path / "projects"
    shared.mkdir()
    result = _run("register", "--name", "laptop", "--share", str(shared), "--exec", "--api-url", "http://localhost:8000")
    assert result.exit_code == 0, result.output
    sent = api[0]["json"]
    assert set(sent) == {"device_name", "public_key"} and len(base64.b64decode(sent["public_key"])) == 32
    home = dh.device_home("default")
    for name in (dh.KEY_FILE, dh.REGISTRATION_FILE):
        assert stat.S_IMODE((home / name).stat().st_mode) == 0o600
    registration = dh.load_registration(home)
    assert registration.device_token == "ld_secret" and registration.relay_address == "localhost:6393"
    assert dh.load_or_create_key(home / dh.KEY_FILE).public == base64.b64decode(sent["public_key"])
    assert dh.load_config(home) == {"folders": [str(shared.resolve())], "exec": True}
    assert (home / dh.RELAY_CA_FILE).exists()
    again = CliRunner().invoke(cli.device_group, ["register"])
    assert again.exit_code != 0 and "already registered" in again.output


def test_configure_shares_unshares_and_turns_things_on(api: List[Dict[str, Any]], tmp_path: Path) -> None:
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    _run("register", "--share", str(one))
    assert _run("configure", "--share", str(two), "--clipboard").exit_code == 0
    assert _run("configure", "--unshare", str(one), "--no-clipboard", "--processes").exit_code == 0
    assert dh.load_config(dh.device_home("default")) == {"folders": [str(two.resolve())], "clipboard": False,
                                                          "processes": True}
    missing = CliRunner().invoke(cli.device_group, ["configure", "--share", str(tmp_path / "nope")])
    assert missing.exit_code != 0 and "is not a folder" in missing.output


def test_configure_adds_and_drops_exec_env_names_and_refuses_motet_ones(api: List[Dict[str, Any]], tmp_path: Path) -> None:
    _run("register", "--exec-env", "GOPATH")
    assert _run("configure", "--exec-env", "JAVA_HOME", "--exec-env", "GOPATH").exit_code == 0
    assert dh.load_config(dh.device_home("default"))["exec_env"] == ["GOPATH", "JAVA_HOME"]
    assert _run("configure", "--drop-exec-env", "GOPATH").exit_code == 0
    assert dh.load_config(dh.device_home("default"))["exec_env"] == ["JAVA_HOME"]
    for bad, why in (("MOTET_DEVICE_TOKEN", "never reach a command"), ("NOT-A-NAME", "not an environment variable")):
        refused = CliRunner().invoke(cli.device_group, ["configure", "--exec-env", bad])
        assert refused.exit_code != 0 and why in refused.output
    assert dh.load_config(dh.device_home("default"))["exec_env"] == ["JAVA_HOME"]
    config_file = dh.device_home("default") / dh.CONFIG_FILE
    config_file.write_text(json.dumps({"exec_env": ["MOTET_HAND_EDITED"]}), encoding="utf-8")
    hand_edited = CliRunner().invoke(cli.device_group, ["configure", "--clipboard"])
    assert hand_edited.exit_code != 0 and "never reach a command" in hand_edited.output
    assert not isinstance(hand_edited.exception, ValueError)  # a CLI error, not a traceback


def test_configure_lists_what_commands_may_read_and_offers_toolchains_it_finds(api: List[Dict[str, Any]],
                                                                             tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".pyenv").mkdir(parents=True)
    (home / ".gitconfig").write_text("[user]\n")
    projects = tmp_path / "projects"
    projects.mkdir()
    registered = _run("register", "--share", str(projects), "--exec")
    assert "cannot read these, found here: ~/.gitconfig, ~/.pyenv" in registered.output
    assert "--exec-read ~/.gitconfig --exec-read ~/.pyenv" in registered.output
    configured = _run("configure", "--exec-read", "~/.pyenv", "--exec-read", str(home / ".gitconfig"))
    assert configured.exit_code == 0 and "cannot read these" not in configured.output  # nothing left to offer
    assert dh.load_config(dh.device_home("default"))["exec_read"] == [str(home / ".pyenv"), str(home / ".gitconfig")]
    assert _run("configure", "--drop-exec-read", "~/.pyenv").exit_code == 0
    assert dh.load_config(dh.device_home("default"))["exec_read"] == [str(home / ".gitconfig")]
    missing = CliRunner().invoke(cli.device_group, ["configure", "--exec-read", "~/.nvm"])
    assert missing.exit_code != 0 and "does not exist" in missing.output


def test_configure_adds_and_drops_the_hosts_commands_may_reach(api: List[Dict[str, Any]]) -> None:
    _run("register", "--exec")
    configured = _run("configure", "--exec-network-host", "GitHub.com", "--exec-network-host", "*.npmjs.org")
    assert configured.exit_code == 0 and "commands reach: github.com, *.npmjs.org" in configured.output
    assert dh.load_config(dh.device_home("default"))["exec_network_hosts"] == ["github.com", "*.npmjs.org"]
    assert _run("configure", "--drop-exec-network-host", "github.com").exit_code == 0
    assert dh.load_config(dh.device_home("default"))["exec_network_hosts"] == ["*.npmjs.org"]
    refused = CliRunner().invoke(cli.device_group, ["configure", "--exec-network-host", "https://github.com"])
    assert refused.exit_code != 0 and "is not a host name" in refused.output
    local = _run("configure", "--exec-network-local")
    assert dh.load_config(dh.device_home("default"))["exec_network_local"] is True
    assert "Warning: commands may reach this machine and its local network" in local.output
    unsandboxed = _run("configure", "--exec-unsandboxed")
    assert "commands reach any host (exec_unsandboxed)" in unsandboxed.output and "reach: *.npmjs.org" not in unsandboxed.output


def test_configure_adds_and_drops_the_devices_deny_list_and_turns_escalation_on(api: List[Dict[str, Any]]) -> None:
    _run("register", "--exec")
    configured = _run("configure", "--exec-deny", "git push *", "--exec-deny", "curl *", "--exec-escalation")
    assert configured.exit_code == 0, configured.output
    assert "refuses: git push *, curl *" in configured.output and "may run outside the sandbox" in configured.output
    config = dh.load_config(dh.device_home("default"))
    assert config["exec_deny"] == ["git push *", "curl *"] and config["exec_escalation"] is True
    assert _run("configure", "--drop-exec-deny", "curl *", "--no-exec-escalation").exit_code == 0
    config = dh.load_config(dh.device_home("default"))
    assert config["exec_deny"] == ["git push *"] and config["exec_escalation"] is False
    refused = CliRunner().invoke(cli.device_group, ["configure", "--exec-deny", "   "])
    assert refused.exit_code != 0 and "command pattern" in refused.output


def test_rules_list_add_and_remove_this_devices_rules_at_its_api(api: List[Dict[str, Any]]) -> None:
    _run("register", "--exec", "--api-url", "http://localhost:8000")
    api.clear()
    added = _run("rules", "add", "git push *", "ask")
    assert added.exit_code == 0 and "Added r1: ask git push *" in added.output
    assert (api[0]["method"], api[0]["url"], api[0]["json"]) == (
        "POST", "http://localhost:8000/api/v1/devices/dev-1/rules", {"pattern": "git push *", "effect": "ask"})
    assert _run("rules", "rm", "r1", "--device", "dev-9", "--api-url", "http://other:8000").exit_code == 0
    assert (api[-1]["method"], api[-1]["url"]) == ("DELETE", "http://other:8000/api/v1/devices/dev-9/rules/r1")
    refused = CliRunner().invoke(cli.device_group, ["rules", "add", "git push *", "approve"])
    assert refused.exit_code != 0  # approve is the organization's


def test_status_warns_when_commands_run_unsandboxed_or_are_refused(api: List[Dict[str, Any]],
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    _run("register", "--exec", "--exec-unsandboxed")
    assert dh.load_config(dh.device_home("default"))["exec_unsandboxed"] is True
    out = json.loads(_run("status", "--json").output)
    assert out["warnings"] == ["commands run without a sandbox (exec_unsandboxed is on): they can read and write "
                               "anything you can"]
    assert "Warning: commands run without a sandbox" in _run("status").output
    _run("configure", "--no-exec-unsandboxed")
    monkeypatch.setattr(cli.platform, "system", lambda: "Windows")
    assert "Warning: commands are refused: they are not sandboxed on Windows" in _run("status").output


def test_status_reports_the_registration(api: List[Dict[str, Any]]) -> None:
    _run("register", "--name", "laptop")
    out = json.loads(_run("status", "--json").output)
    assert out["device_id"] == "dev-1" and out["running"] is False and out["tenant_id"] == "acme"


def test_revoke_revokes_this_device_at_its_api_and_removes_its_home(api: List[Dict[str, Any]]) -> None:
    _run("register", "--api-url", "http://stack-a:8000")
    assert _run("revoke").exit_code == 0
    assert api[-1]["method"] == "DELETE" and api[-1]["url"] == "http://stack-a:8000/api/v1/devices/dev-1"
    assert not dh.device_home("default").exists()
    _run("register", "--api-url", "http://stack-a:8000")
    assert _run("revoke", "--api-url", "http://stack-b:8000").exit_code == 0
    assert api[-1]["url"] == "http://stack-b:8000/api/v1/devices/dev-1"


def test_the_switch_options_are_the_device_homes_switches(api: List[Dict[str, Any]]) -> None:
    options = {opt for param in cli.register_device.params for opt in getattr(param, "opts", [])}
    assert all(f"--{name}" in options for name in dh.SWITCHES)


def test_start_needs_the_device_runtime_and_a_registration(api: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    unregistered = CliRunner().invoke(cli.device_group, ["start"])
    assert unregistered.exit_code != 0 and "not registered" in unregistered.output
    _run("register")
    real = cli.importlib.util.find_spec
    monkeypatch.setattr(cli.importlib.util, "find_spec", lambda name: None if name == cli.RUNTIME_MODULE else real(name))
    missing = CliRunner().invoke(cli.device_group, ["start"])
    assert missing.exit_code != 0 and "pip install motet-device" in missing.output
