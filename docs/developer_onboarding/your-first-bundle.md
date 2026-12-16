# Your first bundle

You will put code of your own into Motet: a command, and a tool an agent can call. You scaffold a bundle, add both, run them on your machine, publish, and call the command on a stack. It takes about fifteen minutes.

You need `motet`. In a checkout of this repository `uv sync` installs it with the runtime, on Python 3.14; `pip install -e "motet-sdk[cli]"` installs the SDK and the CLI, which is all steps 1 to 4 use, and needs Python 3.11 or newer for the SDK and CLI alone. Steps 5 and 6 need a Motet API, its URL in `MOTET_API_URL` ([The API URL](./quick-start-guide.md#the-api-url)), and a sign-in that may publish: an admin of your organization, or a service account.

A bundle is a versioned unit you publish, of one type. This one is a `tools` bundle, the type that holds code. [Bundle types](./bundle-manifest-and-image.md#bundle-types) lists the others.

## 1. Scaffold

```bash
motet bundle init my-bundle
cd my-bundle
```

```text
✅ Bundle scaffolded at .../my-bundle
   name: my-bundle  type: tools  namespace: my-bundle
```

You get `manifest.yaml`, an example command (`commands/hello.py`), an example tool (`tools/shout.py`) and tests for both. The namespace is the prefix of everything in the bundle: the example command is `my-bundle.hello`.

## 2. Add a command

A command is a function other code calls by name. Save this as `commands/echo.py`:

```python
from motet_sdk import motet, MotetContext, BaseCommandData
from pydantic import Field
from typing import Any, Dict

class EchoData(BaseCommandData):
    """Input for the echo command."""
    message: str = Field(..., description="Message to echo back")

@motet.command(timeout_seconds=30)
def echo(data: EchoData, motet: MotetContext) -> Dict[str, Any]:
    """Echo the given message. Use for testing bundle deployment."""
    return {"echo": data.message}
```

The two docstrings are required: lint refuses a command or its data class without one, because they are how an agent finds the command.

## 3. Add a tool

A tool is a function a model chooses to call. Save this as `tools/hello_tool.py`:

```python
from motet_sdk import motet
from pydantic import BaseModel, Field

class HelloToolParams(BaseModel):
    """Who to greet."""
    name: str = Field(default="World", description="Name to greet")

@motet.tool(
    description=(
        "Return a greeting for one name. Use when the user asks to be greeted. "
        "Do not use it to send messages to other people. Returns the greeting text."
    ),
    name="hello_tool",
    schema=HelloToolParams,
)
def hello_tool(params: dict) -> dict:
    """Return a greeting for the given name."""
    return {"message": f"Hello, {params['name']}!"}
```

The model decides from the description alone, so it says four things: what the tool does, when to use it, when not to, and what it returns. The `schema=` model checks every call before the function runs and fills in defaults, so `params["name"]` is always there.

## 4. Run them on your machine

```bash
motet bundle lint .
motet bundle run echo . --in-process --data '{"message": "hi"}'
motet bundle run hello_tool . --in-process --data '{"name": "Ada"}'
```

Lint warns once, about the description of the scaffold's own example tool, and ends with `✅ Lint passed`. Each run prints the name it called and the result:

```text
✅ command my-bundle.echo (0.0 s)
{
  "echo": "hi"
}
```

```text
✅ tool my-bundle.hello_tool (0.0 s)
{
  "message": "Hello, Ada!"
}
```

Nothing here touched a stack: the notes under each result say what was faked. Pass a number as the name and the call fails before your function runs: `input does not match HelloToolParams: name: Input should be a valid string`.

## 5. Publish

```bash
motet deploy dir-deploy .
```

This zips the folder and uploads it. The stack lints the bundle again and builds its image, and the answer names the version it published.

## 6. Call it on the stack

```bash
motet command run my-bundle.echo --data '{"message": "hi"}' --json
```

The answer carries `{"echo": "hi"}`, this time from the bundle's own process on your organization's bundle seat.

## What you have

A published bundle with a command you can call by name and a tool your organization's agents can be given. It holds code only: an agent, a workflow or a skill goes in a bundle of another type under the same namespace, and lint refuses a bundle that mixes them.

Next: [From your machine to production](./from-your-machine-to-production.md) tests the bundle in its image, checks what publish would refuse, and ships it through staging.

Also from here:

- [Building your first command](./building-your-first-command.md): a command that reaches the rest of Motet, with its permissions and tests
- [Write a tool](./write-a-tool.md): every option of a tool, what lint asks of a description, and who is calling
- [The bundle manifest, exec configuration and image](./bundle-manifest-and-image.md): types, the scaffold's files, code shared between modules
- [Publish and install a bundle](./bundle-scoping-and-visibility.md#publish): from git, the API or Manage, and who may publish what
