# Write a tool

For the builder whose agent needs to do something no tool does yet. This page takes a tool from a function to something a model calls well: the description, the parameters, who is calling, and the options.

It assumes a `tools` bundle to put the tool in. [Your first bundle](./your-first-bundle.md) makes one in fifteen minutes.

## Write the function

A tool is a function in your bundle's `tools/` folder, declared with `@motet.tool`. It is registered as `<namespace>.<name>`, and its code runs in the bundle's own process.

```python
from motet_sdk import motet
from pydantic import BaseModel, Field

class MathParams(BaseModel):
    """The two operands."""
    a: float = Field(..., description="First operand")
    b: float = Field(..., description="Second operand")

@motet.tool(
    description=(
        "Add two numbers exactly. Use for sums the answer depends on. "
        "Do not use it for other arithmetic. Returns the sum as result."
    ),
    name="math_add",
    schema=MathParams,
    category="calculator",
    keywords=["math", "add", "arithmetic"],
    cost_class="low",
)
def math_add(params: dict) -> dict:
    """Return the sum of a and b."""
    return {"result": params["a"] + params["b"]}
```

Call it without a stack:

```bash
motet bundle run math_add . --in-process --data '{"a": 2, "b": 3}'
```

## Using `@motet.tool` effectively

The options:

- `description` (required): written for the model, which decides whether to call the tool from this text alone. Say four things: what the tool does, when to use it ("Use when …"), when not to or what to use instead ("Do not use … ", "… instead"), and what it returns ("Returns …").
- `name` (optional): explicit tool name; defaults to function name.
- `schema` (recommended): Pydantic model for parameters, checked before every call. Give every field a `Field(description=...)`; the model sees nothing else about it.
- Optional metadata: `category`, `keywords`, `cost_class`, `observation_formatter`, `presentation` (for example `{"observation_clip": "tail"}` to keep the end of the output rather than the start, `{"observation_media": "image"}` when the product is an image artifact, or `{"drop_arguments": ["filename"]}` to hide and strip caller-only arguments).

The `schema=` model checks every call's parameters before the function runs, and the defaults are filled in. A call whose parameters do not match fails with a `ToolInputError` naming each field (for example `tool 'my-bundle.hello_tool' input does not match HelloToolParams: name: Input should be a valid string`), and the function does not run.

- Do not include the bundle's prefix in `name`. Use `math_add`, not `my-bundle.math_add`. If you omit `name`, the function's name is the tool's.
- The tool function and the parameter model each need a docstring; lint refuses one without.

How much of a result the model sees, and whether a repeated call in a turn is answered from the first result, are options too: [How a result is shown to the model](./tool-ecosystem.md#how-a-result-is-shown-to-the-model).

## Write the description for the model

The model reads the description to decide whether the tool applies at all, and it has nothing else to go on. "Fetches a URL" is much weaker than a sentence that says when to reach for the tool and what comes back.

`motet bundle lint` warns when a `@motet.tool` description misses when to use the tool, when not to, or what it returns, when a schema field has no description, and when a description names a tool in the provider form (`core__memory_store`) instead of its canonical name. It looks for the cue words above. A `@motet.tool` with no description is a lint error, because the bundle would not import. To check a description in your own tests, use `motet_sdk.tool_description.description_problems`.

When a description or an agent's `system_prompt` names another tool, use its canonical name (`core.memory_store`, `my-bundle.math_add`, `mcp.github.list_issues`), as everywhere else. Motet shows the model each known tool name in the form its tool list uses. A name in quotes (`'core.web_search'`) is left as written, for an argument value such as a `tool_name` to pass. Text your tool returns is data and is passed through as written: to name a tool there (an error that says what to call next), write `model_tool_name("my-bundle.math_add")` (`from motet_sdk import model_tool_name`).

## Let the schema do the work

When an agent calls a tool, the model fills in the arguments from the schema Motet exports: each parameter's name, type, description, and whether it is required. Nothing in Motet parses intent or repairs arguments afterwards.

- **Types and constraints do real work.** A parameter typed as an enum gets a valid value far more reliably than a free-form string.
- **Required is a forcing function.** The model must supply a required field or not call the tool.

## Who is calling

Every argument in a tool call is the model's. Motet fills no parameter: a field named `user_email`, `project_id` or `api_key` gets whatever the model wrote, as its schema asks. Do not put identity or credentials on a tool's schema.

- **Identity**: a bundle tool reads the caller inside the function with `resolve_current_identity()` (`tenant_id`, `project_id`, `principal_id`); a bundle command reads its `MotetContext` (`motet.principal_id`, `motet.conversation_id`, `motet.task_id` and the rest).
- **Credentials**: a tools bundle's code reads a person's Lockbox entry with `motet.lockbox.use(entry)` and the organization's shared credentials through `motet.vault`. An MCP server that acts as the person runs as that person's own instance, with that person's token from the Lockbox in its environment.
- **A field the model must not set**: mark it `json_schema_extra={"x-imf-hide-from-llm": True}`; the exported schema leaves it out.

```python
from typing import Any, Dict

from motet_sdk import motet, resolve_current_identity

@motet.tool(description="List the caller's saved notices. Returns their subjects, newest first.", name="my_notices")
def my_notices(params: Dict[str, Any]) -> Dict[str, Any]:
    """List the caller's notices, read for the person the call runs as."""
    identity = resolve_current_identity()
    return {"principal_id": identity.principal_id, "notices": []}
```

A shared MCP server (one instance for everyone) that needs the caller on each call has no way to get it: Motet does not send the caller in a tool call's arguments or its MCP `_meta`.

## When the model fills the arguments badly

1. Tighten the types in the `schema=` model: enums and constrained types beat free strings.
2. Rewrite the description to say when to use the tool, not just what it does.
3. Mark the parameters the tool cannot work without as required.
4. Read the schema the model sees with `core.tool_describe`, for a tool your organization has published (`my-bundle` is your bundle's namespace):

   ```bash
   motet tools call --name core.tool_describe --params '{"name": "my-bundle.math_add"}'
   ```

   The answer has the description and the parameter schema as the model gets them, with each field's description, type, bounds and default.
5. If the tool needs the caller's identity or a credential, read it outside the arguments ([Who is calling](#who-is-calling)).

## The limits

- Every argument is the model's. Motet fills none, and a shared MCP server cannot learn the caller from a call.
- The description checks in lint look for cue words ("Use when", "Do not use", "Returns"). They cannot tell whether the description is true.
- A tool's parameters are checked only when it declares a `schema=` model.

## Where to go next

- [How an agent finds a tool](./how-an-agent-finds-a-tool.md): why a tool nobody listed can still be called
- [Tools reference](./tool-ecosystem.md): names, the built-in tools, calling a tool from code, timeouts
- [Permissions and credentials](./sdk-permissions-and-credentials.md): what your tool may reach, and the Lockbox
- [From your machine to production](./from-your-machine-to-production.md): test the bundle in its image and ship it
