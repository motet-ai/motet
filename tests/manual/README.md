# Manual Test Scripts

Harnesses for checks that need real model weights, a running local-inference
manager, or a live third-party API. They sit next to the suite so they are easy
to find, but pytest never collects them: `conftest.py` here sets
`collect_ignore_glob = ["*.py"]`. Run each one with `python`.

## Local models

These drive the local-inference path (`LocalAdapter` → `LocalInferenceClient` →
Redis Streams → `LocalInferenceManager` → llama.cpp) with GGUF files from
`MOTET_LOCAL_MODEL_DIR`. Small models run in the `local-inference` container;
larger ones run on the host (Metal). Each script's header lists its model
arguments and options.

| Script | Checks |
|---|---|
| `_adr0117_smoke.py` | Each model loads its embedded chat template (or the pinned fallback) and stops cleanly |
| `_adr0117_structured.py` | Grammar-constrained decoding returns JSON that satisfies the schema |
| `_adr0117_thinking.py` | Reasoning text is split from the answer, streamed and not streamed |
| `_adr0117_tools.py` | Native tool calls parse into canonical tool call requests |
| `test_genui_structured_output.py` | `LLMRequest.output_contract` constrains local decoding end to end |
| `test_local_chat_genui.py` | Chat through a standalone manager; `--warm-check` shows a new client hitting the warm model cache |

```bash
# In the local-inference container (CPU):
docker exec -e PYTHONPATH=/app motet_dev-local-inference-1 \
  python /app/tests/manual/_adr0117_structured.py gemma-4-e4b

# On the host, starting a manager for the run:
MOTET_LOCAL_MODEL_DIR="$PWD/models" \
  python tests/manual/test_local_chat_genui.py --autostart
```

## OpenAPI adapter

`benchmark_fastmcp_openapi_load.py` times loading an OpenAPI spec into FastMCP
the way the OpenAPI adapter does, and can compare two specs for the same API:

```bash
python tests/manual/benchmark_fastmcp_openapi_load.py --compare-zoom
```

## Adding a script

Write a harness here only when it needs something CI cannot provide (model
weights, a live service). Anything that can run against mocks belongs in
`tests/unit/`. Delete a script when the path it exercises is removed.
