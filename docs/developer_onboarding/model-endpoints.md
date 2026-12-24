# Model endpoints

A model endpoint is a model server or gateway of your own that Motet calls: Ollama, llama.cpp's server, vLLM, LM Studio, a gateway such as LiteLLM, or a hosted service that answers OpenAI's Chat Completions or Responses format. Motet runs no chat model itself and installs none. It stores how to reach yours and calls it.

## What an endpoint holds

| Setting | Meaning |
|---|---|
| **Name** | The provider name its models are picked by, as in `acme-gpu:qwen3`. Lower-case letters, digits and hyphens. Not a built-in provider's name |
| **Address** | The base URL, usually ending in `/v1` |
| **Protocol** | `chat_completions` (the default) or `responses` |
| **Sign-in** | Nothing, an API key, a username and password, secret headers, or headers beside a key or password |
| **Models** | For each: the name the server knows it by, its context window, the longest reply, what it can do (tools, JSON schema, images, thinking) and optionally a display name and a price |

Motet believes what you declare. It does not ask the server what a model can do, so set the context window to what the server is set to, and declare tools only for a model whose server returns tool calls as tool calls.

Two things depend on the server rather than on Motet:

- **Thinking off.** There is no setting every server reads for it, so a model that thinks unless told otherwise keeps thinking with thinking turned off.
- **A server that does not answer.** Motet gives up on connecting to an address after 10 seconds, and tries three times. Once connected, a reply has the same time limit as any model call.

## Add one for your organization

An organization's admin adds endpoints in **Manage › Credentials › Model keys**, under **Model endpoints**, with **Add endpoint**. Only your organization sees them.

From a terminal, describe the endpoint in a file. A sign-in written as `${NAME}` is read from your environment, so it stays out of the file:

```yaml
base_url: https://llm.acme.example/v1
protocol: chat_completions
sign_in:
  api_key: ${ACME_GPU_KEY}
models:
  - name: qwen3
    display_name: Qwen 3
    context_window_tokens: 32768
    max_output_tokens: 4096
    tools: true
    thinking: true
    price: {input_per_mtok: 0.2, output_per_mtok: 0.6}
```

```bash
motet model-endpoints set acme-gpu --file gpu.yaml
motet model-endpoints list
motet model-endpoints remove acme-gpu
```

A sign-in is never shown again. A change that leaves `sign_in` out keeps the stored one, unless the address changes: then give it again.

The address must be public and use `https`. An address inside a private network is refused.

## Add one for every organization

Whoever runs the install lists endpoints in a settings file, `config/model_endpoints.yaml`, or the file `MOTET_MODEL_ENDPOINTS_FILE` names. `config/model_endpoints.example.yaml` is a starting point. Every organization can use them unless its provider policy refuses the endpoint's name. The API and the platform worker read the file when they start. An endpoint saved or removed, by either kind of admin, reaches running agents within half a minute. An endpoint with a mistake in it (a bad value, a `${NAME}` that isn't set, `http` with no private range listed) is left out and logged as an error (`operator_model_endpoint_skipped`); the others work and the API starts. Check the log if an endpoint is missing from the picker.

A server on a private network also needs its range and port listed:

```bash
MOTET_MODEL_ENDPOINT_PRIVATE_RANGES=10.20.0.0/24:8000
```

Inside a listed range `http` is accepted; a call over `http` to any other address is refused. A name with an address in a listed range is reached at that address, whatever other addresses it has. Three things to know before you list one:

- Only worker seats reach it. Give the narrowest range and one port: a seat can reach everything listed, not only through Motet.
- A range that covers Motet's own services or a cloud metadata address stops the stack from starting.
- On a Firecracker install the range must be IPv4.

On the local Compose stack, a model server on the same machine is at `host.docker.internal`. Its address is private, so list the range Docker gives it (`192.168.65.0/24:11434` for Ollama on Docker Desktop).

## Who pays and what is recorded

Each call is recorded with its tokens, like any model call. It costs what the model's declared price says. A model with no price is recorded without a cost and adds nothing to a dollar budget, so a budget does not limit it.

## Turn organizations' own endpoints off

A platform admin decides whether organizations may add endpoints; they may unless the policy says otherwise. It is **Edit default terms** (or an organization's **platform terms**) on the Model keys page, or:

```bash
motet providers policy set --own-endpoints off
```

Stored endpoints are kept and not used.

## Names

An organization cannot take the name of an endpoint the install already has. If the install later adds a name an organization uses, the install's works under it and Manage says the organization's is not used until it is saved under another name.

## Not built

Signing in with a client certificate, or with an OAuth token Motet fetches for a gateway.

## Where to go next

- [Model keys](./model-keys.md): whose key each hosted provider's calls use
- [Supported models](./supported-models.md): the providers Motet speaks to directly
- [Admin API reference](./admin-api-reference.md): the routes behind the page and the commands
