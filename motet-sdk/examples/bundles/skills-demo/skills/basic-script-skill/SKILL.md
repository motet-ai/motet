---
name: basic-script-skill
description: >
  Motet demo skill that runs a bundled Python script and returns a JSON
  envelope. Use to verify skill deployment and script execution.
---

# Basic Script Skill

Use this skill to verify that the skill's files are deployed and that its
scripts run in the skill's workspace.

## How To Use

Run the script from the skill's folder with `core.skill_shell`:

```bash
python3 scripts/echo_payload.py --text "bundle-skill-smoke"
```

`python3 scripts/echo_payload.py --help` lists the options.

## Expected Behavior

- Script prints a single JSON object to stdout.
- JSON includes `ok: true`, `message` with your input text, and `source`
  identifying this skill (`skills-demo.basic-script-skill`).
