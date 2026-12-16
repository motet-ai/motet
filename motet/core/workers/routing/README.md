# Motet - Routing System

The routing system is the core component responsible for intelligently distributing commands across available workers in the distributed AI stack. It implements a sophisticated two-phase approach using filters and strategies to ensure optimal command execution.

## Table of Contents

- [Architecture Overview](#architecture-overview)
- [Routing Pipeline](#routing-pipeline)
- [Filters vs Strategies](#filters-vs-strategies)
- [Available Filters](#available-filters)
- [Available Strategies](#available-strategies)
- [Usage Examples](#usage-examples)
- [Configuration](#configuration)
- [Monitoring & Observability](#monitoring--observability)
- [Performance Considerations](#performance-considerations)
- [Extending the System](#extending-the-system)

## Architecture Overview

The routing system follows a **filter-then-select** pattern that ensures both correctness and optimality:

```mermaid
graph LR
 A[Command] --> B[Filters] --> C[Strategy] --> D[Selected Worker]
```

### Core Components

- **WorkerRouter**: Central routing engine that orchestrates the entire process
- **Filters**: Remove unsuitable workers based on hard constraints
- **Strategies**: Select the optimal worker from remaining candidates
- **RoutingContext**: Contains the command's component (`motet.core.workers.components.component_of`) and routing preferences

## Routing Pipeline

### 1. Command Reception
```python
# Commands arrive with routing context
context = RoutingContext.from_command(command)
```

### 2. Worker Discovery
```python
# Get all available workers
all_workers = await worker_router._get_all_workers
```

### 3. Filtering Phase
```python
# Apply filters in sequence
filtered_workers = await worker_router._apply_filters(all_workers, context)
```

### 4. Strategy Selection
```python
# Determine and apply routing strategy
strategy = worker_router._determine_strategy(context)
selected_worker = strategy.select_worker(filtered_workers, context)
```

### 5. Decision Return
```python
# Return routing decision with metadata
return RoutingDecision(selected_worker=selected_worker,
 strategy_used=strategy_name,
 decision_time_ms=decision_time,
 #... additional metadata)
```

## Filters vs Strategies

| Aspect | Filters | Strategies |
|--------|---------|------------|
| **Purpose** | Remove unsuitable workers | Select best worker from candidates |
| **Operation** | Binary (pass/fail) | Scoring and ranking |
| **Input** | All available workers | Filtered workers only |
| **Output** | Subset of workers | Single selected worker |
| **Timing** | Applied first | Applied after filtering |
| **Examples** | Readiness, Component, Circuit Breaker | Least Loaded, Tenant Affinity, Specific Worker |

### Filter-Strategy Relationship

```mermaid
flowchart TD
 A["Available workers: W1, W2, W3, W4, W5"] -->|ReadinessFilter: W4 not ready| B["W1, W2, W3, W5"]
 B -->|ComponentFilter: W2 does not serve the component| C["W1, W3, W5"]
 C -->|CircuitBreakerFilter: W5 breaker open| D["W1, W3"]
 D -->|least_loaded: load 0.3 vs 0.7| E["W1"]
```

## Available Filters

### Core Filters

#### ReadinessFilter
- **Purpose**: Ensures commands only route to ready workers
- **Criteria**: Worker state = 'ready' AND warmup_completed = true
- **Location**: `filters/readiness.py`
- **A leaving seat's own children**: when no worker passes the filters and the command is not pinned, a Firecracker worker seat that is leaving (`terminating`) is offered the command if it was routed from that seat's own process and its row passes every other filter (`WorkerRouter._own_leaving_seat`). The seat keeps reading its stream until its own commands finish, so a child of a command it runs does not wait on a wake while the seat leaves.

#### ComponentFilter
- **Purpose**: Sends a command only to a worker that can and should run its code
- **Criteria**: An unpinned command keeps the workers whose `serves` list holds its component; a pinned command (`require_specific_worker` with a `target_worker_id`) keeps the workers whose `implements` list holds it. `implements` comes from the worker's image target, `serves` from its kind (`motet.core.workers.components`)
- **Location**: `filters/component.py`

#### CircuitBreakerFilter
- **Purpose**: Excludes workers with open circuit breakers
- **Criteria**: Circuit state ≠ 'OPEN'
- **Features**: Half-open traffic limiting, Prometheus metrics
- **Location**: `filters/circuit_breaker.py`

### Specialized Filters

#### LoadFilter
- **Purpose**: Removes overloaded workers
- **Criteria**: current_load ≤ max_load_threshold
- **Location**: `filters/load.py`

#### TenantDomainFilter
- **Purpose**: Tenant compute domain isolation (a tenant's commands reach only its workers)
- **Location**: `filters/tenant.py`

#### GeographicFilter
- **Purpose**: Handles region preferences and data locality
- **Criteria**: Prefers workers in specified regions
- **Location**: `filters/geographic.py`

#### CompositeFilter
- **Purpose**: Applies multiple filters in sequence
- **Usage**: Combines standard filtering operations
- **Location**: `filters/composite.py`

## Available Strategies

`STRATEGY_REGISTRY` in `strategies/__init__.py` holds six strategies. The
router picks one per command from the routing context, in this order:

| Key | Class | Selected when | Behavior |
|-----|-------|---------------|----------|
| `specific_worker` | `SpecificWorkerStrategy` (`strategies/specific.py`) | The command names a target worker or requires a specific worker | Routes to that worker if it is in the filtered set and ready |
| `seat_spread` | `SeatSpreadStrategy` (`strategies/spread.py`) | The command carries a tenant id (or names a bundle's component) | Least `current_load` among the tenant's seats that passed the filters; seats tied at the lowest load taken in turn per tenant and component |
| `fastest_response` | `FastestResponseStrategy` (`strategies/performance.py`) | Priority is `CRITICAL` | Lowest estimated response time, estimated from `current_load` |
| `geographic_proximity` | `GeographicProximityStrategy` (`strategies/geographic.py`) | The context names a preferred region | Least loaded worker in that region, else least loaded overall |
| `cost_optimized` | `CostOptimizedStrategy` (`strategies/cost.py`) | The context sets a max cost | Lowest `cost_per_hour` |
| `least_loaded` | `LeastLoadedStrategy` (`strategies/load_based.py`) | Otherwise (the default) | Lowest `current_load` |

When a strategy other than the default selects no worker and the command is
not pinned, the router tries `least_loaded` on the same filtered set.

## Usage Examples

### Basic Routing

```python
from motet.core.workers.routing import WorkerRouter

# Initialize router
router = WorkerRouter

# Route a command
decision = await router.route_command(command)

if decision.selected_worker:
 print(f"Selected worker: {decision.selected_worker['worker_id']}")
 print(f"Strategy used: {decision.strategy_used}")
 print(f"Decision time: {decision.decision_time_ms}ms")
else:
 print(f"Routing failed: {decision.error_message}")
```

### Complete Example: Multi-Tenant AI Command Routing

```python
import asyncio
from motet.core.workers.routing import WorkerRouter
from motet.core.commands.distributed import DistributedCommand

async def route_ai_command:
 # Initialize router with custom configuration
 router = WorkerRouter(readiness_service=get_readiness_service(),
 default_strategy="least_loaded")

 # Create a command with tenant context; its component (core) comes from its type
 command = DistributedCommand(command_id="ai-inference-123",
 tenant_id="enterprise-customer-a",
 priority=8, # High priority
 timeout_seconds=120)

 # Route the command
 decision = await router.route_command(command)

 if decision.selected_worker:
 worker = decision.selected_worker
 print(f"✅ Command routed successfully!")
 print(f" Worker: {worker['worker_id']}")
 print(f" Strategy: {decision.strategy_used}")
 print(f" Decision time: {decision.decision_time_ms:.2f}ms")
 print(f" Available workers: {decision.available_workers}")
 print(f" Filtered workers: {decision.filtered_workers}")
 print(f" Selection reason: {decision.selection_reason}")

 # Check worker metadata
 if worker.get('load_check_passed'):
 print(f" ✅ Load headroom: {worker.get('load_headroom', 0):.2f}")

 else:
 print(f"❌ Routing failed: {decision.error_message}")
 print(f" Available workers: {decision.available_workers}")
 print(f" Filtered workers: {decision.filtered_workers}")

# Run the example
asyncio.run(route_ai_command)
```

### Advanced: Custom Filter and Strategy

```python
from motet.core.workers.routing import WorkerRouter
from motet.core.workers.routing.filters import CompositeFilter, LoadFilter
from motet.core.workers.routing.strategies import get_strategy

async def advanced_routing_example:
 # Create custom composite filter
 custom_filter = CompositeFilter([
 LoadFilter(max_load_threshold=0.7), # More conservative load threshold
 # Add other custom filters here
 ])

 # Get a strategy instance by key
 strategy = get_strategy("fastest_response")

 # Initialize router
 router = WorkerRouter

 # Override default filter (if needed)
 # router.custom_filter = custom_filter

 # Route with custom strategy
 decision = await router.route_command(command,
 strategy_override="fastest_response")

 return decision
```

### Custom Strategy Override

```python
# Force specific strategy
decision = await router.route_command(command,
 strategy_override="least_loaded")
```

### Specific Worker Targeting

```python
# Route to specific worker
decision = await router.route_command(command,
 target_worker_id="worker-123")
```

### Tenant-Aware Routing

```python
# Command with tenant context
command.tenant_id = "tenant-abc"

decision = await router.route_command(command)
# Uses seat_spread: the tenant's seats share its work
```

## Configuration

### WorkerRouter Configuration

```python
router = WorkerRouter(readiness_service=get_readiness_service(),
 default_strategy="least_loaded")
```

### Filter Configuration

```python
# Custom circuit breaker filter
circuit_breaker_filter = CircuitBreakerFilter(default_failure_threshold=5,
 default_reset_timeout_seconds=180.0,
 half_open_traffic_limit=0.2)

# Custom load filter
load_filter = LoadFilter(max_load_threshold=0.8)
```

## Monitoring & Observability

### Routing Statistics

```python
stats = router.get_routing_stats
print(f"Total requests: {stats['total_requests']}")
print(f"Success rate: {stats['successful_routes'] / stats['total_requests'] * 100:.1f}%")
print(f"Average decision time: {stats['avg_decision_time_ms']:.2f}ms")
```

### Circuit Breaker Metrics

```python
cb_stats = router.circuit_breaker_filter.get_circuit_breaker_stats
print(f"Workers with open circuit breakers: {cb_stats['open_workers']}")
print(f"Cache size: {cb_stats['cache_size']}")
```

### Prometheus Metrics

The system exposes Prometheus metrics for monitoring:

- `motet_circuit_breaker_workers_by_state` - Circuit breaker states
- `motet_circuit_breaker_filtered_workers_total` - Filtered workers count

## Performance Considerations

### Worker lists

Each route reads the workers of the command's scope through
`readiness_service.routing_workers(tenant_id)`: the published roster groups
for the command's tenant, the platform and the shared (tenantless) pool.
The reader checks each group's version on every route (one MGET) and
re-reads a group only when its version moved or its copy is older than
`MOTET_ROSTER_MAX_AGE_SECONDS` (5, for load figures). A roster change is
visible to the next route once the platform republishes: at once on a
fleet process's roster write or a seat wake or park, and every 5 s
otherwise. A command pinned to a worker outside its scope (a blank seat's
claim) reads that worker's row directly. A seat reads only its tenant's
and the platform's groups.

### Caching

- **Strategy instances** are cached to avoid recreation overhead
- **Roster groups** are re-read when their version moves (see Worker lists)
- **Circuit breaker states** are cached for 10 seconds

### Filtering Order

Filters are applied in order of selectivity:
1. **ReadinessFilter** - Removes non-ready workers (usually few)
2. **ComponentFilter** - Removes workers that do not serve the command's component (moderate)
3. **CircuitBreakerFilter** - Removes workers with open breakers (usually few)

### Strategy Selection

- **Automatic selection** based on context (tenant, region, etc.)
- **Fallback strategy** if primary strategy fails
- **Strategy caching** to avoid instantiation overhead

## Extending the System

### Adding a New Filter

1. Create filter class in `filters/` directory:

```python
# filters/custom_filter.py
from.base import WorkerFilter

class CustomFilter(WorkerFilter):
 async def filter_workers(self, workers, context):
 # Filter logic here
 return filtered_workers
```

2. Add to `filters/__init__.py`:

```python
from.custom_filter import CustomFilter
__all__.append('CustomFilter')
```

3. Integrate into WorkerRouter:

```python
# In worker_router.py
from.filters.custom_filter import CustomFilter

class WorkerRouter:
 def __init__(self):
 self.custom_filter = CustomFilter

 async def _apply_filters(self, workers, context):
 # Apply custom filter
 filtered = await self.custom_filter.filter_workers(workers, context)
 return filtered
```

### Adding a New Strategy

1. Create strategy class in `strategies/` directory:

```python
# strategies/custom_strategy.py
from.base import RoutingStrategy

class CustomStrategy(RoutingStrategy):
 def select_worker(self, workers, context):
 # Selection logic here
 return selected_worker

 def get_strategy_name(self):
 return "custom"
```

2. Add to strategy registry:

```python
# In strategies/__init__.py
STRATEGY_REGISTRY['custom'] = CustomStrategy
```

3. Use in routing:

```python
decision = await router.route_command(command, strategy_override="custom")
```

## Architecture Diagrams

### High-Level Routing Flow

```mermaid
graph LR
 A[Command] --> B[WorkerRouter]
 B --> C[Filters]
 C --> D[Strategies]
 D --> E[Selected Worker]

 style A fill:#e1f5fe
 style B fill:#f3e5f5
 style C fill:#fff3e0
 style D fill:#e8f5e8
 style E fill:#fce4ec
```

### Complete Routing Flow with Data

```mermaid
sequenceDiagram
 participant C as Command
 participant WR as WorkerRouter
 participant W as Workers
 participant F as Filters
 participant S as Strategy
 participant R as Result

 C->>WR: route_command(command)
 WR->>W: get_all_workers
 W-->>WR: [W1, W2, W3, W4, W5]

 WR->>F: apply_filters(workers)
 F->>F: ReadinessFilter: [W1, W2, W3, W5]
 F->>F: ComponentFilter: [W1, W3, W5]
 F->>F: CircuitBreakerFilter: [W1, W3]
 F-->>WR: filtered_workers: [W1, W3]

 WR->>S: select_worker(filtered_workers)
 S->>S: score and rank workers
 S-->>WR: selected_worker: W1

 WR->>R: RoutingDecision(worker=W1, strategy="least_loaded")
 R-->>C: routing_result
```

### Detailed Routing Pipeline

```mermaid
flowchart TD
 A[Command Arrives] --> B[WorkerRouter]
 B --> C[1. Command Reception<br/>• Parse routing context<br/>• Extract requirements]
 C --> D[2. Worker Discovery<br/>• Get all available workers<br/>• Collect worker metadata]
 D --> E[3. Filtering Phase]

 E --> F[ReadinessFilter<br/>• Remove non-ready workers<br/>• Check warmup status]
 F --> G[ComponentFilter<br/>• Keep workers that serve the component<br/>• Implements, when pinned]
 G --> H[CircuitBreakerFilter<br/>• Remove workers with open breakers<br/>• Apply half-open traffic limiting]

 H --> I[4. Strategy Selection<br/>• Determine strategy from context<br/>• Score/rank remaining workers<br/>• Select optimal worker]
 I --> J[5. Decision Return<br/>• Return RoutingDecision<br/>• Include metadata and timing<br/>• Update statistics]

 style A fill:#e1f5fe
 style B fill:#f3e5f5
 style C fill:#fff3e0
 style D fill:#fff3e0
 style E fill:#fff3e0
 style F fill:#ffebee
 style G fill:#ffebee
 style H fill:#ffebee
 style I fill:#e8f5e8
 style J fill:#fce4ec
```

### Filter Pipeline

```mermaid
flowchart LR
 A[All Workers<br/>W1, W2, W3, W4, W5] --> B[ReadinessFilter<br/>Remove non-ready workers]
 B --> C[Ready Workers<br/>W1, W2, W3, W5]
 C --> D[ComponentFilter<br/>Remove workers that do not serve the component]
 D --> E[Serving Workers<br/>W1, W3, W5]
 E --> F[CircuitBreakerFilter<br/>Remove workers with open breakers]
 F --> G[Available Workers<br/>W1, W3]

 style A fill:#e1f5fe
 style B fill:#ffebee
 style C fill:#e8f5e8
 style D fill:#ffebee
 style E fill:#e8f5e8
 style F fill:#ffebee
 style G fill:#c8e6c9
```

### Strategy Selection Logic

```mermaid
flowchart TD
 A[Routing Context] --> B{Target worker?}
 B -->|Yes| C[specific_worker]
 B -->|No| D{Tenant id?}
 D -->|Yes| E[seat_spread]
 D -->|No| F{CRITICAL priority?}
 F -->|Yes| G[fastest_response]
 F -->|No| H{Preferred region?}
 H -->|Yes| I[geographic_proximity]
 H -->|No| J{Max cost?}
 J -->|Yes| K[cost_optimized]
 J -->|No| L[least_loaded<br/>default]
```

### Component Relationships

```mermaid
graph TB
 WR[WorkerRouter] --> F[Filters]
 WR --> S[Strategies]
 WR --> WC[WorkerCommunicator]

 F --> RF[ReadinessFilter]
 F --> CF[ComponentFilter]
 F --> CBF[CircuitBreakerFilter]
 F --> LF[LoadFilter]
 F --> TF[TenantDomainFilter]
 F --> GF[GeographicFilter]

 S --> LB[Load-Based<br/>least_loaded]
 S --> P[Performance<br/>fastest_response]
 S --> G[Geographic<br/>geographic_proximity]
 S --> CO[Cost<br/>cost_optimized]
 S --> T[Spread<br/>seat_spread]
 S --> SP[Specific<br/>specific_worker]

 style WR fill:#f3e5f5
 style F fill:#fff3e0
 style S fill:#e8f5e8
 style WC fill:#e1f5fe
```

## Best Practices

### Filter Design
- Keep filters focused on single responsibilities
- Use async for I/O operations (Redis, database calls)
- Include proper error handling and logging
- Add Prometheus metrics for observability

### Strategy Design
- Implement both `select_worker` and `score_workers` methods
- Provide clear selection reasoning in metadata
- Handle edge cases (empty worker lists, etc.)
- Consider performance implications of scoring algorithms

### Integration
- Use the standard filter pipeline when possible
- Leverage automatic strategy selection
- Monitor routing statistics and adjust as needed
- Test with various worker configurations

## Troubleshooting

### Common Issues

**No workers available after filtering:**
- Check worker readiness states
- Verify a worker of the tenant serves the command's component (the error names it)
- Check circuit breaker states
- Review filter configurations

**Strategy selection failures:**
- Verify strategy is registered
- Check strategy-specific requirements
- Review fallback strategy configuration

**Performance issues:**
- Monitor decision times
- Check filter efficiency
- Review caching configurations
- Consider worker pool size

### Debugging

Enable debug logging:

```python
import logging
logging.getLogger('motet.core.workers.routing').setLevel(logging.DEBUG)
```

Check routing statistics:

```python
stats = router.get_routing_stats
print(f"Strategy usage: {stats['strategy_usage']}")
print(f"Tenant usage: {stats['tenant_usage']}")
```

---

For more information, see the [main documentation](../../../../docs/).
