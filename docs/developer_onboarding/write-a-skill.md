# Write a skill

For the builder whose agent should follow a procedure only when it applies: a refund policy, a house style, a script that turns orders into a spreadsheet. You will write two skills, one of text and one with a script, and give them to an agent.

A skill is a folder holding a `SKILL.md` and, optionally, scripts. The model sees only a compact catalog of names and descriptions until it calls `core.activate_skill`, which loads the full instructions. An organization can therefore carry dozens of skills at a cost of a couple of lines of context each, and pay for the long-form content only when one turns out to be relevant.

## Scaffold a skills bundle

```bash
motet bundle init refund-skills --type skills
cd refund-skills
```

You get `manifest.yaml` and one example, `skills/hello/SKILL.md`. A skill's id is the bundle's namespace and the skill's name: `refund-skills.refund-policy` below.

A skills bundle holds skills and nothing else. The agent that uses them is in a bundle of its own ([Bundle types](./bundle-manifest-and-image.md#bundle-types)).

## Write the instructions

Save this as `skills/refund-policy/SKILL.md`:

```markdown
---
name: refund-policy
description: How to decide and word a refund. Use when someone asks for money back; gives the rule to apply and the reply to send.
---

# Refund policy

1. Ask for the order number if you do not have it.
2. Inside 30 days of delivery, offer a full refund.
3. After 30 days, offer store credit, and say why.
4. Never promise a date the money arrives. Say "5 to 10 business days".
```

The two frontmatter fields are required:

- **`name`** is lowercase letters, digits and single hyphens, at most 64 characters, and the same as the folder.
- **`description`** is all the model has when it chooses. Say what the skill does and when to use it. The catalog and search use its first 1,024 characters.

The body is read only after activation, so it can be as long as the procedure needs. Once loaded, a skill stays active for the rest of the conversation.

## Add a script

A skill's scripts sit in its folder, and `SKILL.md` says how to run them. Save this as `skills/order-export/SKILL.md`:

````markdown
---
name: order-export
description: Turns a list of orders into a CSV file. Use when someone asks for their orders as a spreadsheet; returns the file.
---

# Order export

Write the orders as JSON to `orders.json`, then run:

```bash
python3 scripts/to_csv.py orders.json /scratch/outputs/orders.csv
```

The person receives `orders.csv` with your reply.
````

And this as `skills/order-export/scripts/to_csv.py`:

```python
import csv
import json
import sys

orders = json.load(open(sys.argv[1]))
with open(sys.argv[2], "w", newline="") as out:
    writer = csv.DictWriter(out, fieldnames=sorted(orders[0]))
    writer.writeheader()
    writer.writerows(orders)
print(f"wrote {len(orders)} orders")
```

After activation the model is handed `core.skill_shell`, which runs a command from the skill's folder in the skill's workspace, so `python3 scripts/to_csv.py` runs as written. A file the script writes into `/scratch/outputs` goes to the person with the reply. `SKILL.md` is the only place a skill describes its commands: a skill registers no tools of its own.

Name what the scripts run on in `config/exec.yaml`:

```yaml
base_image_stack: python-minimal
network: none
```

The stack is the image the scripts find their programs in, and `network` is what they may reach: `none`, `open`, or a list of hosts. A script installs nothing at run time; its packages come with the image. [Skills reference](./skills-reference.md#image-stacks) lists the stacks and how to add packages to one.

## Check and publish

```bash
motet bundle lint .
motet bundle check .
motet deploy dir-deploy .
```

Lint holds each `SKILL.md` to the public format's constraints, and publish refuses what lint refuses. `motet skills list` shows what is loaded.

Publishing installs the bundle for your organization and keeps the version private to it. A platform admin's publish is the platform's own and installs the bundle for every organization; `--publisher ORGANIZATION` publishes into that organization's registry and installs it there alone:

```bash
motet deploy dir-deploy . --publisher acme
```

Publish builds the bundle's image and audits its Python packages. A package with a known high or critical vulnerability that a newer release fixes is refused, naming the package and the release that fixes it: raise the pin in the bundle's requirements file and publish again.

## Give it to an agent

Each turn sees only the skills its agent selects, out of those installed for the turn's organization and project.

- **The built-in agent** sees every installed skill. Ask it for a refund and it loads `refund-policy` on its own.
- **An agent you publish**, in an `app` bundle, sees none until its entry in `agents/agents.yaml` names them:

```yaml
agents:
  - agent_id: "support"
    skill_ids: ["refund-skills.refund-policy", "refund-skills.order-export"]
```

`skill_mode: discovery` in place of `skill_ids` gives the agent every installed skill.

A person can also load a skill by name: `/refund-policy` or `$refund-policy` in a message.

## Use a skill you already have

The format is the public Agent Skills one, and that compatibility is not theoretical: the published vendor skill set (`pdf`, `xlsx`, `pptx`, `docx`, `mcp-builder` and a dozen more) is used unmodified as a test fixture. `motet bundle init my-skills --type skills --from <repository, zip or folder>` turns published skills into a bundle as they are. [Skills reference](./skills-reference.md#a-skills-commands-skillmd) covers importing, skills that read each other, and the programs a skill needs.

### Install the vendor skill set

Import every skill in the repository's `skills` folder. `--name` names the bundle; without it the name is the imported folder's. The pptx skill installs Node packages when it runs, so its scripts are let through to the npm registry:

```bash
motet bundle init vendor-skills --name vendor-skills --type skills --from "https://github.com/anthropics/skills#skills" --network hosts:registry.npmjs.org
```

The command prints each skill it imported with its license; read the licenses before you offer the skills to anyone else. The import writes `config/exec.yaml` with the `code` stack, which carries Node, LibreOffice, Poppler and pandoc. It does not add the Python packages the document skills' scripts import. Name them in `exec/requirements.txt`:

```text
pypdf>=7.2,<8
pdfplumber>=0.11,<0.12
pdf2image>=1.17,<2
Pillow>=13,<14
defusedxml>=0.7.1,<0.8
lxml>=6,<7
openpyxl>=3.1.5,<4
python-pptx>=1.0.2,<2
python-docx>=1.2,<2
markitdown[pptx,docx,xlsx]>=0.1.8,<0.2
PyYAML>=6.0.2,<7
```

and point `config/exec.yaml` at the file:

```yaml
base_image_stack: code
requirements_path: exec/requirements.txt
network:
  hosts: [registry.npmjs.org]
```

Then check and publish as for any skills bundle, and list what is loaded:

```bash
motet bundle check vendor-skills
motet deploy dir-deploy vendor-skills
motet skills list
```

Lint warns about the vendor scripts that start programs or open sockets; the warnings do not stop the publish. The built-in agent sees the skills at once (`vendor-skills.pdf`, `vendor-skills.xlsx` and the rest); an agent you publish names the ones it uses.

## The limits

- **A script needs a workspace.** Every skill command runs in a workspace of its own, never on a worker. A text-only skill needs none.
- **Past 40 skills the catalog is one line.** An agent with `skill_mode: discovery` and more than 40 skills in scope is told only how many there are, and finds one with `core.tools_search`, which is less accurate than the catalog. An agent that names its skills with `skill_ids` always gets the whole catalog.
- **`allowed-tools` grants nothing.** The field is not shown to the model, and lint warns on it.
- **Motet runs the skill itself.** A skill is not handed to a model vendor that hosts skills.
- **A skill is not a tool.** It has no schema and returns nothing: it changes what the model knows. For a typed call, [write a tool](./write-a-tool.md).

## Where to go next

- [Skills reference](./skills-reference.md): image stacks, a skill's network and the credentials it is given
- [Workspaces](./workspaces.md): where a skill's scripts run, and what they cannot reach
- [The `skills-demo` example](./example-bundles.md#skills-demo--agent-skills): a bundle you can publish as it is
- [Connect it to your systems](./connect-your-systems.md): a tool, an MCP server or a skill, and which to reach for
