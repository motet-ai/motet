# Device link

`motet_sdk.link` is the contract between a person's device and their organization's device broker seat. The device runtime (`motet-device`) is one end and the broker seat is the other; both import this package, so neither can drift from it. It is not something bundle code calls: a bundle reaches a person's device through the device tools (`motet.tools.execute("core.device_file_read", ...)`), and the broker runs the leaf on the device for it.

Install it with the `link` extra, which adds `cryptography` (`motet-device` depends on it):

```bash
pip install "motet-sdk[link]"
```

`motet_sdk.link` itself imports nothing, so the SDK loads without `cryptography`; import the module you need.

| Module | What it holds |
|---|---|
| `motet_sdk.link.device` | The `device_v1` interface (`device_v1.json`): every method between device and broker with its direction, the JSON Schema of its params and result, and its named errors (`motet.device.Refused`, `NotFound`, `CallFailed`, `Timeout`, `Cancelled`, `Busy`, `Protocol`), plus each device tool's leaf arguments and raw result. `DEVICE_LEAVES` lists the device tools by leaf name (`device_file_read`, `device_shell`, ...); the platform's tool for a leaf is `device_tool_name(leaf)`, `core.<leaf>`. `INTERFACE_VERSION` is the interface's version (3): the device says it in `ready`, and a broker that serves another refuses the link with the cause ("update motet-device"). `validate_args` and `validate_leaf_result` check a call against it, and `READY_TIMEOUT_SECONDS` bounds a new link at both ends. |
| `motet_sdk.link.noise` | `Noise_IK_25519_ChaChaPoly_BLAKE2s`: the device initiates with the broker's public key and sends its own static key encrypted; the broker accepts only the key on the device's record. `KeyPair` (with `public_b64()`), `encode_public_key` and `decode_public_key` (base64, checked to be 32 bytes) are how keys travel at registration. |
| `motet_sdk.link.session` | `SecureLink`: the bundle process's JSON-RPC frames inside the Noise session, over any `ByteWriter` (an asyncio stream, or a relay attachment). `initiate` is the device's side and `accept` the broker's. A frame larger than one Noise message (65535 bytes) is split; a part that does not decrypt closes the link. |
| `motet_sdk.link.peer` | `LinkPeer`: JSON-RPC on a link, every message held to `device_v1`; a method the side may not receive, or params and results that do not conform, are refused as `Protocol`. |
| `motet_sdk.link.relay` | The device relay's outer protocol inside TLS: frames, the device and broker hellos, attachments (one channel per device on the broker's connection), pings. `RelayDeviceClient` and `RelayBrokerClient` are the two ends; `FrameWriter` writes each frame whole; `parse_host_port` reads `host:port` addresses. The relay splices bytes and cannot read or forge what the two ends say. |
| `motet_sdk.link.device_home` | The device's home, `~/.motet/devices/<profile>/` (owner-only): `device.key` (the private key, made on the device), `device.json` (the registration: device id and token, organization, relay address, broker public key, the API it was registered with), `relay-ca.pem`, and `config.json` (shared `folders`, the `SWITCHES` `exec`, `clipboard` and `processes`, `exec_unsandboxed` (commands run without the sandbox), `max_calls`, `exec_env`: the variable names a command sees beyond `EXEC_ENV_ALWAYS`, never one starting `EXEC_ENV_RESERVED_PREFIX`, `MOTET_`, `exec_read`: the absolute paths a sandboxed command may read beyond the shared folders and the system paths, checked by `check_exec_read`, `exec_network_hosts`: the hosts a sandboxed command may reach through the device's proxy, as names, `*.` names or IP addresses, checked by `check_exec_network_hosts`, `exec_network_local`: whether those may be local or private addresses, `exec_deny`: command patterns the device refuses itself, checked by `check_exec_deny`, and `exec_escalation`: whether a command the person approved may run outside the sandbox). Everything is off until the person turns it on. `exec_warnings(config, system)` is what `motet device status` and the runtime's `describe` warn of: commands run unsandboxed, may reach local addresses (`exec_network_local`), or are refused on an OS outside `SANDBOXED_SYSTEMS` (`no_sandbox_refusal`, the device's own refusal text); `path_under` is the one folder-containment rule the device, its sandbox and the CLI share. `motet device` writes the home and the device runtime reads it. While the runtime runs, `runtime.pid` and `link.json` (what it last said about its link: connecting, connected, linked, failed or refused with the error), which `motet device status` reads. |

A device holds nothing of its organization: no data access, no vault access, no tenant key. It answers only the broker's `describe`, `call`, `cancel`, `notify` (a desktop notice for the person) and `ping`, under its own allowlists, and no method lets it ask the platform for anything.

## Shell command rules

`motet_sdk.shell_rules` is the one matcher for the rules on `core.device_shell`: the platform holds a command to an organization's command patterns and the person's rules with it, and the device holds it to its own `exec_deny`. It is pure policy and reads a command line with tree-sitter-bash, from the `shell` extra (`motet-device` depends on it):

```bash
pip install "motet-sdk[shell]"
```

```python
from motet_sdk.shell_rules import CommandRule, Effect, evaluate

verdict = evaluate("git status && git push origin main", [CommandRule("git push *", Effect.ASK)])
verdict.effect                 # Effect.ASK: every subcommand must pass, and the strictest decides
verdict.asked()                # ("git push origin main",)
```

`split_command` returns every simple command of a line (lists, pipelines, subshells, loops, substitutions) with assignments and the wrappers that run the rest of their arguments (`WRAPPERS`: `time`, `nice`, `timeout`, `nohup`, `env`, `command`, `exec`, `sudo`, `xcrun`, ...) stripped, and the reasons a line asks whatever the rules say (`Split.forced`: a substitution, `eval`, a shell run with `-c` among its options, a program that runs a command built from its input or arguments (`RUNS_ARGUMENTS`: `xargs`, `watch`, the terminal multiplexers `tmux`, `screen` and `dtach`, `script`, `ssh`, `flock`, `at`, ...; and `find -exec`, `env -S`), a function definition, a program name that is not plain text, a line the parser cannot read). A pattern is words compared one by one, `*` within a word, a last `*` for any further words; `deny` beats `approve` beats `ask` beats `allow`; a subcommand no rule matches gets `evaluate`'s `default`. `Verdict.suggested_patterns()` is what "always allow" saves, only where the default asked. `validate_pattern` is the one check for a pattern.

The device runs each `core.device_shell` command through `motet_sdk.process.runner.run_call`, the runner the workspace seat uses too: the command in a new session, its whole process group killed on a timeout or a cancel, each stream capped (`tail=True` keeps the end), every chunk handed to `on_output` as it is read when a caller passes one (`OutputBatcher.feed` batches it every 0.25 s, decodes it per stream, keeps each batch's last 4 KiB with a `skipped` count and stops at 1 MiB with one `truncated` mark; the workspace seat streams a shell's output that way), and the call over when the command's own process exits. A background child that still holds the output gets `EXIT_GRACE_S` (2 s), then the group is killed. It is stdlib only.
