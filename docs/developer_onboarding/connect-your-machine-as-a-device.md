# Connect your machine as a device

For anyone who wants their agents to work with files, programs or the clipboard **on their own machine**, whether Motet runs locally or in a hosted environment. `motet device` registers the machine and runs the **device runtime** (`motet-device`): a small process that dials out to the deployment's device relay and runs each device tool call (`core.device_file_read`, `core.device_shell`, the clipboard, process control) under the allowlists you set. It holds none of your organization's data or credentials, and nothing is shared until you turn it on.

## What you need first

- The device runtime: `pip install motet-device` (it brings `motet`)
- CLI auth for the deployment's API (`motet auth login`), and a default API base URL if you use one (`motet setup set`)

## Connect in one command

```bash
motet device connect
```

It signs you in if you are not (the browser opens), asks what to share (your clipboard, a folder, whether programs may run there), registers this machine and starts the device runtime. It ends by saying whether the device is connected. To skip the questions, say what to share: `motet device connect --clipboard --share ~/projects/foo --exec`. Add `--at-login` to have it start each time you log in. Run it again at any time: it applies the options you pass and starts the device if it is not running.

The sections below are the same steps one at a time, with every option.

## Register the machine

Register the machine, sharing what agents may use:

```bash
motet device register --name my-laptop --share ~/projects/foo --exec
```

The device's key pair is made on this machine; only the public key is sent. `--share` (repeatable) names a folder the file tools may read and write and `core.device_shell` may run in; `--exec`, `--clipboard` and `--processes` turn on running programs, the clipboard, and listing or stopping processes that run from a shared folder. A program starts with only `PATH`, `HOME`, `LANG` and `TERM` from your environment; `--exec-env NAME` (repeatable) passes another variable, such as `--exec-env GOPATH` (never a `MOTET_*` one). The registration and settings live in `~/.motet/devices/default/` (`--profile` for another device).

Every program runs in an OS sandbox (Seatbelt on macOS; `bwrap` on Linux, from your distribution's `bubblewrap` package). It writes only in the shared folders, reads only those and the system paths, cannot read `~/.motet` or change `.git/hooks` and `.git/config`, and has no network except the hosts you list with `--exec-network-host HOST` (repeatable, such as `--exec-network-host github.com`, or `'*.npmjs.org'` for subdomains), reached through a proxy the device runs; loopback and private addresses stay refused even when listed, unless you pass `--exec-network-local`. On Linux listed hosts need `socat` (your distribution's `socat` package). A toolchain or setting in your home is unreadable until you list it with `--exec-read PATH`, such as `--exec-read ~/.gitconfig` (git will not start on macOS without it) or `--exec-read ~/.pyenv`; `register` and `configure` name the ones they find. Windows has no sandbox yet: programs are refused unless you pass `--exec-unsandboxed`, which runs them with your full access and shows as a warning in `motet device status`.

The local stack hands a device its relay at `localhost:6393`, with the certificate `motet local up` makes.

## Start the device runtime

```bash
motet device start
```

It waits a few seconds and says whether the device is connected, or why not (a certificate the device cannot verify, a relay it cannot reach). `motet device status` says the same at any time, and so does Chat Explorer: the laptop icon in its header has a green dot while a device of yours is connected, and lists your devices and what each shares.

**Start at login.** `motet device start --at-login` also starts the device each time you log in and starts it again if it ends any way but a stop: a launchd agent on macOS (`~/Library/LaunchAgents/dev.motet.device.<profile>.plist`), a systemd user unit on Linux (`~/.config/systemd/user/motet-device-<profile>.service`). `motet device stop` and `motet device revoke` take it back out, so a device you stop stays stopped. Started at login, a program sees the `PATH` and `LANG` of the shell you ran `--at-login` in; any other variable you pass with `--exec-env` is not set there.

Your agents now see the device tools you turned on (a turn offers a device tool only while a device of yours that offers it is connected). While it is connected, each turn of yours tells the agent that your device is there and which tools it offers, so asking "what is on my clipboard?" is enough. With no device connected, an agent that looks for a device tool is told why it cannot run and can tell you how to connect one.

Each time the device connects, the relay hands it a new token, which it keeps in its home (`device.json`); the one before stops working. A device that has not connected for 30 days is revoked at its next try, and so is a device whose old token is used again (a copy of it): run `motet device register` again.

## Change what is shared

Change what is shared. A running device restarts so the change applies at once; calls it is running end (`--no-restart` leaves the change for the next start):

```bash
motet device configure --share ~/notes --unshare ~/projects/foo --no-exec
motet device configure --exec-env JAVA_HOME --drop-exec-env GOPATH
motet device configure --exec-read ~/.cargo --drop-exec-read ~/.nvm
motet device configure --exec-network-host github.com --drop-exec-network-host registry.npmjs.org
motet device configure --exec-deny 'rm -rf *' --exec-escalation
```

## What asks you first

Inside the sandbox a command runs without asking you, unless a rule says otherwise. Rules come from your organization (an admin's command patterns, such as `git push *` asks or `rm -rf *` is refused), from you (`motet device rules add 'git push *' ask`, kept by the platform for this device), and from the device itself (`--exec-deny PATTERN`, which the device refuses whatever it is sent). A command that asks waits in your chat as a card: run it once, always allow its pattern on this device, or refuse it. A command that must leave the sandbox (Docker, which needs its socket) asks you every time, and runs only while `--exec-escalation` is on. When no client of yours shows the card, the device shows a desktop notification after half a minute; `motet approvals ls --mine` lists what waits.

## Operate and debug

```bash
motet device status          # running? connected? the last error if not; what it shares
motet device logs --follow
motet device stop            # also takes it out of login
```

Other commands:

- **`motet device list`**: your registered devices
- **`motet device revoke [device_id]`**: revoke a device (by default this one, whose local registration is removed)

## When a device tool is missing or fails

**Symptoms**:

- The agent never offers `core.device_file_read`, `core.device_shell`, the clipboard or process tools, though you registered a device
- A device tool call returns a tool error saying no connected device offers it
- `motet device register` fails with 503
- A call answers `Busy`, or waits and then times out

A device tool is offered only while a device **of the person the turn runs for** is connected and offers that tool. A device dials out to the deployment's device relay (port 6393), which links it to the organization's device broker seat; the broker runs the call and the device runs only its leaf, under the allowlists you set.

**Diagnosis**:
```bash
# Is the runtime running, and what is it logging?
motet device status
motet device logs --follow

# Which devices are registered to you?
motet device list

# Local stack: is the relay up?
motet local status
motet local logs device-relay
```

**Solutions**:

1. **No device tools in the turn**: `motet device status` says whether the runtime is running and connected, and the error when it is not. Start it (`motet device start`) and check you are signed in as the same person the conversation runs for; another person's device never takes your calls. A device that has stopped pinging drops out of the list after about two minutes.
2. **One tool missing, others present**: nothing is shared until you turn it on. Use `motet device configure` (`--share <folder>`, `--exec`, `--clipboard`, `--processes`); the running device restarts with the change.
3. **Register answers 503**: the stack has no public device relay address (`MOTET_DEVICE_RELAY_PUBLIC_ADDRESS`). The local stack sets `localhost:6393`; on a deployed stack the deployer writes it.
4. **Runtime cannot connect locally**: the relay's certificate comes from the CA `motet local up` makes (`tls/device-relay-ca.crt`). It lasts a year; `motet local up` makes it again when it has expired or is within 7 days of expiring, or when a device could not verify the relay with it, and says so. After that, or if the stack's `tls/` material was recreated after you registered, restart the relay (`motet local restart device-relay`) and register the device again. A log line `device_link_failed` with `CERTIFICATE_VERIFY_FAILED` (`motet device logs`) is this case.
5. **First call after a quiet period is slow**: the broker seat was parked and woke for the call; the call waits up to 20 s for your device to link again, never past its deadline.
6. **`Busy`**: the device is already running as many calls as it said it takes; retry when one finishes.
7. **A file or program call is refused on the device**: the path is outside a shared folder, or running programs is off. Share the folder or turn on `--exec`.
8. **A program on the device cannot find a tool or setting it finds in your terminal**: a program sees only `PATH`, `HOME`, `LANG`, `TERM` and the variables you pass. Add the one it needs with `motet device configure --exec-env NAME`, then restart the device runtime.
9. **A program fails with "Operation not permitted", "Read-only file system" or "No such file or directory" for a path in your home**: programs run in a sandbox that reads only the shared folders, the system paths and what you list. Add the toolchain or setting with `motet device configure --exec-read PATH` (`motet device status` names the common ones it finds), then restart. Writes outside a shared folder are refused by design.
10. **A program cannot reach a host ("Could not resolve host", "CONNECT tunnel failed, response 403")**: programs have no network except the hosts you list. Add one with `motet device configure --exec-network-host HOST` and restart. A 403 that names "a private address" or "a loopback address" is a listed host that resolves to your machine or local network: `--exec-network-local` allows that. On Linux, "needs socat" means installing your distribution's `socat` package.
11. **A command is refused by a rule, or waits for you**: the refusal names the rule and whose it is (your organization's, yours for the device, or the device's own `--exec-deny`). Your own: `motet device rules ls` and `rm`. A command that asks waits as a card in your chat (or `motet approvals ls --mine`); one the agent ran from a bundle's command cannot wait and is refused with the cause. A command run outside the sandbox (`escalate`, such as app-builder's Docker test gate) is refused with "exec_escalation is off" until you run `motet device configure --exec-escalation` and restart the device.

12. **Every program call is refused with "commands are refused"**: the message names the cause. On Linux install `bubblewrap`; on Ubuntu 24.04 and later, AppArmor's user-namespace restriction also needs an AppArmor profile that lets `bwrap` create user namespaces. On Windows there is no sandbox: `motet device configure --exec-unsandboxed` runs programs with your full access.
13. **Lost or retired machine**: `motet device revoke <device_id>` drops its token, key and presence.

## The limits

- Nothing is shared until you turn it on. A changed setting restarts the device runtime, which ends the calls it is running.
- A device you did not start with `--at-login` stops when the machine restarts or you log out. Windows has no start at login.
- A turn offers a device tool only while a device of the person the turn runs for is connected and offers it. Another person's device never takes your calls.
- Writes outside a shared folder are refused by design.
- Loopback and private addresses stay refused even when listed, unless you pass `--exec-network-local`.
- Windows has no sandbox yet: programs are refused unless you pass `--exec-unsandboxed`, which runs them with your full access.
- A device that has not connected for 30 days is revoked at its next try.
- A command that asks and that the agent ran from a bundle's command cannot wait, and is refused with the cause.

## Where to go next

- [Motet CLI Reference](./motet-cli-reference.md#devices-device): every `motet device` command and flag
- [Worker System & Routing](./worker-system-routing.md#devices): how a device tool call reaches your machine
- [Tools reference](./tool-ecosystem.md#device-tools): the device tools an agent gets
- [Device link](./device-link.md): the contract between the device and the broker seat, and the shell command rules
- [Troubleshooting Guide](./troubleshooting-guide.md): when something else on the stack fails
