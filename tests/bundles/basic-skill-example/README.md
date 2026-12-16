# basic-skill-example

A minimal Motet bundle whose only job is to make end-to-end skill execution
testable: one skill in the Agent Skills format (`SKILL.md` plus a script) and
the bundle's `config/exec.yaml`.

## What's in the bundle

```
basic-skill-example/
├── manifest.yaml
├── config/exec.yaml          # base_image_stack: python-minimal
└── skills/
    └── basic-script-skill/
        ├── SKILL.md          # what the skill does and the command to run
        └── scripts/
            └── echo_payload.py
```

When this bundle is deployed, the platform registers one skill,
`basic-skill-example.basic-script-skill`. Its `SKILL.md` is the only place
the skill describes its commands. After the model activates it with
`core.activate_skill`, it runs the command from `SKILL.md` with
`core.skill_shell`, from the skill's folder `/scratch/skills/basic-script-skill`
in the skill's workspace (a Docker container or a Firecracker microVM on the
bundle's image stack).

## Testing it

### 1. Deploy into a local stack

```bash
motet local up
motet deploy dir-deploy ./tests/bundles/basic-skill-example
motet deploy list          # confirm the bundle is published
motet skills list          # basic-skill-example.basic-script-skill
```

### 2. Run the skill from a chat

```bash
motet chat --new \
  --message "Use the basic-script-skill to round-trip the text 'sticky'."
```

The agent activates the skill and calls `core.skill_shell` with
`python3 scripts/echo_payload.py --text "sticky"`. The reply includes the
script's JSON (`ok: true`, `message: "sticky"`).

### 3. Look in Manage

- **Bundles**: `basic-skill-example` with the `python-minimal` image stack.
- **Skills**: `basic-skill-example.basic-script-skill` with its description.
- **Workspaces**: the skill workspace the chat made, keyed on the
  conversation and the skill.

## Troubleshooting

- **Script not found**: `core.skill_shell` commands start in the skill's
  folder, so `scripts/echo_payload.py` resolves to
  `skills/basic-script-skill/scripts/echo_payload.py`.
- **The call fails before the script runs**: the workspace seat did not
  start. On Docker, the platform worker needs the Docker socket and the
  stack's image (`python:3.14-slim`).
