# motet-device

The process that runs on a person's machine and does the leaf work of device
tools (`core.device_file_read`, `core.device_shell`, the clipboard, process control) for
their organization's device broker. Install it with `pip install motet-device`
(it brings `motet-sdk[cli,link]`, `pyclip` for the clipboard and `psutil` for
process control); `motet device start` runs it.

It holds nothing of the organization: no access to its data, no credentials,
no encryption key. It dials out to the platform's device relay, then runs an
end-to-end encrypted session (Noise IK, `motet_sdk.link`) with the
organization's device broker, which validates every call, presents the
results and writes the audit record. The relay passes bytes and cannot read
them.

## What it does

| Part | Module |
|---|---|
| The link: handshake, `ready`, serving `describe`, `call`, `cancel`, `notify`, `ping`, reconnecting | `motet_device.runtime` |
| The device's own allowlists: shared folders, commands, clipboard, processes | `motet_device.config` |
| The OS sandbox every command runs in: Seatbelt on macOS, bubblewrap and seccomp on Linux | `motet_device.sandbox` |
| Each tool's leaf: read, write, edit, search and grep files; clipboard; run a command; list and stop processes | `motet_device.leaves` |
| A desktop notification for the person when a command of theirs waits for them unseen | `motet_device.notices` |
| Reading the device home `motet device register` wrote and holding the link (`python -m motet_device --home <dir>`) | `motet_device.main` |

The device's home (`~/.motet/devices/<profile>/`, owner-only) holds its key
pair (made on the device; only the public key is registered), its
registration, the relay's CA when the stack has its own, and `config.json`.
Everything is off until the person turns it on there:

```json
{"folders": ["~/projects"], "exec": true, "clipboard": false, "processes": false, "max_calls": 4,
 "exec_env": ["GOPATH"], "exec_read": ["~/.gitconfig", "~/.pyenv"], "exec_unsandboxed": false,
 "exec_network_hosts": ["github.com"], "exec_network_local": false, "exec_deny": ["rm -rf *"],
 "exec_escalation": false}
```

File tools work only inside the shared folders (symlinks followed).
`core.device_shell` sends a shell command line, which the device runs with
`bash -c` (`zsh -c` where there is no bash, never a login shell), in a shared
folder, in its own process group, through `motet_sdk.process.runner.run_call`:
at its deadline or on a cancel the whole group is killed, so nothing it started
keeps running, and the call ends when the shell exits. Something left in the
background that still holds the command's output is killed 2 s later; redirect
its output (`npm start > log 2>&1 &`) to leave it running. It sees only `PATH`, `HOME`, `LANG`, `TERM`, `TMPDIR` (its call's
temp folder; `bwrap` adds `PWD`) and the variables named in `exec_env`, valued from the runtime's
environment, and never a `MOTET_*` variable.

Every command runs in an OS sandbox the device builds itself: a Seatbelt
profile run with `sandbox-exec` on macOS, `bwrap` (bubblewrap, an OS package:
`apt install bubblewrap`) with a seccomp filter on Linux. Inside it a command
writes only in the shared folders and its temp folder, reads only those, the
system paths and what `exec_read` lists, cannot read or write `~/.motet` (the
device's key among it), cannot change `.git/hooks`, `.git/config` or shell
startup files in a shared folder, and has no network except the hosts
`exec_network_hosts` lists (below). List the toolchains and
settings your commands need from your home in `exec_read`
(`motet device configure --exec-read ~/.pyenv`); `configure` names the
ones it finds. On Windows, or where the sandbox is missing or does not start,
commands are refused with the cause; `exec_unsandboxed: true` runs them
without a sandbox, and `motet device status` warns of it.

A command reaches the network only through a proxy the device runs for the
call, and only the hosts listed in `exec_network_hosts`
(`motet device configure --exec-network-host github.com`;
`*.example.com` for subdomains). `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY`
point at it, so git, curl, pip and npm use it. The proxy matches on the host
name, never decrypts, and refuses loopback, link-local (cloud metadata) and
private addresses even when listed, unless `exec_network_local: true`. On
Linux it needs `socat` (`apt install socat`), which relays from inside the
command's network namespace to the proxy.

The device refuses a command any of whose subcommands matches its own deny
list, `exec_deny` (`motet device configure --exec-deny 'rm -rf *'`), with
`motet_sdk.shell_rules`, the matcher the platform's rules use, whatever the
platform sent. `escalate` runs a command outside the sandbox: only one the
person approved on the platform (Docker, which needs its socket), and only
while `exec_escalation` is on (`--exec-escalation`; off by default). The
platform cannot change either. `describe` reports both, and whether commands
run sandboxed, so the platform asks the person and refuses as the device
would. The person's own rules and the organization's are kept by the
platform.

Process control lists and stops only processes that run from a shared folder;
stopping one from a command the device ran stops that command's whole group.
The
runtime reads `config.json` when it starts; `motet device configure`
restarts a running one so a change applies at once.
It writes its pid (`runtime.pid`) and each change of its link (`link.json`:
connecting, connected, linked, failed or refused with the error) to the
device home, which is what `motet device status` shows.
Stopping it closes its relay connection at once.

The runtime reports its version to the broker: the installed package's, or
`source` when it runs from a checkout without being installed.

## License

Functional Source License 1.1 (FSL-1.1-ALv2), or a commercial license. See
`LICENSE`.
