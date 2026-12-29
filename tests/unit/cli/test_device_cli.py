"""
Motet - Device CLI Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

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
import os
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
    monkeypatch.setattr(cli.service, "supported", lambda: False)  # no test touches the real service manager
    return calls


class _Runtime:
    """A stand-in for the background runtime: ``_start`` gives it a pid (this process's) and a link state."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, state: str = dh.LINK_CONNECTED, error: Any = None) -> None:
        self.state, self.error = state, error
        self.starts: List[bool] = []
        self.restarts = 0
        self.login_item = False
        self.pid = os.getpid()
        monkeypatch.setattr(cli, "LINK_WAIT_SECONDS", 0.0)
        monkeypatch.setattr(cli, "STOP_WAIT_SECONDS", 0.0)
        monkeypatch.setattr(cli, "_runtime_argv", lambda profile: ["python", "-m", cli.RUNTIME_MODULE])
        monkeypatch.setattr(cli, "_start", self._start)
        monkeypatch.setattr(cli.os, "kill", lambda pid, sig: None)
        monkeypatch.setattr(cli.service, "installed", lambda profile: self.login_item)
        monkeypatch.setattr(cli.service, "remove", self._remove)
        monkeypatch.setattr(cli.service, "restart", self._restart)
        monkeypatch.setattr(cli.service, "service_path", lambda profile: Path("/login-items") / profile)

    def _up(self, profile: str) -> None:
        home = dh.device_home(profile)
        (home / dh.PID_FILE).write_text(str(self.pid))
        dh.save_link_state(home, self.state, error=self.error)

    def _start(self, profile: str, *, at_login: bool) -> int:
        self.starts.append(at_login)
        self.login_item = self.login_item or at_login
        self._up(profile)
        return self.pid

    def _restart(self, profile: str) -> None:
        self.restarts += 1
        (dh.device_home(profile) / dh.PID_FILE).unlink(missing_ok=True)
        self.pid = os.getppid()  # a new process
        self._up(profile)
        record = json.loads((dh.device_home(profile) / dh.LINK_FILE).read_text())
        (dh.device_home(profile) / dh.LINK_FILE).write_text(json.dumps({**record, "pid": self.pid}))

    def _remove(self, profile: str) -> bool:
        had, self.login_item = self.login_item, False
        return had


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


def test_start_and_status_say_whether_the_device_is_connected(api: List[Dict[str, Any]],
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """A running device that cannot connect is not reported as fine: start and status carry the runtime's error."""
    _run("register", "--name", "laptop")
    runtime = _Runtime(monkeypatch, dh.LINK_FAILED, "certificate verify failed")
    started = _run("start")
    assert started.exit_code == 0, started.output
    assert "not connected: certificate verify failed. It keeps trying" in started.output
    assert "not connected: certificate verify failed" in _run("status").output
    out = json.loads(_run("status", "--json").output)
    assert out["running"] is True and out["at_login"] is False
    assert (out["link"]["state"], out["link"]["error"]) == ("failed", "certificate verify failed")
    runtime.state, runtime.error = dh.LINK_LINKED, None
    runtime._up("default")
    assert "connected; your agents can use it" in _run("status").output
    # A link file left by an earlier run says nothing about this one.
    home = dh.device_home("default")
    # Not pid 1: pytest itself is process 1 in the Docker test runner.
    earlier = os.getpid() + 1
    (home / dh.LINK_FILE).write_text(json.dumps({"state": "linked", "error": None, "pid": earlier, "since": ""}))
    assert json.loads(_run("status", "--json").output)["link"] is None
    assert "connecting" in _run("status").output


def test_configure_restarts_a_running_device_unless_told_not_to(api: List[Dict[str, Any]],
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    _run("register")
    assert "Restart" not in _run("configure", "--clipboard").output  # not running: nothing to restart
    runtime = _Runtime(monkeypatch)
    _run("start")
    result = _run("configure", "--no-clipboard")
    assert "Restarted to apply it" in result.output and "connected" in result.output
    assert runtime.starts == [False, False]
    held = _run("configure", "--clipboard", "--no-restart")
    assert "Restart to apply: motet device stop && motet device start" in held.output
    assert runtime.starts == [False, False]
    # A device its login item runs is restarted through the login item, and keeps it.
    runtime.login_item = True
    assert "Restarted to apply it" in _run("configure", "--no-clipboard").output
    assert runtime.restarts == 1 and runtime.login_item is True and runtime.starts == [False, False]


def test_start_at_login_and_stop_takes_it_back_out(api: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    _run("register", "--exec-env", "GOPATH")
    runtime = _Runtime(monkeypatch)
    both = CliRunner().invoke(cli.device_group, ["start", "--foreground", "--at-login"])
    assert both.exit_code != 0 and "cannot be used together" in both.output
    started = _run("start", "--at-login")
    assert runtime.starts == [True] and "It starts each time you log in (/login-items/default)" in started.output
    assert "but not GOPATH" in started.output  # what a command will not see when started at login
    assert json.loads(_run("status", "--json").output)["at_login"] is True
    again = CliRunner().invoke(cli.device_group, ["start"])
    assert again.exit_code != 0 and "already running" in again.output
    stopped = _run("stop")
    assert "Stopped device" in stopped.output and "It no longer starts at login" in stopped.output
    assert runtime.login_item is False and not (dh.device_home("default") / dh.PID_FILE).exists()
    # A device started from a terminal is handed to the login item.
    _run("start")
    _run("start", "--at-login")
    assert runtime.starts == [True, False, True] and runtime.login_item is True
    assert _run("revoke").exit_code == 0 and runtime.login_item is False


def test_connect_registers_and_starts_in_one_command(api: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
                                                     tmp_path: Path) -> None:
    runtime = _Runtime(monkeypatch)
    result = _run("connect", "--name", "laptop", "--clipboard", "--api-url", "http://localhost:8000")
    assert result.exit_code == 0, result.output
    assert "Registered 'laptop'" in result.output
    assert "Device 'laptop' is running" in result.output and "connected; your agents can use it" in result.output
    assert [c["method"] for c in api] == ["POST"] and runtime.starts == [False]
    assert dh.load_config(dh.device_home("default")) == {"folders": [], "clipboard": True}
    # Again with nothing new: no second registration, no restart.
    again = _run("connect")
    assert "is running" in again.output and len(api) == 1 and runtime.starts == [False]
    # Again with a change: applied, and the running device restarts.
    shared = tmp_path / "projects"
    shared.mkdir()
    changed = _run("connect", "--share", str(shared))
    assert str(shared.resolve()) in changed.output and runtime.starts == [False, False] and len(api) == 1
    # Stopped: connect starts it.
    _run("stop")
    assert "is running" in _run("connect").output and runtime.starts == [False, False, False]


def test_connect_signs_in_when_there_is_no_sign_in_or_it_has_ended(api: List[Dict[str, Any]],
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    _Runtime(monkeypatch)
    signed_in: List[str] = []
    state = {"credential": False, "expired": True}

    def headers() -> Dict[str, str]:
        if not state["credential"]:
            raise cli.click.ClickException("Not signed in to http://localhost:8000.")
        return {"Authorization": "Bearer t"}

    def sign_in(ctx: Any, api_url: str) -> None:
        signed_in.append(api_url)
        state["credential"] = True

    real = cli.api_request

    def request(method: str, url: str, **kwargs: Any) -> Any:
        if state["expired"] and method == "POST":
            state["expired"] = False
            raise cli.CliError("Your sign-in to http://localhost:8000 has expired", kind="auth", status=401)
        return real(method, url, **kwargs)

    monkeypatch.setattr(cli, "get_api_headers", headers)
    monkeypatch.setattr(cli, "_sign_in", sign_in)
    monkeypatch.setattr(cli, "api_request", request)
    result = _run("connect", "--clipboard", "--api-url", "http://localhost:8000")
    assert result.exit_code == 0, result.output
    # Once because nothing was stored, once more because the stored sign-in had ended.
    assert signed_in == ["http://localhost:8000", "http://localhost:8000"]
    assert dh.load_registration(dh.device_home("default")).device_id == "dev-1"


def test_connect_asks_what_to_share_in_a_terminal_and_says_when_nothing_is_shared(
        api: List[Dict[str, Any]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _Runtime(monkeypatch)
    nothing = _run("connect")  # not a terminal: nothing is asked and nothing is shared
    assert "It shares nothing yet" in nothing.output
    assert dh.load_config(dh.device_home("default")) == {"folders": []}
    shared = tmp_path / "projects"
    shared.mkdir()
    asked = cli._asked_config  # the prompts, answered: clipboard yes, a folder, commands no, processes yes
    answers = iter([True, False, True])
    monkeypatch.setattr(cli.click, "confirm", lambda text, default=False: next(answers))
    monkeypatch.setattr(cli.click, "prompt", lambda text, default="", show_default=False: str(shared))
    assert asked({}) == {"clipboard": True, "folders": [str(shared.resolve())], "exec": False, "processes": True}
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    answers = iter([False])
    monkeypatch.setattr(cli.click, "prompt", lambda text, default="", show_default=False: "")
    assert asked({"folders": []}) == {"folders": [], "clipboard": False}


def test_the_login_item_is_a_launchd_agent_on_macos_and_a_systemd_user_unit_on_linux(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import plistlib

    from motet_sdk.cli import device_service as service

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/opt/homebrew/bin:/usr/bin")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    ran: List[List[str]] = []

    class _Done:
        def __init__(self, code: int) -> None:
            self.returncode, self.stdout, self.stderr = code, "", ""

    def call(argv: Any) -> _Done:
        ran.append(list(argv))
        return _Done(113 if argv[:2] == ["launchctl", "print"] else 0)

    monkeypatch.setattr(service, "_call", call)
    monkeypatch.setattr(service.os, "getuid", lambda: 501)
    argv = ["/venv/bin/python", "-m", "motet_device", "--home", "/home dir/default"]
    log = tmp_path / "runtime.log"

    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    assert not service.installed("default")
    path = service.install("default", argv=argv, log=log)
    assert path == tmp_path / "Library" / "LaunchAgents" / "dev.motet.device.default.plist" and service.installed("default")
    agent = plistlib.loads(path.read_bytes())
    assert agent["ProgramArguments"] == argv and agent["RunAtLoad"] is True
    assert agent["KeepAlive"] == {"SuccessfulExit": False} and agent["StandardOutPath"] == str(log)
    assert agent["EnvironmentVariables"] == {"PATH": "/opt/homebrew/bin:/usr/bin", "LANG": "en_US.UTF-8"}
    assert ran[0] == ["launchctl", "bootout", "gui/501/dev.motet.device.default"]
    assert ran[-1] == ["launchctl", "bootstrap", "gui/501", str(path)]
    ran.clear()
    assert service.remove("default") is True and not path.exists() and service.remove("default") is False
    assert ran[0] == ["launchctl", "bootout", "gui/501/dev.motet.device.default"]

    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    ran.clear()
    path = service.install("default", argv=argv, log=log)
    assert path == tmp_path / ".config" / "systemd" / "user" / "motet-device-default.service"
    text = path.read_text()
    assert "ExecStart=/venv/bin/python -m motet_device --home '/home dir/default'\n" in text
    assert "Restart=on-failure\n" in text and "RestartPreventExitStatus=2\n" in text
    assert f"StandardOutput=append:{log}\n" in text and "WantedBy=default.target\n" in text
    assert "Environment=PATH=/opt/homebrew/bin:/usr/bin\n" in text
    assert ran == [["systemctl", "--user", "daemon-reload"],
                   ["systemctl", "--user", "enable", "--now", "motet-device-default.service"]]
    ran.clear()
    service.restart("default")
    assert service.remove("default") is True and not path.exists()
    assert ran == [["systemctl", "--user", "restart", "motet-device-default.service"],
                   ["systemctl", "--user", "disable", "--now", "motet-device-default.service"],
                   ["systemctl", "--user", "daemon-reload"]]

    monkeypatch.setattr(service.platform, "system", lambda: "Windows")
    with pytest.raises(cli.click.ClickException, match="macOS and Linux"):
        service.install("default", argv=argv, log=log)
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    with pytest.raises(cli.click.ClickException, match="cannot start at login"):
        service.install("my profile", argv=argv, log=log)
