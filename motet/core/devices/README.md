# Devices

The organization's device broker seat: the trusted side of every link to its
people's devices. A worker of kind `device_broker` runs it; the device side is
the `motet-device` package, and the wire between them is `motet_sdk.link`.

Before the seat takes work (at worker startup on a Docker seat; on each
wake of a Firecracker seat, from its listen loop, which stops it again
before the snapshot: `motet.core.seat.device_broker`), it:

1. reads the organization's broker key (`device_broker:key`) through its seat
   lease, the only lease the vault gives that row to;
2. dials each relay's broker port (`MOTET_DEVICE_RELAYS`, `host:port,...`)
   and accepts each device's Noise IK session only from the static key on the
   device's record;
3. registers the device tools again, each with a forwarding stub.

Every worker registers the device tools as built-ins. `tools.py` defines one
per leaf of the device link interface (`motet_sdk.link.device.DEVICE_LEAVES`,
named `core.<leaf>`); the routing table derives from the same list. Their
schemas are what the model is offered, and routing sends their calls to the
broker seat, so a body run anywhere else refuses.

A turn shows a device tool only when the person has a connected device that
offers it (`presence.py`): the relay records which of a person's devices are
connected, refreshed every ping round, and the broker records what each device
offered at its last `describe`. The turn's tool list, `core.tools_search` and
`core.tool_call` all read that record. So does `core.prepare_context`: a person
with a connected device gets one system message that names the device tools it
offers (`motet/core/orchestration/context/device_context.py`), because a turn's
tool list is small and the model would otherwise not look for them. A search
that would have found device tools the person cannot use returns the first as
its name and a note (`presence.note_unoffered`) that says how to connect a
device, or that the connected one does not share what the tool needs.

A `core.device_shell` command is held to rules (`shell_policy.py`): the
organization's command patterns (its tool policy), the person's own rules for
the device (`registry.py`, `{T}:devices:rules:{device}`) and the device's own
deny list, as it reported it. A subcommand no rule matches runs in the sandbox
without a prompt; one that asks waits for the person's approval (and the
approvers' after them under an `approve` rule), and an `escalate` run outside
the sandbox always waits for the person. A turn and a workflow hold a command
to them before a step runs and wait (through `shell_policy.CALL_POLICY`, the
oversight code's hook for the tool, which reads the device and the person's
rules in two Valkey round trips); the broker holds it again on the device it
chose, and runs it only with the person's approval of those arguments in the
call's task.

A device tool call runs as `core.tool_execution` on the broker seat:
validation, breaker, audit row and events here, the leaf on the person's
device, and the observation here (a text window for `core.device_file_read`, an
artifact for a clipboard image). The call goes to the device it names
(`device_id`), else the conversation's last device (kept in presence by the
broker), else the person's most recently linked one (`presence.choose_device`,
the order a turn reads too); a person with no connected device offering the tool
gets a tool error at once. The one wait: when a relay holds a device of the
person that has not linked to the broker yet (the broker just woke, or the
device just reconnected), the call waits for it to link, at most the ready
timeout and never past its deadline.

| Module | What it does |
|---|---|
| `links.py` | `DeviceLinks`: relay connections, accepted sessions (refusing a device on another `device_v1` interface version, with the cause), `describe`, device selection, calls, limits and cancels |
| `broker.py` | `DeviceBroker`: the seat's service on the worker loop, started and stopped with the worker (or each Firecracker wake) |
| `tools.py` | The device tools (`core.device_shell`, which takes a shell command string, and the other `core.device_*` tools): parameters, leaf arguments, observations, forwarding stubs |
| `keys.py` | The broker key pair: minted by the platform, read by the broker seat |
| `presence.py` | Which of a person's devices are connected, what each said at `describe`, each conversation's last device; which device tools a turn shows; `choose_device` |
| `registry.py` | `DeviceRegistry`: registration, device tokens (stored hashed; `connect` hands out the next one at each connect, revokes a device whose replaced token is used again or that no relay held for 30 days), each device's public key, the person's command rules for it, revocation |
| `shell_policy.py` | Whether a command runs, asks the person, needs the approvers too, or is refused: the three layers of rules, the sandbox default and escalation |

```python
# On the broker seat (runtime code): one leaf on Alice's device
from motet.core.devices.broker import get_device_broker

result = await get_device_broker().call(principal_id="alice", tool="device_file_read",
                                        args={"path": "/Users/alice/notes.md"}, deadline=30)
```
