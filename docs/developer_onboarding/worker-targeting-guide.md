# Worker Targeting Guide

## Overview

**Worker targeting** controls which workers execute your commands. It matters for:

- **Runtime command authors** – A core command's name places it in a **component**; the router sends it to a worker that serves that component. The decorator takes no routing arguments.
- **Tool developers** – A tool call (`core.tool_execution`) belongs to its tool's component: `mcp.<server>.<tool>` is `mcp`, the host-bound tools are `core.device`, and the rest are `core`.
- **Bundle developers** – A bundle is its own component (`bundle:<id>`): its commands run on the bundle's own seat. Its targeting controls which workers *load* the rest of it (worker IDs) and who can see it, and work that has to run elsewhere goes through core tools.

**Devices:** All work runs on workers in your deployment. Device tools reach a person's own machine through the organization's device broker seat. See [Worker System & Routing — Devices](./worker-system-routing.md#devices) and [Connect your machine as a device](./connect-your-machine-as-a-device.md).

This guide describes how routing follows from commands and bundles. For **scheduled** commands (e.g. `target_worker_id`, `avoid_worker_ids` when creating a schedule), see [Schedules reference: worker targeting](schedules-reference.md#worker-targeting).

**Note:** The execute API (`POST /api/v1/commands/{command_type}/execute`) and `motet command run` do **not** currently accept targeting parameters (e.g. `target_worker_id`) in the request. Where a command runs follows from its component, and a **schedule** can add a worker ID, an avoid list and the like.

---

## Components

Every command belongs to exactly one component (`motet.core.workers.components.component_of`). The component is the routing unit: the set of commands and tools that need the same code and environment to run.

| Component | What is in it | Runs on |
|-----------|---------------|---------|
| `core` | Every core command and tool not listed below: agent turns, model calls, memory, embeddings, workflows, built-in tools | The tenant's Core seat |
| `core.media` | `core.derive_video_visuals`, `core.derive_video_transcript` (they run `ffmpeg`) | The tenant's media seat, built from the `media` image |
| `core.device` | The device tools: `core.device_file_read`, `core.device_file_write`, `core.device_file_edit`, `core.device_file_search`, `core.device_file_grep`, `core.device_clipboard_read`, `core.device_clipboard_write`, `core.device_shell`, `core.device_process_control` | The organization's device broker seat, which runs each call's leaf on the person's device |
| `mcp` | `mcp.<server>.<tool>` calls | The tenant's Core seat |
| `platform` | Seat lifecycle, bundle deploys, provisioning, schedules, the cost report | Platform workers |
| `bundle:<id>` | One hosted bundle's commands, tools and event handlers | That bundle's seat |
| `runtime` | The composition coordinators `core.gather` and `core.map` | Pinned to the worker that called `join` / `apply` |

A worker carries two lists:

- **implements** – the components its image can run, fixed by its image target (`worker`, `media`, `worker-base`, `platform`).
- **serves** – the components it takes unpinned work for, set by its kind: a Core seat serves `core` and `mcp`, a media seat `core.media`, a bundle seat its bundle, a device `core.device`, a platform worker `platform`.

The router sends an **unpinned** command to a worker that serves its component, and a **pinned** command (one that names its worker) to a worker that implements it.

---

## Runtime Commands

A core command does not declare where it runs. Its name places it: the name tables in `motet/core/workers/components.py` list the `runtime`, `core.media`, `platform` and `core.device` members, and any other `core.*` command is `core`. A new core command is `core` by default; one that needs `ffmpeg` or platform authority goes into the matching table.

This sample is runtime code:

```python
from motet.core.workers.components import component_of

component_of("core.agent_turn")                                       # "core"
component_of("core.derive_video_visuals")                             # "core.media"
component_of("core.tool_execution", {"tool_name": "core.device_file_read"})  # "core.device"
component_of("core.tool_execution", {"tool_name": "mcp.github.list_issues"})  # "mcp"
```

### How it works

1. When the command is dispatched, the router computes its component from the command type and data.
2. Of the ready workers, it keeps those that serve the component (or implement it, for a pinned command), then applies the tenant, platform-trust and circuit-breaker filters.
3. Among those workers, a routing strategy (by default, least loaded) picks one.
4. When no worker serves the component for the tenant, the dispatch wakes the seat kind that serves it and retries: a Core seat for `core` and `mcp`, a media seat for `core.media`, the bundle's seats for `bundle:<id>` (one, or as many as the organization chose for a tools bundle that allows more). Platform workers always run.

---

## Tool Developers

A core tool runs where its component says. Register a tool as usual; a tool named `core.*` is `core` unless it acts on a person's device, in which case it is one of the device tools in `motet/core/devices/tools.py` and runs only on the device broker seat. MCP tools are `mcp` and run on the tenant's Core seat, which registers the tenant's installed servers' tools and calls each server in its own seat.

---

## Bundle Developers

Bundles interact with worker targeting in two ways.

### 1. Which workers load the bundle (deploy time)

When you **deploy** a bundle, you can restrict which workers load it using **BundleTargeting**:

- **worker_ids** – Only these worker IDs load the bundle (e.g. `["agent-worker-1"]`).
- **project_ids** / **tenant_ids** – Limit which request context (project/tenant) can see and use the bundle's commands.

### 2. Where bundle commands run (run time)

A bundle's commands, tools and event handlers run in the bundle process on the bundle's own seat, and the router sends every call to it (`bundle:<id>`). So `@motet.command` in a bundle takes no routing arguments; lint and publish refuse routing keywords such as `preferred_pool_type`.

Work that has to run somewhere else goes through a core tool or command, which the router sends by its own component. This command runs on the bundle's seat and runs the test suite on the calling person's device with `core.device_shell`:

```python
# In your bundle's commands/run_suite.py
from typing import Any, Dict

from motet_sdk import BaseCommandData, MotetContext, motet


class RunSuiteData(BaseCommandData):
    """Input for run_suite."""


@motet.command(timeout_seconds=600)
def run_suite(data: RunSuiteData, motet: MotetContext) -> Dict[str, Any]:
    """Run the test suite in the checkout the person shares from their device."""
    result = motet.tools.execute("core.device_shell", {"command": "pytest -q", "cwd": "/Users/me/projects/app",
                                                       "timeout_seconds": 600})
    return {"exit_code": result.get("exit_code")}
```

The bundle's manifest names the tool in its permissions (`tools: ["core.device_shell"]`), and the person needs a connected device that shares that folder and runs programs (`motet device register --share ... --exec`).

---

## Scheduling and Caller-Controlled Targeting

When a user or system **schedules** a command (rather than running it immediately), they can pass targeting options on the schedule:

- **target_worker_id** – Run on this worker.
- **preferred_worker_ids** – Prefer these workers, in order.
- **avoid_worker_ids** – Do not use these workers.
- **worker_affinity** – Affinity key for stable worker selection.

That flow is documented in [Schedules reference: worker targeting](schedules-reference.md#worker-targeting). The execute API and `motet command run` do **not** currently accept these parameters; they only apply when creating or updating schedules.

---

## Routing Strategies (Internal)

Once the router has a set of workers that serve the command's component (and any schedule-level targeting), it uses one of six **routing strategies** to choose one:

- **least_loaded** – Prefer worker with lowest load (default).
- **specific_worker** – The command names a target worker.
- **seat_spread** – The command carries a tenant; the least loaded of that tenant's seats, taken in turn when they tie, so several seats share the work.
- **fastest_response**, **geographic_proximity**, **cost_optimized** – Critical priority, a preferred region, or a cost ceiling on the routing context.

The router picks the strategy from the routing context; the public API does not take a strategy per request. For more detail, see [Worker System & Routing](worker-system-routing.md).

---

## Summary

| Audience | What you do |
|----------|-------------|
| **Runtime command authors** | Nothing on the decorator: the command's name places it in a component, and a new core command is `core`. Media, platform and device commands go in the name tables in `motet/core/workers/components.py`. |
| **Tool developers** | Nothing on registration: `mcp.*` tools are `mcp`, device tools are `core.device`, the rest are `core`. |
| **Bundle developers** | Use **BundleTargeting** (worker_ids, project_ids, tenant_ids) to control which workers load the bundle and who sees it. Its commands run on its own seat; call core tools (e.g. `core.device_shell`) for work elsewhere. |
| **Scheduling** | Use **target_worker_id**, **avoid_worker_ids**, etc. when creating schedules – see [Schedules reference: worker targeting](schedules-reference.md#worker-targeting). |

---

## Related Documentation

- [Schedules reference: worker targeting](schedules-reference.md#worker-targeting) – Schedule-level targeting options.
- [Worker System & Routing](worker-system-routing.md) – Worker architecture and routing overview.
- [Building Your First Command](building-your-first-command.md) – Command development tutorial.
- [Your First Bundle](your-first-bundle.md) – Bundle development tutorial.
