"""
Motet - Global Test Configuration

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Pytest configuration shared by every suite: marker registration, per-marker
    timeouts, and the fixtures that skip a test when the infrastructure it
    needs (Redis, the vault, external services) is not available. Gives each
    test process its own Valkey database, so the unit suite runs in parallel
    with pytest-xdist (``pytest tests/unit/ -n auto``).

Dependencies:
    - pytest / pytest_asyncio: markers, fixtures and async test support
    - structlog: logger caching off for the session
    - httpx: reachability probes for external services
    - fcntl: the per-database lock a test process holds on its Valkey database

Usage:
    Loaded by pytest automatically; mark a test with a registered marker,
    e.g. ``@pytest.mark.requires_redis``.

Notes:
    - structlog never caches loggers under pytest (``cache_logger_on_first_use``
      is forced off), so ``capture_logs`` sees every logger whatever ran first
    - Markers that gate a live suite (``live_llm``, ``docs_live``,
      ``requires_kvm``) are registered here; each suite skips itself unless its
      environment variable is set.
    - MCP children start as host subprocesses for the whole session
      (``mcp_children_as_host_subprocesses``); everywhere else they run in
      MCP server seats, and seat tests switch the hook back off.
    - Valkey databases (``localhost:6379`` by default): a single-process run
      uses 15 and 2; xdist worker ``gwN`` uses one of 3-14 for every Valkey
      URL, so ``-n`` is capped at 12; ``-n auto`` runs at most 8. 0 and 1
      are the dev stack's and never used. Each process holds an flock on
      ``<tmp>/motet-unit-valkey/<host>-<port>-db<N>.lock``; a held database
      sends a process to the next free one, so two runs at once never share
      keys. The comment above ``_assign_valkey_dbs`` says why databases.
"""
import sys
import os
import pytest
import pytest_asyncio
import asyncio
from pathlib import Path
import httpx

# Add the project root to Python path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))
# And this tree's SDK, ahead of an editable install that may point at another
# checkout of the repo (a worktree's tests would otherwise import that SDK).
sys.path.insert(0, str(project_root / "motet-sdk" / "src"))

# Loggers are never cached in tests. Importing the HTTP app runs setup_logging,
# which turns on structlog's cache_logger_on_first_use; a logger first used
# after that keeps the processors of that moment, so a later
# structlog.testing.capture_logs never sees its events and a log assertion
# passes or fails by test order.
import structlog

_structlog_configure = structlog.configure


def _configure_without_logger_cache(*args, **kwargs):
    kwargs["cache_logger_on_first_use"] = False
    return _structlog_configure(*args, **kwargs)


structlog.configure = _configure_without_logger_cache

# Test environment configuration
os.environ.setdefault("MOTET_TEST_MODE", "true")
os.environ.setdefault("MOTET_LOG_LEVEL", "INFO")
# Default API key for test_client so e2e/UI tests pass when app requires auth
os.environ.setdefault("MOTET_API_KEY", "test-api-key")
# Allow principal headers in tests so test_client can authenticate without JWT/Keycloak
os.environ.setdefault("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
# Tests run as a developer stack with debug mode on (debug endpoints exist only there)
os.environ.setdefault("MOTET_STACK_KIND", "developer")
os.environ.setdefault("MOTET_DEBUG_MODE", "true")
# Disable file-based tracing to avoid slow glob on large trace directories
os.environ.setdefault("MOTET_TRACE_ENABLED", "false")

# The seal on tenant Valkey passwords in the map, which a stack's renders and the map need.
os.environ.setdefault("MOTET_TENANT_VALKEY_SEAL_KEY", "test-tenant-valkey-seal-key")
# The command audit record is on by default in the runtime; unit tests keep
# dispatch hermetic (tests of the audit record turn it on themselves).
os.environ.setdefault("MOTET_AUDIT_ENABLED", "false")

# ---------------------------------------------------------------- Valkey databases
# Unit tests that touch a real Valkey use the one on localhost:6379 (Matt's Mac: the motet_dev stack's, whose
# platform data is in databases 0 and 1; CI: the unit job's service). Each test process gets databases of its
# own, so neither the dev stack nor another test process sees its keys (a tenant KEK sealed under an ephemeral
# master key, left in the stack's database, is one no later reader can decrypt). Every test tenant lives on the
# tenant test instance (the map names none of them), which is the same database here: one instance, no router.
#
# - A single-process run uses 15 (MOTET_REDIS_URL and the tenant test instance) and 2 (the invoker), as it
#   always has, so older checkouts that pin those numbers still match.
# - An xdist worker (PYTEST_XDIST_WORKER=gwN) uses one database of 3-14 for all three URLs, as a deployed stack
#   shares one database between the platform and the invoker. Twelve databases cap a run at twelve workers;
#   the controller refuses more (pytest_configure). ``-n auto`` runs at most 8 (pytest_xdist_auto_num_workers):
#   on an 18-core Mac the full suite took 131 s at 8 workers, 139 s at 6 and 149 s at 12 (every worker
#   collects the whole suite), against 420 s single-process; 8 also leaves databases and CPU for a second run.
# - Each process holds an flock on ``<tmp>/motet-unit-valkey/<host>-<port>-db<N>.lock`` for its life. A worker
#   whose own database is held by another run on this machine takes the next free one; a single-process run
#   whose 15 is held takes one of 3-14. So two runs at once (a gate and a session's suite) do not share keys,
#   and a run that finds none free stops with the holders' pids. The lock dies with the process.
#
# Why databases, not a key prefix or a throwaway server: the runtime builds its Valkey keys in hundreds of places
# with no common prefix hook, and neither valkey-server nor redis-server is installed on this Mac or the CI runner
# (both use a container), so a per-run server would be a new system dependency. Valkey's default 16 databases
# are enough for twelve workers next to the dev stack's two.
# URLs set in the environment (the Docker test stack's) are kept by a single-process run; under xdist each
# worker moves them to its own database number on the same server.
_VALKEY_URL_VARS = ("MOTET_REDIS_URL", "MOTET_TENANT_VALKEY_TEST_INSTANCE", "MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL")
_VALKEY_DEFAULT = "redis://localhost:6379/15"
_SOLO_DBS = (15, 2)  # MOTET_REDIS_URL and the tenant test instance; the invoker
_WORKER_DBS = tuple(range(3, 15))
_AUTO_WORKERS = 8  # -n auto: the fastest count measured (see above)
_VALKEY_LOCKS: list = []  # open lock fds, held for the life of the process
_VALKEY_DEFAULTED: list = []  # the URL variables this module set (the xdist controller unsets them)


def _url_with_db(url: str, db: int) -> str:
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{db}", parts.query, parts.fragment))


def _valkey_lock_dir() -> Path:
    import tempfile

    path = Path(tempfile.gettempdir()) / "motet-unit-valkey"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _claim_valkey_db(url: str, candidates) -> "int | None":
    """Lock the first free database of ``candidates`` on ``url``'s server; None when every one is held."""
    import fcntl
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    server = f"{parts.hostname or 'localhost'}-{parts.port or 6379}"
    for db in candidates:
        fd = os.open(_valkey_lock_dir() / f"{server}-db{db}.lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            continue
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()} {os.getcwd()}\n".encode())
        _VALKEY_LOCKS.append(fd)
        return db
    return None


def _valkey_holders(url: str, candidates) -> str:
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    server = f"{parts.hostname or 'localhost'}-{parts.port or 6379}"
    holders = []
    for db in candidates:
        try:
            text = (_valkey_lock_dir() / f"{server}-db{db}.lock").read_text().strip()
        except OSError:
            continue
        if text:
            holders.append(f"db {db}: pid {text}")
    return "; ".join(holders) or "none recorded"


def _assign_valkey_dbs() -> None:
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    explicit = {name: os.environ[name] for name in _VALKEY_URL_VARS if os.environ.get(name)}
    base = explicit.get("MOTET_REDIS_URL", _VALKEY_DEFAULT)
    if worker:
        index = int(worker[2:]) if worker[2:].isdigit() else 0
        count = len(_WORKER_DBS)
        order = [_WORKER_DBS[(index + step) % count] for step in range(count)]
        db = _claim_valkey_db(base, order)
        if db is None:
            raise RuntimeError(
                f"xdist worker {worker}: every unit-test Valkey database (3-14) on {base.split('/')[2]} is held "
                f"by another test run on this machine ({_valkey_holders(base, _WORKER_DBS)}). "
                "Wait for it to finish, or run with fewer workers."
            )
        for name in _VALKEY_URL_VARS:
            os.environ[name] = _url_with_db(explicit.get(name, base), db)
        return
    _VALKEY_DEFAULTED.extend(name for name in _VALKEY_URL_VARS if name not in explicit)
    if "MOTET_REDIS_URL" in explicit:  # a stack that names its own Valkey (the Docker test stack)
        os.environ.setdefault("MOTET_TENANT_VALKEY_TEST_INSTANCE", base)
        os.environ.setdefault("MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL", _url_with_db(_VALKEY_DEFAULT, _SOLO_DBS[1]))
        return
    if _claim_valkey_db(base, (_SOLO_DBS[0],)) is not None:
        main, invoker = _SOLO_DBS
    else:  # another single-process run holds 15: take a worker database for all three
        main = _claim_valkey_db(base, _WORKER_DBS)
        if main is None:
            raise RuntimeError(
                f"every unit-test Valkey database (15, 3-14) on {base.split('/')[2]} is held by another test "
                f"run on this machine ({_valkey_holders(base, (15,) + _WORKER_DBS)}). Wait for it to finish."
            )
        invoker = main
    os.environ.setdefault("MOTET_REDIS_URL", _url_with_db(base, main))
    os.environ.setdefault("MOTET_TENANT_VALKEY_TEST_INSTANCE", _url_with_db(base, main))
    os.environ.setdefault("MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL", _url_with_db(base, invoker))


_assign_valkey_dbs()


def _release_valkey_dbs() -> None:
    """The xdist controller runs no tests: give back its databases and unset the URLs it defaulted.

    Workers inherit the controller's environment, so a URL it defaulted would reach them as if a stack had set it.
    """
    while _VALKEY_LOCKS:
        os.close(_VALKEY_LOCKS.pop())
    for name in _VALKEY_DEFAULTED:
        os.environ.pop(name, None)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_auto_num_workers(config):
    """``-n auto``: one worker per CPU, at most ``_AUTO_WORKERS`` (PYTEST_XDIST_AUTO_NUM_WORKERS overrides, up to 12)."""
    wanted = os.environ.get("PYTEST_XDIST_AUTO_NUM_WORKERS", "").strip()
    count = int(wanted) if wanted.isdigit() else min(os.cpu_count() or 1, _AUTO_WORKERS)
    return max(1, min(count, len(_WORKER_DBS)))


# Test timeouts (aggressive to prevent hanging)
# Default: 30 seconds per test
# Integration: 60 seconds (for tests that create app, connect to services)
# Performance: 120 seconds (for slow benchmarks)
TEST_TIMEOUT = int(os.environ.get("TEST_TIMEOUT", "30"))
INTEGRATION_TEST_TIMEOUT = int(os.environ.get("INTEGRATION_TEST_TIMEOUT", "60"))
PERFORMANCE_TEST_TIMEOUT = int(os.environ.get("PERFORMANCE_TEST_TIMEOUT", "120"))


def pytest_configure(config):
    """Configure pytest with custom markers and settings."""
    workers = getattr(config.option, "numprocesses", None)
    if not hasattr(config, "workerinput") and workers and getattr(config.option, "dist", "no") != "no":
        if int(workers) > len(_WORKER_DBS):
            raise pytest.UsageError(
                f"-n {workers}: each xdist worker of the unit suite gets its own Valkey database (3-14 of "
                f"localhost:6379; 0-1 are the dev stack's, 2 and 15 a single-process run's), so at most "
                f"{len(_WORKER_DBS)} workers fit. Use -n {len(_WORKER_DBS)} or fewer, or -n auto."
            )
        _release_valkey_dbs()
    # Register custom markers
    config.addinivalue_line("markers", "unit: Unit tests for individual components")
    config.addinivalue_line("markers", "integration: Integration tests for component interactions")
    config.addinivalue_line("markers", "performance: Performance and benchmark tests")
    config.addinivalue_line("markers", "e2e: End-to-end user scenario tests")
    config.addinivalue_line("markers", "distributed: Tests requiring distributed system")
    config.addinivalue_line("markers", "mcp: Tests related to MCP server integration")
    config.addinivalue_line("markers", "slow: Slow-running tests (> 10 seconds)")
    config.addinivalue_line("markers", "requires_redis: Tests requiring Redis connection")
    config.addinivalue_line("markers", "requires_external: Tests requiring external services")
    config.addinivalue_line("markers", "stress: Stress tests with high resource usage")
    config.addinivalue_line("markers", "requires_vault: Tests requiring Vault/encryption infrastructure")
    config.addinivalue_line(
        "markers",
        "requires_kvm: Live Firecracker host-agent tests gated by MOTET_FC_AGENT_URL (KVM host)",
    )
    config.addinivalue_line(
        "markers",
        "live_llm: Live provider API adapter matrix gated by MOTET_LIVE_ADAPTER_MATRIX=1",
    )
    config.addinivalue_line(
        "markers",
        "docs_live: Onboarding doc samples run against a live stack, gated by MOTET_DOCS_LIVE=1",
    )


# Test files whose tests bind the product's fixed egress port (127.0.0.1:18080) on this
# machine's loopback: a plain-launcher bundle process, a workspace forwarder behind a stub
# bubblewrap. In a seat each has its own network namespace; here two xdist workers (or two
# runs) would meet on the port ("Address already in use"), so each such test holds one
# machine-wide lock while it runs.
HOST_EGRESS_PORT_FILES = frozenset({
    "tests/unit/sdk/test_local_runtime.py",
    "tests/unit/sdk/test_typescript_dev_loop.py",
    "tests/unit/sdk/test_typescript_sdk.py",
    "tests/unit/bundles/process/test_bundle_egress.py",
    "tests/unit/seat/test_workspace_egress.py",
})


@pytest.fixture
def host_egress_port():
    """Hold the machine-wide lock on the fixed egress port for one test."""
    import fcntl
    import tempfile
    from pathlib import Path

    with open(Path(tempfile.gettempdir()) / "motet-unit-egress-port.lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def pytest_collection_modifyitems(config, items):
    """Modify test collection to add automatic markers and timeouts."""
    for item in items:
        fixtures = getattr(item, "fixturenames", None)
        if (fixtures is not None and "host_egress_port" not in fixtures
                and item.nodeid.split("::", 1)[0] in HOST_EGRESS_PORT_FILES):
            fixtures.append("host_egress_port")
        # Add timeout based on markers
        if (
            item.get_closest_marker("performance")
            or item.get_closest_marker("slow")
            or item.get_closest_marker("live_llm")
        ):
            item.add_marker(pytest.mark.timeout(PERFORMANCE_TEST_TIMEOUT))
        elif item.get_closest_marker("integration"):
            item.add_marker(pytest.mark.timeout(INTEGRATION_TEST_TIMEOUT))
        else:
            item.add_marker(pytest.mark.timeout(TEST_TIMEOUT))
        
        # Add asyncio marker to async tests
        if asyncio.iscoroutinefunction(item.function):
            item.add_marker(pytest.mark.asyncio)


def pytest_runtest_setup(item):
    """Setup for each test run."""
    # Skip tests based on markers and environment
    if item.get_closest_marker("requires_redis"):
        # Check if Redis is available
        try:
            import redis
            r = redis.Redis.from_url(os.environ.get("MOTET_REDIS_URL", "redis://localhost:6379/0"))
            r.ping()
        except Exception:
            pytest.skip("Redis not available - install Redis and start server")
    
    if item.get_closest_marker("requires_vault"):
        # Full round-trip: store → retrieve → verify → delete
        try:
            os.environ.setdefault("MOTET_VAULT_MASTER_KEY", "test-vault-master-key")
            from motet.core.security.vault_service import (
                DistributedVaultService, CredentialType, CredentialScope, CredentialAccessRequest,
            )
            svc = DistributedVaultService()
            ok = svc.store_credential(
                credential_id="_vault_check",
                credential_data={"_check": True},
                credential_type=CredentialType.CUSTOM,
                scope=CredentialScope.PRINCIPAL,
                principal_id="_vault_check",
            )
            if not ok:
                pytest.skip("Vault store_credential returned False")
            req = CredentialAccessRequest(
                principal_id="_vault_check",
                credential_key="_vault_check",
            )
            resp = svc.retrieve_credential(req)
            try:
                svc.delete_credential("_vault_check", "_vault_check")
            except Exception:
                pass
            if not resp.success or resp.credential_data != {"_check": True}:
                pytest.skip("Vault round-trip (store/retrieve) failed")
        except pytest.skip.Exception:
            raise
        except Exception:
            pytest.skip("Vault/encryption infrastructure not available")
    
    if item.get_closest_marker("distributed"):
        # Two Lane-C shapes share the marker:
        # 1) Full HTTP stack e2e — needs MOTET_DISTRIBUTED_STACK_HTTP_URL
        # 2) ASGI + real Taskiq workers (e.g. openai_compat_distributed) — needs
        #    ready workers only; the distributed_stack fixture still gates (1).
        distributed_http = os.environ.get("MOTET_DISTRIBUTED_STACK_HTTP_URL", "").strip()
        if not distributed_http:
            try:
                from motet.core.distributed.worker_readiness import WorkerReadinessService

                ready = WorkerReadinessService().get_ready_workers()
            except Exception:
                ready = []
            if not ready:
                pytest.skip(
                    "Distributed stack not available (set MOTET_DISTRIBUTED_STACK_HTTP_URL "
                    "or start workers with "
                    "`docker compose -f docker-compose.test.yml --profile workers up -d worker-1`)"
                )

    if item.get_closest_marker("requires_external"):
        external_services_available = os.environ.get("EXTERNAL_SERVICES_AVAILABLE", "false").lower() == "true"
        if not external_services_available:
            pytest.skip("External services not available - start with docker-compose up")


def pytest_runtest_logstart(nodeid, location):
    """Log test start."""
    try:
        print(f"START {nodeid}", flush=True)
    except Exception:
        pass


def pytest_runtest_logreport(report):
    """Log test completion."""
    try:
        if getattr(report, "when", "") == "call":
            print(f"DONE {report.nodeid} [{report.outcome}]", flush=True)
    except Exception:
        pass


@pytest.fixture(scope="session", autouse=True)
def setup_test_environment():
    """Setup test environment for the entire test session."""
    print("Setting up test environment...")
    
    # Ensure test directories exist
    test_dirs = ["logs", "traces", "tmp"]
    for dir_name in test_dirs:
        dir_path = project_root / dir_name
        dir_path.mkdir(exist_ok=True)
    
    yield
    
    print("Cleaning up test environment...")
    # Cleanup can be added here if needed


@pytest.fixture(scope="session", autouse=True)
def records_for_session():
    """The platform records for tests outside ``tests/unit``.

    With ``MOTET_VAULT_DATABASE_URL`` (the Docker test stack) the platform
    schema is brought to head once and every record uses Postgres; without
    it, in-memory records (``tests/fixtures/record_families.py``) serve the
    session. Unit tests replace them per test.
    """
    from tests.fixtures.record_families import memory_records

    dsn = os.environ.get("MOTET_VAULT_DATABASE_URL", "").strip()
    if dsn:
        from motet.core.audit.migrate import upgrade

        upgrade(dsn, retries=3, retry_delay=2.0)
        yield
        return
    with memory_records():
        yield


@pytest.fixture
def performance_tracker():
    """Named wall-clock timers for the performance and e2e suites (milliseconds)."""
    import time

    class _Tracker:
        def __init__(self) -> None:
            self._starts: dict = {}
            self._ends: dict = {}

        def start_timer(self, name: str) -> None:
            self._starts[name] = time.perf_counter()

        def end_timer(self, name: str) -> None:
            self._ends[name] = time.perf_counter()

        def get_duration(self, name: str) -> float:
            end = self._ends.get(name, time.perf_counter())
            return (end - self._starts.get(name, end)) * 1000.0

    return _Tracker()


@pytest_asyncio.fixture
async def test_client():
    """Provide an HTTP test client for API testing."""
    from motet.interfaces.http import app

    transport = httpx.ASGITransport(app=app)
    api_key = os.environ.get("MOTET_API_KEY", "test-api-key")
    headers = {
        "X-API-Key": api_key,
        "X-Principal-Id": "test-principal",
        "X-Tenant-Id": "test-tenant",
    }
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        timeout=30.0,
        headers=headers,
    ) as client:
        yield client


@pytest.fixture
def distributed_stack():
    """Provide distributed stack URL for WebSocket/integration tests. Skips when not running full stack."""
    http_url = os.environ.get("MOTET_DISTRIBUTED_STACK_HTTP_URL", "").strip()
    if not http_url:
        pytest.skip(
            "distributed_stack required (set MOTET_DISTRIBUTED_STACK_HTTP_URL or run with Docker for full stack)"
        )
    worker_urls = os.environ.get("MOTET_DISTRIBUTED_STACK_WORKER_URLS", "").strip().split()
    return {"http_url": http_url, "worker_urls": worker_urls or []}


@pytest.fixture
def ui_test_scenarios():
    """Provide test scenarios for UI testing."""
    return {
        "basic_chat": {
            "method": "POST",
            "endpoint": "/api/v1/chat",
            "payload": {
                "messages": [{"role": "user", "content": "Hello, this is a test message"}],
                "stream": False
            },
            "expected_status": 200,
            "expected_fields": ["content"]
        },
        "streaming_chat": {
            "method": "POST",
            "endpoint": "/api/v1/chat",
            "payload": {
                "messages": [{"role": "user", "content": "Tell me a short story"}],
                "stream": True
            },
            "expected_status": 200,
            "expected_content_type": "text/event-stream"
        },
        "tool_execution": {
            "method": "POST",
            "endpoint": "/api/v1/tools/execute",
            "payload": {
                "name": "core.math_eval",
                "params": {"expression": "2 + 2"}
            },
            "expected_status": 200
        },
        "memory_operations": {
            "method": "GET",
            "endpoint": "/api/v1/memories/facts",
            "expected_status": 200
        }
    }
