## Runtime tree: motet

**Motet runtime Python package** — orchestration, workers, tools, interfaces, and related code that executes in the FastAPI process and Taskiq workers (contrasts with **`motet-sdk/`**, which is the bundle-author contract only).

### Purpose

- Ship the **domain + infrastructure** layers other packages import as **`motet.*`** during production runs.
- Isolate **HTTP/UI adapters** under **`interfaces/`** from **`core/`** business logic. The operator CLI (`motet`) lives in the SDK (`motet_sdk.cli`).

### Layout

| Path | Role |
|------|------|
| **`core/`** | Commands, reasoning, tools, memory, models, RAG, workers, distributed state, registry, execution, etc. |
| **`interfaces/`** | REST API (`api/v1`), frontend workspace, templates, session plumbing |
| **`log_safety.py`** | Runs on `import motet`: tracebacks never show local variables, and a URL's password shows as `***` in every log line (structlog, stdlib `logging`, uncaught exceptions) |

Subpackages under **`core/`** and **`interfaces/`** usually include their own **`README.md`** with **`## Package:`** style documentation.

### Related

- Repository overview: **`README.md`** (repo root)
- Agent / contributor rules: **`AGENTS.md`**
- Bundle SDK: **`motet-sdk/`**
