## Package: cost

**Distributed cost tracking**: canonical LLM **`LLMUsage` → USD** math, the spend record, budgeting, and hooks for dashboards or policy.

### Purpose

- **Single calculator**: Normalize provider/model/usage tuples into comparable costs (`CostCalculator`).
- **Persistence & queries**: Every model call becomes a row in the spend record (`audit.model_usage` in Postgres) with whose provider key paid (`key_source`) and what to bill (`billed_usd`); a call with no price has a null cost (unknown, not free). **`cost_tracking_service`** appends it and reads summaries back.
- **Enforcement**: **`budget_enforcer`** applies limits appropriate to tenant or deployment routing.
- **Instrumentation**: **`tracking_hooks`** centralize emit/observe integrations without scattering math.

### Core components

#### `cost_calculator.py` / package exports

**`calculate_cost_canonical`** and friends — **prefer `get_cost_calculator` from `motet.core.cost`** for imports stable across refactors. `usage.prompt_tokens` is the whole prompt (uncached tokens plus cache reads and cache writes); the calculator charges the remainder at the input rate, cache reads at the discounted rate and cache writes at the write rate for their lifetime (`usage.cache_creation_1h_tokens` at the 1-hour rate, the rest at the default rate), and picks the rate card from the whole prompt's length. **`price_call`** prices one call at the tenant's own price for the model (from its provider key) when given, else the catalog's, and returns `None` when the model has neither.

#### `billing.py`

`billed_usd` for one call: 0 on the tenant's own provider key, the cost on the platform's, `None` when unpriced.

#### `pricing.py`

`ModelPricing` (per-1K-token rates, cache-read discount, reasoning rate, and cache-write rates by lifetime: `cache_write_per_1k` for default-lifetime writes, `cache_write_1h_per_1k` for 1-hour writes; Anthropic models carry 1.25x and 2x the input rate) and lookup helpers keyed by provider + model. `prompt_tiers` holds higher rate cards chosen by prompt length (`PricingTier`, e.g. Claude Haiku 5.5 above 100K tokens); `ModelPricing.for_prompt(n)` returns the card for an `n`-token prompt.

```python
from decimal import Decimal
from motet.core.cost import ModelPricing, PricingTier

pricing = ModelPricing(
    input_per_1k=Decimal("0.0001"),
    output_per_1k=Decimal("0.0005"),
    prompt_tiers=(PricingTier(above_prompt_tokens=100_000, input_per_1k=Decimal("0.0005"), output_per_1k=Decimal("0.0025")),),
)
assert pricing.for_prompt(150_000).input_per_1k == Decimal("0.0005")
```

#### `cost_tracking_service.py`

Write and read paths for spend:

- **Write**: `track_model_usage` prices a call (tenant price, catalog price, or none), bills it, and appends one event to the tenant's cost stream (`{tenant}:cost:model_usage:{tenant}`, capped at 100k entries), with the root conversation resolved so child conversations roll up. The platform worker ingests the stream into the record every 30 s.
- **Read**: `get_daily_summary`, `get_daily_summary_by_principal`, `get_people_spend` (each person's cost, calls and tokens over a range of UTC days, for one identity provider's people, one person or everyone, paged by person id, with the totals of everyone matched), `get_usage_summary` (spend split by key source, billed, unpriced calls, tokens and seat time) and `get_cost_events` (newest first, paged with `before`) query the record; `get_seat_usage` returns seat time per day and role, and `get_seat_packages` seat time per package with its largest peak memory and out-of-memory kills. `get_conversation_cost_summary` sums the conversation's rows (with `include_children=True`, every conversation whose root it is) plus its calls still in the stream, each event once.

#### `usage_record.py`

The record's table, row mapping (`row_from_cost_event`), insert (`write_usage_rows`) and queries. `read_connection(tenant_id)` reads one tenant's rows under the audit reader role (row-level security) on the API's read login, or with the platform worker's ingest login.

#### `seat_usage_record.py`

Seat time: `audit.seat_usage`, one row per seat run (one seat serving one tenant from start or claim to stop), keyed by (seat id, run start). The seat registry appends a start and a stop entry, each naming the run's tenant, to the platform's `platform:seats:usage:platform` stream (every tenant's seat runs, a tenant Valkey's included); the platform worker's ingest upserts them onto one row in either order (`row_from_usage_event`, `write_seat_usage`). `close_lost_runs` (the fleet reconcile, every 2 minutes) closes runs whose seat record no longer runs them. `seat_totals` and `seat_days` report seat-hours, committed GiB-hours, wakes and cold wakes, clipped to the window asked; an open run counts to now. Each row names the run's `package` (a bundle seat's or skill workspace's bundle, an MCP server seat's service), and a run that quiesced carries `peak_mib`, `oom_kills` and `quiesce_mib` from the guest's quiesce marker; `seat_packages` sums seat time per package with the largest peak and the kills.

```python
from motet.core.cost.seat_usage_record import seat_days
from motet.core.cost.usage_record import read_connection

with read_connection("acme") as cur:
    rows = seat_days(cur, ["acme"], start, 7)   # per day and role
```

#### `workspace_storage_record.py`

Held workspace storage: `audit.workspace_storage`, byte-seconds per tenant and UTC day. `meter_held_storage` (the platform job `imf.workspaces.storage_meter`, every 5 minutes) sums each tenant's parked kept workspaces' reported bytes and charges the bytes held at its previous sample (`audit.workspace_storage_samples`, under a row lock) for the time since, split at UTC midnight; a gap past an hour is charged for the hour. A tenant whose Valkey sleeps is read without waking it and charged from its last sample's per-workspace bytes (`seat_bytes`) for the workspaces still parked, every pass, so its sleep is billed in full. `storage_gib_days` and `storage_days` read GiB-days over a window and per day.

```python
from motet.core.cost.workspace_storage_record import storage_days

with read_connection("acme") as cur:
    rows = storage_days(cur, ["acme"], start.date(), 7)   # [{"date", "tenant_id", "gib_days"}]
```

#### `budget_record.py`

Budget limits in `catalog.budgets`, projected to `{tenant}:budget:config:{tenant}` for seats at the record's revision. The projection also carries the daily and monthly spend limits of the organization's identity providers (`provider_limit_field`), read from `catalog.identity_providers` in the same snapshot; a provider change moves the same revision. `rebuild_budget_counters` raises a tenant's daily and monthly counters to the record's sums after Valkey lost them (a counter never goes down).

#### Per-turn cost (outside this package)

A turn's cost is **not** read back from Redis. `model_inference` / `model_stream` return the priced `cost_usd` for their own call, and the agentic loop sums those into the turn total (`reasoning/react/loop_results.accumulate_usage`), which `orchestration/turn/complete.extract_turn_cost` reads so `agent_turn` can hand it to `turn_hooks.after_finalize` exports. The spend record is the source for dashboards and reports; the in-turn rollup exists so a completed turn can report its own cost without a query.

#### `budget_enforcer.py`

Checks a tenant's limits before a model call (against the daily and monthly counters seats increment) and writes limits through the budget record. Limits are the organization's daily and monthly totals and one daily and one monthly limit every principal (person or service-account token) meets on its own spend (`person_daily_limit_usd`, `person_monthly_limit_usd`). Each of the organization's identity providers has its own daily and monthly limit on what all the people it signed in spend together (the `by_provider` counters, keyed by the provider id in the principal id); a block on one stops that provider's people only, and 0 or unset is no limit. `check_budget` returns a `BudgetDecision` naming the limit that decided it; `check_budget_before_inference` (`tracking_hooks.py`) raises `BudgetExceededError` with `budget_refusal_message`, which a client receives as the `budget_exceeded` error.

#### `tracking_hooks.py`

Optional integration surface for exporters (for example telemetry pipelines).

### Notes

Import **`CostCalculator`**, **`get_cost_calculator`**, **`ModelPricing`**, etc. from **`motet.core.cost`** (`__init__.py`) unless you are modifying internals.
