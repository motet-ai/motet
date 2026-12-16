# MCP Unit Tests

Unit tests for `motet.core.mcp`: the stream protocol, the per-server proxy,
the stream link, server settings and credentials, and the client. Everything runs against
mocks; no test here reaches Redis, Docker, or a real MCP server.

## Layout

| Path | Covers |
|---|---|
| `test_protocol.py` | Stream and context types, message models, stream naming, context selection |
| `test_stream_encryption.py` | Encrypted stream payloads |
| `test_tool_lists.py`, `test_user_tool_views.py` | Stored tool lists and per-user tool views |
| `test_person_tool_vectors.py` | The tools a person's server lists beyond the stored list: their embedded text and content hash (the catalog indexer's), one embedding per project in requests of at most eight under the keyed transform, the view's `added` names and hashes (an empty hash and a warning when the embedding fails), and the filter that carries them for their person only |
| `test_mcp_tool_execution_call.py`, `test_mcp_user_grant.py` | Tool calls through the MCP path and user grants |
| `test_not_offered_tool_refused_first.py` | A tool the install's review does not offer is answered on the worker before the entry check, a credential read or a seat, and the tools API answers it with 403 |
| `test_stream_link.py`, `test_link_tool_view.py` | The stream link's key and sealed entries; the tool view a worker lists once a server starts or says its tools changed, under each rule (held to its review, trusted to change) |
| `test_stream_link_tools_mark.py` | A worker acting on the mark of a server's changed tools: once per change, one listing at a time |
| `test_changing_tools_test_server.py` | The operator's `changing_tools_test` server run as a child process: each control tool's change, its announcement, and the kind a review reports for it (skipped without `node`) |
| `test_tool_review.py` | The review a server is held to, its hold, the hold of a server trusted to change, a hold that takes over on a running server when the review changes, and the review's digest |
| `test_server_config_validation.py`, `test_stdio_discovery_bearer_placeholder.py` | The server settings model's rules and the discovery placeholder |
| `test_instance_environment.py`, `test_required_credentials.py` | The environment a worker builds for a server, and the failure when a credential it needs is missing |
| `test_organization_entry_reader.py` | A server that acts as the organization reads the organization's entry; a service principal's call uses the entry shared with it; the idle pass and a server's own key's audit row |
| `test_server_control.py` | Disable, enable, restart and status; turning an organization's trust in a server on or off |
| `proxy/` | Stream bridge, proxy lifecycle, stdio readers (rootfs), the seat's server command, elicitation, warm snapshots |
| `client/` | Encrypted tool lists, response-group isolation, a worker's ensure and spawn of a server's seat |
| `adapters/` | OpenAPI adapter request safety |

## Fixtures (`conftest.py`)

- **Autouse `get_redis_client` patch** (`mock_redis_manager`): applied through
  `monkeypatch`, so a test that monkeypatches `get_redis_client` itself unwinds
  on the same stack and no mock outlives its test. Tests that need a Redis
  client with stream behavior build their own (`proxy/test_stream_bridge.py`).
- Tests named `performance`, `concurrent`, or `stress` get the `slow` marker.

## Running

```bash
# All MCP unit tests
pytest tests/unit/core/mcp -q

# One file
pytest tests/unit/core/mcp/test_protocol.py -v

# With coverage
pytest tests/unit/core/mcp --cov=motet.core.mcp --cov-report=html
```
