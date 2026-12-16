# Device relay

The public door between people's devices and their organization's device
broker seat. A host process beside the Valkey gateway, shared by every
organization, with two listeners:

| Listener | Who dials it | Local stack | Deployed stack | Setting |
|---|---|---|---|---|
| Public (TLS) | devices, with their device token | `localhost:6393` | `<public name>:6393`, open to the internet | `MOTET_DEVICE_RELAY_LISTEN`, `MOTET_DEVICE_RELAY_TLS_*` |
| Broker (plain TCP, platform network) | device broker seats, with their seat lease | `device-relay:6394` on the Compose network | `<platform address>:6394`, private network only | `MOTET_DEVICE_RELAY_BROKER_LISTEN` |

Each listener refuses the other's hello.

On a deployed stack the relay is the `device-relay` Compose service on the
main host: the `worker-base` image, Valkey and no other credential, and the
stack's Let's Encrypt certificate mounted read-only. The relay waits for its
certificate files before it listens and loads a renewed certificate at its
next ping round (`MOTET_DEVICE_RELAY_CERTIFICATE_WAIT_SECONDS`, default 30,
is how often a waiting relay looks again), so a renewal drops no device.

- A device dials the public port with its device token; the organization's
  device broker seat dials the broker port with its seat lease. Both are checked against the platform's
  records (`identity.py`): the device registry, the seat registry (a
  `device_broker` seat's lease).
- The relay splices each device to its organization's broker as a channel on
  the broker's one connection. What they say travels inside their Noise IK
  session (`motet_sdk.link.session`), so the relay can misroute a frame but
  cannot read or forge one.
- A device stays connected while its broker is away and is attached again when
  it returns. Idle devices are pinged; a silent one is dropped.
- It records which of a person's devices are connected (the organization's
  presence record, refreshed every ping round), which decides the device tools
  a turn shows. It reads no organization data, holds no lease and wakes
  nothing.

| Module | What it does |
|---|---|
| `server.py` | `DeviceRelay`: hellos, attachments, splicing, pings, limits |
| `identity.py` | Device token and broker lease checks (a device's welcome carries its next token); the presence record, and when a device was last seen |
| `__main__.py` | `python -m motet.core.device_relay`, configured by `MOTET_DEVICE_RELAY_*` |

The protocol (frames, hellos, channels, the device and broker clients) is
`motet_sdk.link.relay`.
