"""
Motet - Device CLI

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-28

Description:
    Connect this machine to your organization as a device: its agents can
    then read and write files in the folders you share, run programs there,
    use the clipboard and list or stop processes, as you turn each on.

    ``register`` makes the device's key pair here (only the public key is
    sent), registers the device for the signed-in person and writes the
    device home (``motet_sdk.link.device_home``). ``configure`` changes what
    is shared. ``start`` runs the device runtime (``python -m motet_device``,
    from the ``motet-device`` package) in the background; ``stop``,
    ``status`` and ``logs`` manage it. ``list`` and ``revoke`` manage your
    registered devices. ``rules`` manages your command rules for a device,
    kept by the platform (``ls``, ``add``, ``rm``).

Dependencies:
    - click: CLI framework
    - motet_sdk.cli._api / _auth: the API and the signed-in person's token
    - motet_sdk.link.device_home: the device home's files and its switches
    - motet_sdk.cli._output: --json and the failure contract

Usage:
    motet device connect                      # sign in if needed, ask what to share, register and start
    motet device connect --clipboard --share ~/projects --at-login
    motet device register --name my-mac --share ~/projects --exec
    motet device start
    motet device start --at-login             # and at every login from now on
    motet device status                       # running? connected? the last error if not
    motet device configure --share ~/notes --clipboard
    motet device configure --exec-env GOPATH
    motet device configure --exec-read ~/.pyenv --exec-read ~/.gitconfig
    motet device configure --exec-network-host github.com --exec-network-host '*.npmjs.org'
    motet device configure --exec-deny 'rm -rf *' --exec-escalation
    motet device rules add 'git push *' ask
    motet device stop

Notes:
    - Everything is off until turned on: no folder is shared, no command
      runs, the clipboard and processes are not reachable.
    - ``connect`` is ``auth login`` (when no sign-in is stored, or the
      stored one has ended), ``register`` and ``start`` in one command; in
      a terminal with no sharing option it asks what to share. On a
      registered device it applies the sharing options given and starts the
      runtime if it is not running.
    - ``start`` waits ``LINK_WAIT_SECONDS`` for the runtime to say whether
      its link is up (``link.json`` in the device home) and prints that;
      ``status`` shows it too, with the last error while the device cannot
      connect. ``--at-login`` hands the runtime to the person's service
      manager (``device_service``); ``stop`` and ``revoke`` take it back
      out, so a stopped device stays stopped.
    - ``configure`` restarts a running device so the change applies at once
      (``--no-restart`` leaves it for later); calls in progress end.
    - Each profile (``--profile``, default ``default``) is one device with
      its own home under ``~/.motet/devices/``.
    - ``--exec``, ``--clipboard`` and ``--processes`` are the device home's
      ``SWITCHES``, one option pair each.
    - Commands run in an OS sandbox: they write only in the shared folders
      and read only those, the system paths and what ``--exec-read PATH``
      lists (``configure --drop-exec-read PATH`` removes one). With
      ``--exec`` on, ``register`` and ``configure`` name the common
      toolchain folders and git settings found here that commands cannot
      read yet (``TOOLCHAIN_CANDIDATES``). ``--exec-unsandboxed`` runs
      commands without the sandbox; ``status`` shows it as a warning
      (``exec_warnings``).
    - A sandboxed command reaches no network, except the hosts
      ``--exec-network-host HOST`` lists, through the device's proxy
      (``configure --drop-exec-network-host HOST`` removes one). Local and
      private addresses stay refused even when listed, unless
      ``--exec-network-local`` is on, which ``status`` shows as a warning.
    - ``--exec-deny PATTERN`` lists a command pattern the device refuses
      itself, whatever the platform sends (``configure --drop-exec-deny``
      removes one). ``--exec-escalation`` lets a command you approve run
      outside the sandbox (docker, say), each time; off by default.
    - The list options (``--exec-env``, ``--exec-read``,
      ``--exec-network-host``, ``--exec-deny``, each with a ``--drop-``
      form on ``configure``) come from one table, ``LIST_SETTINGS``; the
      on/off options from ``SWITCHES`` and ``BOOL_SETTINGS``.
    - A command starts from an empty environment plus ``PATH``, ``HOME``,
      ``LANG`` and ``TERM``; ``--exec-env NAME`` adds a variable from the
      runtime's environment and ``configure --drop-exec-env NAME`` removes
      it. ``MOTET_*`` names are refused.
    - ``revoke`` without a device id revokes this profile's device at the
      API it was registered with (its ``device.json``), unless ``--api-url``
      is given.
"""

from __future__ import annotations

import importlib.util
import os
import platform
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import click

from ._api import api_request, api_url_option, normalize_base_url
from ._auth import get_api_headers
from . import device_service as service
from ._output import CliError, emit_json, json_option
from motet_sdk.link import device_home as dh
from motet_sdk.link.device_home import SWITCHES

API_TIMEOUT_SECONDS = 30
DEFAULT_PROFILE = "default"
RUNTIME_MODULE = "motet_device"
POLL_SECONDS = 0.2
# How long start waits for the runtime to say its link is up or has failed, before it reports "connecting".
LINK_WAIT_SECONDS = 15.0
# How long a login item has to bring the runtime up, and a stopped runtime to exit.
SERVICE_START_SECONDS = 15.0
STOP_WAIT_SECONDS = 10.0
# Folders and files commands often need that live in the home; offered when commands cannot read them.
TOOLCHAIN_CANDIDATES = (
    "~/.gitconfig", "~/.config/git", "~/.pyenv", "~/.nvm", "~/.cargo", "~/.rustup", "~/.rbenv", "~/.asdf",
    "~/.volta", "~/.bun", "~/.deno", "~/go", "~/.local/bin", "~/.local/share/uv",
)


def _require_link() -> None:
    """The device's key needs ``cryptography``, which the device runtime brings."""
    if importlib.util.find_spec("cryptography") is None:
        raise click.ClickException("device commands need the device runtime: pip install motet-device")


def _home(profile: str) -> Path:
    return dh.device_home(profile)


def _registration(profile: str) -> Any:
    try:
        return dh.load_registration(_home(profile))
    except FileNotFoundError:
        raise click.ClickException(f"device profile {profile!r} is not registered: motet device register") from None


def _folders(paths: Tuple[str, ...]) -> list:
    out = []
    for raw in paths:
        path = Path(raw).expanduser().resolve()
        if not path.is_dir():
            raise click.ClickException(f"{raw} is not a folder on this machine")
        out.append(str(path))
    return out


def _read_paths(paths: Tuple[str, ...], *, must_exist: bool) -> list:
    try:
        checked = dh.check_exec_read(paths)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None
    missing = [path for path in checked if must_exist and not os.path.exists(path)]
    if missing:
        raise click.ClickException(f"{missing[0]} does not exist on this machine")
    return checked


def _checked(check: Callable[[Iterable[Any]], List[str]], values: Tuple[str, ...]) -> List[str]:
    """``values`` through a device home rule (``check_exec_env``, ``check_exec_network_hosts``); its ValueError as a
    CLI error."""
    try:
        return check(values)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None


def _save_config(home: Path, config: Dict[str, Any]) -> None:
    try:
        dh.save_config(home, config)
    except ValueError as exc:  # a hand-edited config.json the device home's rules refuse
        raise click.ClickException(f"{home / dh.CONFIG_FILE}: {exc}") from None


def _merged(current: Sequence[str], add: Sequence[str], drop: Sequence[str]) -> list:
    kept = [item for item in current if item not in drop]
    return kept + [item for item in dict.fromkeys(add) if item not in kept]


@dataclass(frozen=True)
class ListSetting:
    """A ``config.json`` list and its options: ``--<flag>`` adds an entry, ``--drop-<flag>`` (configure) removes one."""

    key: str
    flag: str
    metavar: str
    help: str
    drop_help: str
    add: Callable[[Tuple[str, ...]], List[str]]
    drop: Callable[[Tuple[str, ...]], List[str]]


LIST_SETTINGS: Tuple[ListSetting, ...] = (
    ListSetting("exec_env", "exec-env", "NAME",
                f"An environment variable commands may see, valued from the runtime's own, beyond "
                f"{', '.join(dh.EXEC_ENV_ALWAYS)} (repeatable; never {dh.EXEC_ENV_RESERVED_PREFIX}*).",
                "Stop passing an environment variable to commands (repeatable).",
                lambda v: _checked(dh.check_exec_env, v), list),
    ListSetting("exec_read", "exec-read", "PATH",
                "A folder or file commands may read beyond the shared folders and the system paths, such as a "
                "toolchain in your home (repeatable).",
                "Stop letting commands read a folder or file listed with --exec-read (repeatable).",
                lambda v: _read_paths(v, must_exist=True), lambda v: _read_paths(v, must_exist=False)),
    ListSetting("exec_network_hosts", "exec-network-host", "HOST",
                "A host commands may reach through the device's proxy, such as github.com, or *.github.com for its "
                "subdomains (repeatable); with none, commands have no network.",
                "Stop letting commands reach a host listed with --exec-network-host (repeatable).",
                lambda v: _checked(dh.check_exec_network_hosts, v), lambda v: _checked(dh.check_exec_network_hosts, v)),
    ListSetting("exec_deny", "exec-deny", "PATTERN",
                "A command pattern this device refuses whatever your organization's agents send, such as "
                "'git push *' (repeatable).",
                "Stop refusing a command pattern listed with --exec-deny (repeatable).",
                lambda v: _checked(dh.check_exec_deny, v), lambda v: _checked(dh.check_exec_deny, v)),
)

# On/off settings beyond SWITCHES: (config.json key, help).
BOOL_SETTINGS: Tuple[Tuple[str, str], ...] = (
    ("exec_unsandboxed", "Run commands without the OS sandbox: they can then read and write anything you can."),
    ("exec_network_local", "Let commands reach loopback, link-local and private addresses at the hosts "
                           "--exec-network-host lists; refused otherwise, even when listed."),
    ("exec_escalation", "Let a command you approve, each time, run outside the sandbox (such as docker); off, such "
                        "a command is refused."),
)


def _apply(config: Dict[str, Any], share: Tuple[str, ...], unshare: Tuple[str, ...], max_calls: Optional[int],
           options: Dict[str, Any]) -> Dict[str, Any]:
    """``config`` with the folders shared and unshared, each ``LIST_SETTINGS`` added and dropped, the switches set."""
    config = {**config, "folders": _merged(config.get("folders", []), _folders(share), _folders(unshare))}
    for setting in LIST_SETTINGS:
        add, drop = options.get(setting.key) or (), options.get(f"drop_{setting.key}") or ()
        if add or drop:
            config[setting.key] = _merged(config.get(setting.key, []), setting.add(add), setting.drop(drop))
    for key, value in _switches(options).items():
        if value is not None:
            config[key] = value
    if max_calls is not None:
        config["max_calls"] = max_calls
    return config


SWITCH_HELP = {
    "exec": "Let agents run programs in the shared folders.",
    "clipboard": "Let agents read and write the clipboard.",
    "processes": "Let agents list and stop processes that run from the shared folders.",
}
if set(SWITCH_HELP) != set(SWITCHES):
    raise RuntimeError(f"motet device describes switches {sorted(SWITCH_HELP)}; the device home has {sorted(SWITCHES)}")


def _decorate(func: Any, options: List[Any]) -> Any:
    for option in reversed(options):
        func = option(func)
    return func


def _sharing_options(func: Any) -> Any:
    """--share, one --<switch>/--no-<switch> per device home switch (passed as ``switch_<name>``), one pair per
    ``BOOL_SETTINGS``, --max-calls, and the adding option of each ``LIST_SETTINGS``."""
    options = [click.option("--share", "share", multiple=True, help="A folder to share with your agents (repeatable).")]
    options += [click.option(f"--{name}/--no-{name}", f"switch_{name}", default=None, help=SWITCH_HELP[name])
                for name in SWITCHES]
    options += [click.option(f"--{key.replace('_', '-')}/--no-{key.replace('_', '-')}", key, default=None, help=text)
                for key, text in BOOL_SETTINGS]
    options.append(click.option("--max-calls", type=click.IntRange(1, 64), default=None,
                                help="Calls this device runs at once."))
    options += [click.option(f"--{s.flag}", s.key, multiple=True, metavar=s.metavar, help=s.help)
                for s in LIST_SETTINGS]
    return _decorate(func, options)


def _dropping_options(func: Any) -> Any:
    """--unshare, and the dropping option of each ``LIST_SETTINGS`` (passed as ``drop_<key>``)."""
    options = [click.option("--unshare", "unshare", multiple=True, help="Stop sharing a folder (repeatable).")]
    options += [click.option(f"--drop-{s.flag}", f"drop_{s.key}", multiple=True, metavar=s.metavar, help=s.drop_help)
                for s in LIST_SETTINGS]
    return _decorate(func, options)


def _switches(params: Dict[str, Any]) -> Dict[str, Optional[bool]]:
    """The switch flags and ``BOOL_SETTINGS`` a command was given, by their ``config.json`` names (None: as it is)."""
    return {**{name: params.get(f"switch_{name}") for name in SWITCHES},
            **{key: params.get(key) for key, _ in BOOL_SETTINGS}}


def _describe_config(config: Dict[str, Any]) -> str:
    folders = config.get("folders") or []
    on = [name for name in SWITCHES if config.get(name)]
    env = config.get("exec_env") or []
    read = config.get("exec_read") or []
    hosts = config.get("exec_network_hosts") or []
    deny = config.get("exec_deny") or []
    return (f"shares {len(folders)} folder(s)" + (f": {', '.join(folders)}" if folders else "")
            + f"; turned on: {', '.join(on) if on else 'nothing else'}"
            + (f"; commands also see: {', '.join(env)}" if env else "")
            + (f"; commands also read: {', '.join(read)}" if read else "")
            + (f"; commands reach: {', '.join(hosts)}" if hosts and not config.get("exec_unsandboxed") else "")
            + ("; commands reach any host (exec_unsandboxed)" if config.get("exec") and config.get("exec_unsandboxed")
               else "")
            + (f"; refuses: {', '.join(deny)}" if deny else "")
            + ("; a command you approve may run outside the sandbox" if config.get("exec_escalation") else ""))


def _unreadable_toolchains(config: Dict[str, Any]) -> list:
    """``TOOLCHAIN_CANDIDATES`` found here that a sandboxed command cannot read (not listed, not in a shared folder)."""
    if not config.get("exec") or config.get("exec_unsandboxed"):
        return []
    covered = [os.path.realpath(p) for p in [*(config.get("folders") or []), *(config.get("exec_read") or [])]]
    return [candidate for candidate in TOOLCHAIN_CANDIDATES
            if os.path.exists(real := os.path.realpath(os.path.expanduser(candidate)))
            and not dh.path_under(real, covered)]


def _report(config: Dict[str, Any], *, offer: bool = True) -> None:
    """What the person should act on: warnings, and (``offer``) toolchains commands cannot read yet."""
    for warning in dh.exec_warnings(config, platform.system()):
        click.echo(f"Warning: {warning}.")
    toolchains = _unreadable_toolchains(config) if offer else []
    if toolchains:
        click.echo(f"Commands run in a sandbox and cannot read these, found here: {', '.join(toolchains)}. "
                   f"To let them: motet device configure "
                   + " ".join(f"--exec-read {path}" for path in toolchains))


@click.group("device")
def device_group() -> None:
    """Connect this machine to your organization as a device your agents can use."""


def _register(device_name: Optional[str], profile: str, config: Dict[str, Any], api_url: str) -> Any:
    """Register this machine with the API and write the profile's home; the registration."""
    home = _home(profile)
    keys = dh.load_or_create_key(home / dh.KEY_FILE)
    base = normalize_base_url(api_url)
    name = device_name or platform.node() or "device"
    response = api_request("POST", f"{base}/api/v1/devices/register", headers=get_api_headers(),
                           json={"device_name": name, "public_key": keys.public_b64()},
                           timeout=API_TIMEOUT_SECONDS).json()
    if response.get("relay_ca_pem"):
        (home / dh.RELAY_CA_FILE).write_text(str(response["relay_ca_pem"]), encoding="utf-8")
    registration = dh.DeviceRegistration(
        api_url=base, device_id=response["device_id"], device_token=response["device_token"], device_name=name,
        principal_id=response["principal_id"], tenant_id=response["tenant_id"],
        relay_address=response["relay_address"], broker_public_key=response["broker_public_key"],
    )
    dh.save_registration(home, registration)
    _save_config(home, config)
    click.echo(f"Registered {name!r} ({response['device_id']}) in {response['tenant_id']}; {_describe_config(config)}.")
    _report(config)
    return registration


@device_group.command("register")
@click.option("--name", "device_name", default=None, help="The device's name (default: this machine's host name).")
@click.option("--profile", default=DEFAULT_PROFILE, show_default=True, help="Local device profile.")
@_sharing_options
@api_url_option()
def register_device(device_name: Optional[str], profile: str, share: Tuple[str, ...], max_calls: Optional[int],
                    api_url: str, **options: Any) -> None:
    """Register this machine as a device for the signed-in person and write its home."""
    _require_link()
    home = _home(profile)
    if (home / dh.REGISTRATION_FILE).exists():
        raise click.ClickException(f"device profile {profile!r} is already registered; revoke it first, or use --profile")
    config = _apply(dh.load_config(home), share, (), max_calls, options)
    _register(device_name, profile, config, api_url)
    click.echo("Next: motet device start")


@device_group.command("configure")
@click.option("--profile", default=DEFAULT_PROFILE, show_default=True, help="Local device profile.")
@click.option("--restart/--no-restart", "restart", default=True, show_default=True,
              help="Restart a running device so the change applies now; calls it is running end.")
@_dropping_options
@_sharing_options
def configure_device(profile: str, restart: bool, unshare: Tuple[str, ...], share: Tuple[str, ...],
                     max_calls: Optional[int], **options: Any) -> None:
    """Change what this device shares and turns on; a running device restarts to apply it."""
    _registration(profile)
    home = _home(profile)
    config = _apply(dh.load_config(home), share, unshare, max_calls, options)
    _save_config(home, config)
    click.echo(f"Device {profile!r} {_describe_config(config)}.")
    _report(config)
    if not _running_pid(profile):
        return
    if not restart:
        click.echo("Restart to apply: motet device stop && motet device start")
        return
    pid = _restart(profile)
    click.echo(f"Restarted to apply it (pid {pid}): {_link_line(_wait_for_link(profile, pid))}.")


def _running_pid(profile: str) -> Optional[int]:
    path = _home(profile) / dh.PID_FILE
    try:
        pid = int(path.read_text().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def _runtime_argv(profile: str) -> List[str]:
    if importlib.util.find_spec(RUNTIME_MODULE) is None:
        raise click.ClickException("the device runtime is not installed: pip install motet-device")
    return [sys.executable, "-m", RUNTIME_MODULE, "--home", str(_home(profile))]


def _wait_until(done: Callable[[], Any], seconds: float) -> Any:
    """``done()`` once it is truthy, asked every ``POLL_SECONDS`` for at most ``seconds``; its last answer."""
    deadline = time.monotonic() + seconds
    while True:
        answer = done()
        if answer or time.monotonic() >= deadline:
            return answer
        time.sleep(POLL_SECONDS)


def _start(profile: str, *, at_login: bool) -> int:
    """Start the profile's runtime in the background (through its login item when ``at_login``); its pid."""
    argv = _runtime_argv(profile)
    home = _home(profile)
    if at_login:
        if service.installed(profile):
            service.restart(profile)
        else:
            service.install(profile, argv=argv, log=home / dh.LOG_FILE)
        pid = _wait_until(lambda: _running_pid(profile), SERVICE_START_SECONDS)
        if pid is None:
            raise click.ClickException(f"the device runtime did not start from its login item "
                                       f"({service.service_path(profile)}); see motet device logs --profile {profile}")
        return int(pid)
    log = open(home / dh.LOG_FILE, "ab")
    process = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                               start_new_session=True)
    (home / dh.PID_FILE).write_text(str(process.pid))
    time.sleep(1.0)
    if process.poll() is not None:
        raise click.ClickException(f"the device runtime exited at once (code {process.returncode}); "
                                   f"see motet device logs --profile {profile}")
    return process.pid


def _restart(profile: str) -> int:
    """Start a running runtime again, the way it was started (its login item, or the background); the new pid."""
    if not service.installed(profile):
        _stop(profile)
        return _start(profile, at_login=False)
    old = _running_pid(profile)
    service.restart(profile)

    def fresh() -> Optional[int]:
        pid = _running_pid(profile)
        return pid if pid != old else None

    pid = _wait_until(fresh, SERVICE_START_SECONDS)
    if pid is None:
        raise click.ClickException(f"the device runtime did not start again from its login item "
                                   f"({service.service_path(profile)}); see motet device logs --profile {profile}")
    return int(pid)


def _stop(profile: str) -> Tuple[Optional[int], bool]:
    """Stop the profile's runtime and take it out of login; (the pid it had, whether a login item was removed)."""
    pid = _running_pid(profile)
    removed = service.remove(profile)
    if pid is not None:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass  # its login item's removal ended it already
        _wait_until(lambda: _running_pid(profile) != pid, STOP_WAIT_SECONDS)
    (_home(profile) / dh.PID_FILE).unlink(missing_ok=True)
    return pid, removed


def _wait_for_link(profile: str, pid: int) -> Optional[Dict[str, Any]]:
    """What the started runtime says about its link once it is up or has failed, waiting ``LINK_WAIT_SECONDS``."""
    home = _home(profile)

    def settled() -> Optional[Dict[str, Any]]:
        state = dh.load_link_state(home, pid)
        return state if state and state["state"] != dh.LINK_CONNECTING else None

    return _wait_until(settled, LINK_WAIT_SECONDS) or dh.load_link_state(home, pid)


def _link_line(link: Optional[Dict[str, Any]]) -> str:
    """The runtime's link in words a person acts on."""
    if link is None or link["state"] == dh.LINK_CONNECTING:
        return "connecting (motet device status)"
    if link["state"] in dh.LINK_UP_STATES:
        return "connected; your agents can use it"
    if link["state"] == dh.LINK_REFUSED:
        return f"refused: {link.get('error')}. Update it: pip install -U motet-device"
    return f"not connected: {link.get('error')}. It keeps trying (motet device logs)"


@device_group.command("start")
@click.option("--profile", default=DEFAULT_PROFILE, show_default=True, help="Local device profile.")
@click.option("--foreground", is_flag=True, default=False, help="Run in this terminal instead of the background.")
@click.option("--at-login", is_flag=True, default=False,
              help="Also start it each time you log in, and again if it crashes (macOS, Linux); "
                   "motet device stop turns that off.")
def start_device(profile: str, foreground: bool, at_login: bool) -> None:
    """Start the device runtime, which links this machine to your organization's agents."""
    registration = _registration(profile)
    argv = _runtime_argv(profile)
    if foreground:
        if at_login:
            raise click.ClickException("--foreground and --at-login cannot be used together")
        os.execv(sys.executable, argv)
    was_at_login = service.installed(profile)
    if _running_pid(profile):
        if not at_login or was_at_login:
            raise click.ClickException(f"device {profile!r} is already running (motet device status)")
        _stop(profile)  # running from a terminal: hand it to the login item
    pid = _start(profile, at_login=at_login or was_at_login)
    click.echo(f"Started device {registration.device_name!r} (pid {pid}): {_link_line(_wait_for_link(profile, pid))}.")
    if at_login or was_at_login:
        click.echo(f"It starts each time you log in ({service.service_path(profile)}).")
        _login_env_note(dh.load_config(_home(profile)))


def _login_env_note(config: Dict[str, Any]) -> None:
    names = config.get("exec_env") or []
    if names:
        click.echo(f"Note: started at login, commands see {', '.join(service.CARRIED_ENV)} from this shell but not "
                   f"{', '.join(names)}: those are set only when you start the device from a terminal.")


@device_group.command("stop")
@click.option("--profile", default=DEFAULT_PROFILE, show_default=True, help="Local device profile.")
def stop_device(profile: str) -> None:
    """Stop the device runtime; your agents stop reaching this machine. It no longer starts at login."""
    pid, removed = _stop(profile)
    if pid is None:
        click.echo(f"Device {profile!r} is not running.")
    else:
        click.echo(f"Stopped device {profile!r} (pid {pid}).")
    if removed:
        click.echo("It no longer starts at login (motet device start --at-login turns that back on).")


@device_group.command("status")
@click.option("--profile", default=DEFAULT_PROFILE, show_default=True, help="Local device profile.")
@json_option()
def device_status(profile: str, as_json: bool) -> None:
    """Show this device's registration, what it shares, whether it runs and whether it is connected."""
    registration = _registration(profile)
    config = dh.load_config(_home(profile))
    pid = _running_pid(profile)
    link = dh.load_link_state(_home(profile), pid)
    at_login = service.installed(profile)
    status = {"profile": profile, "device_id": registration.device_id, "device_name": registration.device_name,
              "tenant_id": registration.tenant_id, "relay_address": registration.relay_address,
              "running": pid is not None, "pid": pid, "link": link, "at_login": at_login, "config": config,
              "warnings": dh.exec_warnings(config, platform.system())}
    if as_json:
        emit_json(status)
        return
    running = f"running, pid {pid}, {_link_line(link)}" if pid else "not running (motet device start)"
    click.echo(f"{registration.device_name} ({registration.device_id}) in {registration.tenant_id}: {running}; "
               f"{'starts at login; ' if at_login else ''}{_describe_config(config)}")
    _report(config, offer=False)


def _asked_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """``config`` with what the person answers they want to share (``motet device connect`` in a terminal)."""
    click.echo("Nothing on this machine is shared until you say so. You can change any of this later with "
               "motet device configure.")
    config = dict(config)
    config["clipboard"] = click.confirm("Let your agents read and write your clipboard?", default=False)
    folder = click.prompt("A folder to share with them (leave empty for none)", default="", show_default=False).strip()
    if folder:
        config["folders"] = _merged(config.get("folders", []), _folders((folder,)), ())
        config["exec"] = click.confirm("Let them run commands in that folder (in a sandbox, no network)?",
                                       default=False)
        config["processes"] = click.confirm("Let them list and stop processes that run from that folder?",
                                            default=False)
    return config


def _options_given(share: Tuple[str, ...], max_calls: Optional[int], options: Dict[str, Any]) -> bool:
    return bool(share) or max_calls is not None or any(value not in (None, ()) for value in options.values())


@device_group.command("connect")
@click.option("--name", "device_name", default=None, help="The device's name (default: this machine's host name).")
@click.option("--profile", default=DEFAULT_PROFILE, show_default=True, help="Local device profile.")
@click.option("--at-login", is_flag=True, default=False,
              help="Also start it each time you log in, and again if it crashes (macOS, Linux).")
@_sharing_options
@api_url_option()
@click.pass_context
def connect_device(ctx: click.Context, device_name: Optional[str], profile: str, at_login: bool,
                   share: Tuple[str, ...], max_calls: Optional[int], api_url: str, **options: Any) -> None:
    """Connect this machine in one step: sign in if needed, register it, and start it.

    In a terminal, with no sharing option given, it asks what to share. Run it again at any time: it changes
    what a registered device shares when you pass options, and starts it when it is not running.
    """
    _require_link()
    _runtime_argv(profile)
    home = _home(profile)
    given = _options_given(share, max_calls, options)
    changed = False
    if not (home / dh.REGISTRATION_FILE).exists():
        _sign_in_if_needed(ctx, api_url)
        config = _apply(dh.load_config(home), share, (), max_calls, options)
        if not given and sys.stdin.isatty():
            config = _asked_config(config)
        try:
            _register(device_name, profile, config, api_url)
        except CliError as exc:
            if exc.kind != "auth":
                raise
            _sign_in(ctx, api_url)  # the stored sign-in has ended
            _register(device_name, profile, config, api_url)
    elif given:
        config = _apply(dh.load_config(home), share, (), max_calls, options)
        changed = config != dh.load_config(home)
        _save_config(home, config)
        click.echo(f"Device {profile!r} {_describe_config(config)}.")
        _report(config)
    registration = _registration(profile)
    config = dh.load_config(home)
    was_at_login = service.installed(profile)
    pid = _running_pid(profile)
    if pid and at_login and not was_at_login:
        _stop(profile)  # running from a terminal: hand it to the login item
        pid = None
    if pid is None:
        pid = _start(profile, at_login=at_login or was_at_login)
        link = _wait_for_link(profile, pid)
    elif changed:
        pid = _restart(profile)
        link = _wait_for_link(profile, pid)
    else:
        link = dh.load_link_state(home, pid)
    click.echo(f"Device {registration.device_name!r} is running (pid {pid}): {_link_line(link)}.")
    if at_login or was_at_login:
        click.echo(f"It starts each time you log in ({service.service_path(profile)}).")
        _login_env_note(config)
    elif service.supported():
        click.echo("It stops when this machine restarts; to start it at login: motet device start --at-login")
    if not config.get("folders") and not any(config.get(name) for name in SWITCHES):
        click.echo("It shares nothing yet, so your agents can do nothing on it. For example: "
                   "motet device connect --clipboard --share ~/projects")


def _sign_in(ctx: click.Context, api_url: str) -> None:
    from .auth import LOGIN_WAIT_SECONDS, login

    click.echo(f"Signing in to {normalize_base_url(api_url)} first.")
    ctx.invoke(login, device=False, no_browser=False, force_login=False, wait_seconds=LOGIN_WAIT_SECONDS,
               api_url=api_url)


def _sign_in_if_needed(ctx: click.Context, api_url: str) -> None:
    """Sign in when no credential is there to send; an ended sign-in shows at the first API call."""
    try:
        get_api_headers()
    except click.ClickException:
        _sign_in(ctx, api_url)


@device_group.command("logs")
@click.option("--profile", default=DEFAULT_PROFILE, show_default=True, help="Local device profile.")
@click.option("--lines", "-n", default=50, show_default=True, help="Lines from the end.")
@click.option("--follow", "-f", is_flag=True, default=False, help="Keep printing new lines.")
def device_logs(profile: str, lines: int, follow: bool) -> None:
    """Show the device runtime's log."""
    path = _home(profile) / dh.LOG_FILE
    if not path.exists():
        raise click.ClickException(f"device {profile!r} has no log yet (motet device start)")
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle.readlines()[-lines:]:
            click.echo(line, nl=False)
        while follow:
            line = handle.readline()
            if line:
                click.echo(line, nl=False)
            else:
                time.sleep(0.5)


@device_group.command("list")
@json_option()
@api_url_option()
def list_devices(as_json: bool, api_url: str) -> None:
    """List your registered devices."""
    devices = api_request("GET", f"{normalize_base_url(api_url)}/api/v1/devices", headers=get_api_headers(),
                          timeout=API_TIMEOUT_SECONDS).json()
    if as_json:
        emit_json(devices)
        return
    for device in devices:
        click.echo(f"{device['device_id']}  {device['device_name']}  last connected "
                   f"{device.get('last_connected_at') or 'never'}")


@device_group.command("revoke")
@click.argument("device_id", required=False)
@click.option("--profile", default=DEFAULT_PROFILE, show_default=True,
              help="Local device profile to revoke (and remove) when no device id is given.")
@api_url_option()
@click.pass_context
def revoke_device(ctx: click.Context, device_id: Optional[str], profile: str, api_url: str) -> None:
    """Revoke a device (by default this one): its token stops working; this profile's home is removed.

    This device is revoked at the API it was registered with, unless --api-url names another.
    """
    local = device_id is None
    base, device_id = _device_target(profile, device_id, api_url, _from_cli(ctx))
    api_request("DELETE", f"{base}/api/v1/devices/{device_id}", headers=get_api_headers(), timeout=API_TIMEOUT_SECONDS)
    click.echo(f"Revoked device {device_id}.")
    if local:
        _stop(profile)
        shutil.rmtree(_home(profile), ignore_errors=True)
        click.echo(f"Removed device profile {profile!r}.")


@device_group.group("rules")
def rules_group() -> None:
    """Your command rules for a device, kept by your organization's platform.

    Inside the device's sandbox a command no rule matches runs without asking you. A rule asks you first (ask),
    refuses (deny) or allows without asking (allow), for the commands its pattern matches: words compared one by one,
    * within a word, a last * for any further words ('git push *'). Your organization's rules come first: your allow
    never lifts its ask or deny.
    """


def _device_target(profile: str, device_id: Optional[str], api_url: str, from_cli: bool) -> Tuple[str, str]:
    """(API base, device id): the device named, else this profile's, at the API it was registered with unless
    ``--api-url`` was given on the command line."""
    if device_id:
        return normalize_base_url(api_url), device_id
    registration = _registration(profile)
    return normalize_base_url(api_url if from_cli else registration.api_url), registration.device_id


def _rules_options(func: Any) -> Any:
    return _decorate(func, [
        click.option("--device", "device_id", default=None, help="A device id (default: this profile's device)."),
        click.option("--profile", default=DEFAULT_PROFILE, show_default=True, help="Local device profile."),
        api_url_option(),
        click.pass_context,
    ])


def _from_cli(ctx: click.Context) -> bool:
    return ctx.get_parameter_source("api_url") is click.core.ParameterSource.COMMANDLINE


@rules_group.command("ls")
@json_option()
@_rules_options
def list_rules(ctx: click.Context, device_id: Optional[str], profile: str, api_url: str, as_json: bool) -> None:
    """List your command rules for a device."""
    base, device = _device_target(profile, device_id, api_url, _from_cli(ctx))
    rules = api_request("GET", f"{base}/api/v1/devices/{device}/rules", headers=get_api_headers(),
                        timeout=API_TIMEOUT_SECONDS).json()
    if as_json:
        emit_json(rules)
        return
    if not rules:
        click.echo("No rules: inside the sandbox, every command your organization's rules allow runs without asking.")
    for rule in rules:
        click.echo(f"{rule['rule_id']}  {rule['effect']:<5}  {rule['pattern']}")


@rules_group.command("add")
@click.argument("pattern")
@click.argument("effect", type=click.Choice(["allow", "ask", "deny"]))
@_rules_options
def add_rule(ctx: click.Context, pattern: str, effect: str, device_id: Optional[str], profile: str,
             api_url: str) -> None:
    """Add a rule: PATTERN ('git push *') and allow, ask or deny."""
    base, device = _device_target(profile, device_id, api_url, _from_cli(ctx))
    rule = api_request("POST", f"{base}/api/v1/devices/{device}/rules", headers=get_api_headers(),
                       json={"pattern": pattern, "effect": effect}, timeout=API_TIMEOUT_SECONDS).json()
    click.echo(f"Added {rule['rule_id']}: {rule['effect']} {rule['pattern']}")


@rules_group.command("rm")
@click.argument("rule_id")
@_rules_options
def remove_rule(ctx: click.Context, rule_id: str, device_id: Optional[str], profile: str, api_url: str) -> None:
    """Remove a rule by its id."""
    base, device = _device_target(profile, device_id, api_url, _from_cli(ctx))
    api_request("DELETE", f"{base}/api/v1/devices/{device}/rules/{rule_id}", headers=get_api_headers(),
                timeout=API_TIMEOUT_SECONDS)
    click.echo(f"Removed rule {rule_id}.")


__all__ = ["BOOL_SETTINGS", "LIST_SETTINGS", "device_group"]
