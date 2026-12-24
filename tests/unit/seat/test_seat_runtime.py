"""
Motet - Firecracker Guest Entry Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    Unit tests for the Firecracker guest entry and the worker runtime:
    post-restore event-loop selection (stdlib default, uvloop
    opt-in), seat stamping, wake secrets and their scrub, listen-broker
    bind and transient-listen-error classification, the MCP catalog
    parse, quiesce, the loop watchdog, role-specific identity and preload
    (a seat with no worker id carries none, and a role with no runtime is
    refused), lease wakes without the master key,
    the host's resolvers in the egress policy, a wake that moves the
    golden's embedding client to the wake's endpoint, and the memory vector
    store a worker wake attaches and a quiesce drops.

Dependencies:
    - pytest
    - motet.core.seat.entry
    - motet.core.seat.worker

Usage:
    pytest tests/unit/seat/test_seat_runtime.py -q

Notes:
    - Environment is written and read through monkeypatch and os.environ;
      each test clears what it sets. Importing entry must not touch the
      environment (checked in a subprocess); main applies the guest's
      process defaults through _configure_seat_process.
    - A patched time.sleep is global, so a stub that reopens a client acts
      only on the test's own thread, once: threads other tests left running
      sleep too.
    - tmp_path stands in for the MCP catalog YAML; the watchdog tests run a real loop
      thread; golden boots, preloads and quiesce hooks are asserted by the
      order of recorded calls.
"""

from __future__ import annotations

import os
import sys
import threading
from typing import Any

import pytest

from motet.core.seat.entry import (
    _apply_identity,
    _apply_seat,
    _apply_wake_secrets,
    _new_post_restore_loop,
    _scrub_wake_secrets,
    _use_uvloop_after_restore,
)
from motet.core.seat.worker import (
    _bind_listen_broker,
    _drain_timeout_s,
    _listen_error_is_transient,
)


_SEAT_PROCESS_ENV = (
    "UV_USE_IO_URING",
    "MOTET_ENABLE_MEMORY",
    "MOTET_MEMORY_BACKEND",
    "MOTET_ENABLE_VECTOR_MEMORY",
    "MOTET_MEMORY_AGENT_SCOPE_MODE",
    "MOTET_TURN_SUSPEND_WAITS",
    "MOTET_WORKFLOW_SUSPEND_WAITS",
)


def test_importing_entry_leaves_the_process_environment_alone() -> None:
    """The role runtimes and this test session import entry; only main configures."""
    import subprocess

    env = {k: v for k, v in os.environ.items() if k not in _SEAT_PROCESS_ENV}
    probe = (
        "import os, motet.core.seat.entry, motet.core.seat.worker; "
        f"print([k for k in {_SEAT_PROCESS_ENV!r} if k in os.environ])"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe], env=env, capture_output=True, text=True, timeout=120
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().splitlines()[-1] == "[]"


def test_seat_process_defaults_disable_io_uring_and_keep_memory_in_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.observability import logging as motet_logging
    from motet.core.seat import entry

    for key in _SEAT_PROCESS_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("MOTET_LOG_LEVEL", raising=False)
    calls: list = []
    monkeypatch.setattr(entry.seat_console, "install_seat_console", lambda: calls.append("console"))
    monkeypatch.setattr(
        motet_logging, "setup_console_logging", lambda level, **kw: calls.append((level, kw["quiet_events"]))
    )
    monkeypatch.setenv("MOTET_MEMORY_AGENT_SCOPE_MODE", "strict")

    entry._configure_seat_process()

    assert os.environ["UV_USE_IO_URING"] == "0"
    assert os.environ["MOTET_MEMORY_BACKEND"] == "redis"
    assert os.environ["MOTET_ENABLE_MEMORY"] == "true"
    assert os.environ["MOTET_MEMORY_AGENT_SCOPE_MODE"] == "strict"  # existing env wins
    # A turn's or workflow's wait releases the seat's slot, as on every other worker.
    assert os.environ["MOTET_TURN_SUSPEND_WAITS"] == "1"
    assert os.environ["MOTET_WORKFLOW_SUSPEND_WAITS"] == "1"
    # The queued console first, so logging's handlers write into it.
    assert calls == ["console", ("DEBUG", motet_logging.PER_OPERATION_DEBUG_EVENTS)]


def test_an_explicit_log_level_prints_every_event_at_that_level(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.observability import logging as motet_logging
    from motet.core.seat import entry

    for key in _SEAT_PROCESS_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MOTET_LOG_LEVEL", "DEBUG")
    calls: list = []
    monkeypatch.setattr(entry.seat_console, "install_seat_console", lambda: None)
    monkeypatch.setattr(
        motet_logging, "setup_console_logging", lambda level, **kw: calls.append((level, tuple(kw["quiet_events"])))
    )

    entry._configure_seat_process()

    assert calls == [("DEBUG", ())]


def test_post_restore_loop_defaults_to_stdlib(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MOTET_FC_USE_UVLOOP", raising=False)
    assert _use_uvloop_after_restore() is False
    loop = _new_post_restore_loop()
    try:
        assert type(loop).__module__.startswith("asyncio")
    finally:
        loop.close()


def test_post_restore_loop_uvloop_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    uvloop = pytest.importorskip("uvloop")
    monkeypatch.setenv("MOTET_FC_USE_UVLOOP", "1")
    assert _use_uvloop_after_restore() is True
    loop = _new_post_restore_loop()
    try:
        assert isinstance(loop, uvloop.Loop)
    finally:
        loop.close()


def test_apply_seat_stamps_lifecycle_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_SEAT_LIFECYCLE_BACKEND", raising=False)
    monkeypatch.delenv("MOTET_SEAT_LIFECYCLE_SHELF", raising=False)
    monkeypatch.delenv("MOTET_SEAT_LIFECYCLE_SNAPSHOT_ID", raising=False)
    monkeypatch.delenv("MOTET_SEAT_LIFECYCLE_SLOT", raising=False)
    _apply_seat(
        {
            "seat_id": "core_fc_acme_1",
            "worker_id": "core_fc_acme_1",
            "lifecycle_backend": "firecracker",
            "lifecycle_shelf": "tenant",
            "lifecycle_snapshot_id": "tenant-acme",
            "lifecycle_slot": 3,
        }
    )
    assert os.environ["MOTET_WORKER_ID"] == "core_fc_acme_1"
    assert os.environ["MOTET_SEAT_LIFECYCLE_BACKEND"] == "firecracker"
    assert os.environ["MOTET_SEAT_LIFECYCLE_SHELF"] == "tenant"
    assert os.environ["MOTET_SEAT_LIFECYCLE_SNAPSHOT_ID"] == "tenant-acme"
    assert os.environ["MOTET_SEAT_LIFECYCLE_SLOT"] == "3"


def test_apply_seat_retargets_redis_from_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOTET_REDIS_URL", "rediss://192.168.64.1:6380/1")
    monkeypatch.delenv("MOTET_MCP_MANAGER_ENDPOINT", raising=False)
    _apply_seat(
        {
            "seat_id": "core_fc_acme_1",
            "worker_id": "core_fc_acme_1",
            "redis_url": "rediss://172.28.0.1:6380/1",
            "redis_ssl_cert_reqs": "none",
            "mcp_manager_endpoint": "http://172.28.0.1:9191",
            "embedding_endpoint": "http://172.28.0.1:8091",
        }
    )
    assert os.environ["MOTET_REDIS_URL"] == "rediss://172.28.0.1:6380/1"
    assert (
        os.environ["MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL"]
        == "rediss://172.28.0.1:6380/1"
    )
    assert os.environ["MOTET_REDIS_SSL_CERT_REQS"] == "none"
    assert "MOTET_MCP_MANAGER_ENDPOINT" not in os.environ  # a wake sets no manager endpoint
    assert os.environ["MOTET_EMBEDDING_ENDPOINT"] == "http://172.28.0.1:8091"
    assert os.environ["MOTET_EMBEDDING_TOPOLOGY"] == "sibling"


def _sibling_service(endpoint: str) -> Any:
    from motet.core.embedding import create_embedding_service

    return create_embedding_service(default_model="test-model", topology="sibling", endpoint=endpoint)


def test_a_wake_on_another_host_moves_the_goldens_embedding_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """A golden cut where the platform was 192.0.2.10 wakes on a host that hands guests 10.99.0.1:
    the worker context's service and every bound ``embed`` (the discovery store's) call the wake's address."""
    from motet.core.seat import entry
    from motet.core.tools.portal_http import PortalResponse

    urls: list = []

    def _fake_portal(method: str, url: str, **kwargs: Any) -> PortalResponse:
        urls.append(url)
        return PortalResponse(status_code=200, headers={"content-type": "application/json"},
                              text='{"embedding": [1.0, 2.0], "model": "test-model", "dimension": 2}')

    monkeypatch.setattr("motet.core.tools.portal_http.portal_request", _fake_portal)
    monkeypatch.setenv("MOTET_EMBEDDING_ENDPOINT", "http://192.0.2.10:8091")
    monkeypatch.setenv("MOTET_EMBEDDING_TOPOLOGY", "sibling")
    service = _sibling_service("http://192.0.2.10:8091")
    worker_context = {"embedding_service": service}
    discovery_embed = service.embed  # what FunctionDiscoveryVectorStore keeps as its embedding_fn
    monkeypatch.setattr(entry, "_embedding_service", service)
    lines: list = []
    monkeypatch.setattr(entry, "_log", lines.append)

    entry._apply_wake_network({"embedding_endpoint": "http://10.99.0.1:8091"})

    assert os.environ["MOTET_EMBEDDING_ENDPOINT"] == "http://10.99.0.1:8091"
    assert entry._embedding_service is service and worker_context["embedding_service"].endpoint == "http://10.99.0.1:8091"
    assert discovery_embed("find a tool") == [1.0, 2.0]
    assert worker_context["embedding_service"].embed("and another") == [1.0, 2.0]
    assert urls == ["http://10.99.0.1:8091/embed/text"] * 2
    assert "WAKE_EMBEDDING prev=http://192.0.2.10:8091 next=http://10.99.0.1:8091" in lines

    # The next wake on the same host keeps the client (and its circuit state) as it is.
    backend = service._backend
    lines.clear()
    entry._apply_wake_network({"embedding_endpoint": "http://10.99.0.1:8091"})
    assert service._backend is backend
    assert not any(line.startswith("WAKE_EMBEDDING") for line in lines)


def test_a_wake_without_an_embedding_service_only_sets_the_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """An MCP server seat built no embedding client: the wake has nothing to move."""
    from motet.core.seat import entry

    monkeypatch.setenv("MOTET_EMBEDDING_ENDPOINT", "http://192.0.2.10:8091")
    monkeypatch.setenv("MOTET_EMBEDDING_TOPOLOGY", "sibling")
    monkeypatch.setattr(entry, "_embedding_service", None)
    lines: list = []
    monkeypatch.setattr(entry, "_log", lines.append)

    entry._apply_wake_network({"embedding_endpoint": "http://10.99.0.1:8091"})

    assert os.environ["MOTET_EMBEDDING_ENDPOINT"] == "http://10.99.0.1:8091"
    assert not any(line.startswith("WAKE_EMBEDDING") for line in lines)


def test_the_golden_keeps_the_embedding_service_it_hands_the_worker_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_attach_embedding_client`` adopts the service into the worker graph and keeps it for the wake."""
    from motet.core.config import Config
    from motet.core.seat import entry

    adopted: dict = {}
    warm = type("Stack", (), {})()
    warm.config = Config()
    monkeypatch.setattr(entry, "_warm_stack", warm)
    monkeypatch.setattr(entry, "_embedding_service", None)
    monkeypatch.setenv("MOTET_EMBEDDING_ENDPOINT", "http://192.0.2.10:8091")
    monkeypatch.setattr("motet.core.workers.tasks.adopt_prewarmed_worker_graph",
                        lambda stack, *, embedding_service=None: adopted.update(stack=stack, service=embedding_service))

    entry._attach_embedding_client()

    assert adopted["stack"] is warm
    assert adopted["service"] is entry._embedding_service
    assert entry._embedding_service.endpoint == "http://192.0.2.10:8091"


class _DimService:
    """An embedding service that answers its dimension without a request."""

    def __init__(self, dim: int = 384) -> None:
        self.dim = dim

    def embed(self, text: str) -> list:
        return [0.0] * self.dim

    def embed_query(self, text: str) -> list:
        return [0.0] * self.dim

    def get_embedding_dimension(self) -> int:
        return self.dim


def _two_seat_stacks(monkeypatch: pytest.MonkeyPatch) -> tuple:
    """The golden's warm stack and the worker context's stack, both with vector memory off."""
    from motet.core.config import Config
    from motet.core.seat import entry
    from motet.core.workers import tasks

    stacks = []
    for _ in range(2):
        stack = type("Stack", (), {})()
        stack.config = Config()
        stack.config.enable_vector_memory = False
        stack.vector = None
        stacks.append(stack)
    warm, worker = stacks
    monkeypatch.setattr(entry, "_warm_stack", warm)
    monkeypatch.setitem(tasks._worker_context_cache, os.getpid(), {"stack": worker})
    return warm, worker


def test_a_worker_wake_gives_its_stacks_the_memory_vector_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """A seat answers a semantic memory_recall and queues vector indexing only with ``stack.vector``.
    The wake installs it without building it (no Valkey client on the wake path); the first
    memory call builds the store from the wake's embedding service and logs MEMORY_VECTOR_ATTACHED."""
    from motet.core.memory import valkey_vector_store
    from motet.core.seat import entry

    warm, worker = _two_seat_stacks(monkeypatch)
    monkeypatch.setattr(entry, "_embedding_service", _DimService(384))
    monkeypatch.setenv("MOTET_ENABLE_VECTOR_MEMORY", "true")
    lines: list = []
    monkeypatch.setattr(entry, "_log", lines.append)
    built: list = []
    real_init = valkey_vector_store.ValkeyVectorStore.__init__

    def _counting_init(self, *args, **kwargs):
        built.append(kwargs.get("embedding_dim"))
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(valkey_vector_store.ValkeyVectorStore, "__init__", _counting_init)

    entry._attach_memory_vector_store()

    assert worker.vector is not None and warm.vector is worker.vector
    assert warm.config.enable_vector_memory and worker.config.enable_vector_memory
    assert built == [] and not [line for line in lines if "MEMORY_VECTOR" in line]

    assert worker.vector._dim == 384  # first use builds the store
    assert warm.vector._index_name  # later uses reuse it
    assert built == [384]
    assert lines.count("MEMORY_VECTOR_ATTACHED dim=384 stacks=2") == 1


@pytest.mark.parametrize(
    "enabled, service, reason",
    [("false", _DimService(), "disabled"), ("true", None, "no_embedding_service")],
)
def test_a_wake_without_vector_memory_says_why(
    monkeypatch: pytest.MonkeyPatch, enabled: str, service: Any, reason: str
) -> None:
    from motet.core.seat import entry

    warm, worker = _two_seat_stacks(monkeypatch)
    monkeypatch.setattr(entry, "_embedding_service", service)
    monkeypatch.setenv("MOTET_ENABLE_VECTOR_MEMORY", enabled)
    lines: list = []
    monkeypatch.setattr(entry, "_log", lines.append)

    entry._attach_memory_vector_store()

    assert warm.vector is None and worker.vector is None
    assert f"MEMORY_VECTOR_OFF reason={reason}" in lines


def test_quiesce_drops_the_memory_vector_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """The store holds a client bound to the wake's Valkey identity; no snapshot keeps it."""
    from motet.core.distributed.snapshot_state import registered
    from motet.core.seat import entry

    warm, worker = _two_seat_stacks(monkeypatch)
    monkeypatch.setattr(entry, "_embedding_service", _DimService())
    monkeypatch.setenv("MOTET_ENABLE_VECTOR_MEMORY", "true")
    monkeypatch.setattr(entry, "_log", lambda _line: None)
    entry._attach_memory_vector_store()

    assert "memory_vector_store" in registered()
    assert entry._drop_memory_vector_store() is True
    assert warm.vector is None and worker.vector is None
    assert entry._drop_memory_vector_store() is False


def test_reconnect_after_resume_attaches_the_vector_store_after_the_memory_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from motet.core.seat import worker as seat_worker

    calls: list = []
    for name in ("_rebind_broker", "_rebind_event_bus", "_rebind_memory_store",
                 "_attach_memory_vector_store", "_rebind_context_redis"):
        monkeypatch.setattr(seat_worker, name, lambda name=name: calls.append(name))
    monkeypatch.setattr("motet.core.workers.events.global_bus._redis", None)
    monkeypatch.setattr("motet.core.workers.parent_coordinator.resume_parent_coordination",
                        lambda *_a, **_k: None)
    monkeypatch.setattr(seat_worker, "_log", lambda _line: None)

    seat_worker._reconnect_after_resume()

    assert calls.index("_attach_memory_vector_store") == calls.index("_rebind_memory_store") + 1


def test_a_gateway_url_carries_the_lease_but_the_wake_log_does_not(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import entry

    lines = []
    monkeypatch.setattr(entry, "_log", lines.append)
    monkeypatch.setenv("MOTET_REDIS_URL", "rediss://10.0.9.9:6379/1")
    entry._apply_wake_network({"redis_url": "redis://core_a1:sl_secret@10.0.0.1:6390/1"})
    assert os.environ["MOTET_REDIS_URL"] == "redis://core_a1:sl_secret@10.0.0.1:6390/1"
    assert any("core_a1:***@10.0.0.1:6390" in line for line in lines)
    assert not any("sl_secret" in line for line in lines)


def test_apply_wake_secrets_sets_the_vault_and_never_a_provider_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A seat resolves model provider keys over the vault; one in a wake payload is not applied."""
    monkeypatch.delenv("MOTET_VAULT_MASTER_KEY", raising=False)
    monkeypatch.delenv("MOTET_XAI_API_KEY", raising=False)
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    _apply_wake_secrets(
        {
            "vault_auth_token": "sl_lease",
            "vault_resolve_url": "http://10.0.0.1:8000/api/v1/vault/resolve",
            "vault_master_key": "must-not-apply",
            "xai_api_key": "xai-from-resume",
        }
    )
    assert os.environ["MOTET_VAULT_AUTH_TOKEN"] == "sl_lease" and os.environ["MOTET_VAULT_ENABLED"] == "true"
    assert "MOTET_VAULT_MASTER_KEY" not in os.environ
    assert "MOTET_XAI_API_KEY" not in os.environ and "XAI_API_KEY" not in os.environ


def test_a_wake_sets_the_user_grant_mode_and_public_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from motet.core.security.user_grant_keys import verifier_jwks

    monkeypatch.setenv("MOTET_USER_GRANT_JWKS", "{}")  # restored after the test, whatever the wake writes
    monkeypatch.setattr("motet.core.workers.worker_assignment.serves_whole_fleet", lambda: False)
    assert verifier_jwks() == {"keys": []}  # nothing passed: nothing verifies
    monkeypatch.setenv("MOTET_USER_GRANT_MODE", "enforce")  # what a snapshot cut under enforce keeps
    jwks = {"keys": [{"kty": "OKP", "crv": "Ed25519", "x": "abc", "kid": "k1"}]}
    _apply_wake_secrets({"user_grant_jwks": jwks, "user_grant_mode": "log"})
    assert json.loads(os.environ["MOTET_USER_GRANT_JWKS"]) == jwks and verifier_jwks() == jwks
    assert os.environ["MOTET_USER_GRANT_MODE"] == "log"
    _apply_wake_secrets({})  # a wake that names no mode: off, never the snapshot's
    assert os.environ["MOTET_USER_GRANT_MODE"] == "off"


def test_a_worker_wake_applies_the_control_planes_seat_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """The golden is cut with the defaults: each wake sets the platform's RAG settings in the env and the warm config."""
    from motet.core.config import Config
    from motet.core.seat import entry

    for name in ("MOTET_ARTIFACT_RAG_ENABLED", "MOTET_ARTIFACT_RAG_INDEX_ON_DERIVATION",
                 "MOTET_ARTIFACT_RAG_CHUNK_SIZE", "MOTET_ARTIFACT_RAG_TOP_K", "MOTET_WORKER_ID",
                 "MOTET_DEBUG_MODE", "MOTET_IMAGE_STACK_CODE", "MOTET_BUNDLE_PROCESS_MEMORY_MIB"):
        monkeypatch.setenv(name, "")  # restored after the test, whatever the wake writes
        monkeypatch.delenv(name)
    monkeypatch.setenv("MOTET_WORKER_CONCURRENCY", "64")
    warm = type("Stack", (), {})()
    warm.config = Config()
    assert warm.config.artifact_rag_enabled is True
    monkeypatch.setattr(entry, "_warm_stack", warm)
    lines: list = []
    monkeypatch.setattr(entry, "_log", lines.append)

    _apply_seat({"seat_id": "core_fc_acme_1", "worker_id": "core_fc_acme_1", "seat_config": {"artifact_rag_enabled": False}})
    assert warm.config.artifact_rag_enabled is False and os.environ["MOTET_ARTIFACT_RAG_ENABLED"] == "false"
    assert Config().artifact_rag_enabled is False  # a platform that turns RAG off turns it off in the seat

    _apply_seat({"seat_id": "core_fc_acme_1", "worker_id": "core_fc_acme_1", "seat_config": {
        "artifact_rag_enabled": True,
        "artifact_rag_index_on_derivation": True,
        "artifact_rag_chunk_size": 2048,
        "artifact_rag_top_k": 7,
        "artifact_rag_top_k_bogus": 1,  # not a Config field: never applied
        "debug_mode": True,  # an environment flag, not a Config field: the env only
        "image_stack_code": "reg.example/dev/code-stack:abc123",  # an image stack pin: the env only
        "bundle_process_memory_mib": 1536,  # a bundle seat's class: its bundle process's limit, the env only
        "vault_master_key": "x",  # not a seat config field: never applied
    }})
    assert os.environ["MOTET_BUNDLE_PROCESS_MEMORY_MIB"] == "1536"
    assert os.environ["MOTET_ARTIFACT_RAG_ENABLED"] == "true"
    assert os.environ["MOTET_ARTIFACT_RAG_CHUNK_SIZE"] == "2048"
    assert os.environ["MOTET_ARTIFACT_RAG_TOP_K"] == "7"
    assert "MOTET_ARTIFACT_RAG_TOP_K_BOGUS" not in os.environ
    assert os.environ["MOTET_DEBUG_MODE"] == "true"  # the seat stores command data for the debug API, as its platform does
    assert os.environ["MOTET_IMAGE_STACK_CODE"] == "reg.example/dev/code-stack:abc123"
    assert not hasattr(warm.config, "image_stack_code")
    assert os.environ.get("MOTET_VAULT_MASTER_KEY") != "x"
    assert warm.config.artifact_rag_enabled is True and warm.config.artifact_rag_top_k == 7
    assert warm.config.artifact_rag_chunk_size == 2048
    assert Config().artifact_rag_enabled is True  # a fresh Config reads the env the wake set
    assert any(line.startswith("SEAT_CONFIG_SET rag=true") for line in lines)

    # A value the config refuses is skipped, not half-applied; the rest still land.
    _apply_seat({"seat_id": "core_fc_acme_1", "worker_id": "core_fc_acme_1", "seat_config": {
        "artifact_rag_chunk_size": "sometimes", "artifact_rag_enabled": False}})
    assert warm.config.artifact_rag_chunk_size == 2048
    assert os.environ["MOTET_ARTIFACT_RAG_CHUNK_SIZE"] == "2048"
    assert warm.config.artifact_rag_enabled is False and os.environ["MOTET_ARTIFACT_RAG_ENABLED"] == "false"
    # The platform sends every pin it holds: one this wake did not carry is gone.
    assert "MOTET_IMAGE_STACK_CODE" not in os.environ

    # A wake that carries none (an older control plane) leaves the seat as it was.
    _apply_seat({"seat_id": "core_fc_acme_1", "worker_id": "core_fc_acme_1"})
    assert os.environ["MOTET_ARTIFACT_RAG_ENABLED"] == "false"


def test_a_wake_with_lease_credentials_points_the_seat_at_s3_and_drops_any_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """With a seat artifact role the platform sends its store settings, never its keys; a key the
    environment holds (the lab bakes static ones) goes, so the transport asks the API for the tenant's."""
    from motet.core.config import Config
    from motet.core.seat import entry

    names = ("MOTET_ARTIFACT_STORE_BACKEND", "MOTET_ARTIFACT_STORE_S3_BUCKET", "MOTET_ARTIFACT_STORE_S3_ENDPOINT_URL",
             "MOTET_ARTIFACT_STORE_S3_CREDENTIAL_SOURCE", "MOTET_ARTIFACT_STORE_S3_ACCESS_KEY_ID",
             "MOTET_ARTIFACT_STORE_S3_SECRET_ACCESS_KEY", "MOTET_ARTIFACT_STORE_S3_SESSION_TOKEN", "MOTET_WORKER_ID")
    for name in names:
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv("MOTET_ARTIFACT_STORE_S3_ENDPOINT_URL", "http://192.168.127.1:8333")
    monkeypatch.setenv("MOTET_ARTIFACT_STORE_S3_ACCESS_KEY_ID", "lab-key")
    monkeypatch.setenv("MOTET_WORKER_CONCURRENCY", "64")
    warm = type("Stack", (), {})()
    warm.config = Config()
    monkeypatch.setattr(entry, "_warm_stack", warm)
    monkeypatch.setattr(entry, "_log", lambda _line: None)

    _apply_seat({"seat_id": "core_fc_acme_1", "worker_id": "core_fc_acme_1", "seat_config": {
        "artifact_store_backend": "s3",
        "artifact_store_s3_bucket": "dev-artifacts",
        "artifact_store_s3_endpoint_url": None,  # AWS: unset what the image held
        "artifact_store_s3_credential_source": "seat_lease",
        "artifact_store_s3_secret_access_key": "smuggled",  # never applied, even when sent
    }})
    fresh = Config()
    assert fresh.artifact_store_backend == "s3" and fresh.artifact_store_s3_bucket == "dev-artifacts"
    assert fresh.artifact_store_s3_credential_source == "seat_lease"
    assert fresh.artifact_store_s3_endpoint_url is None
    assert fresh.artifact_store_s3_access_key_id is None and fresh.artifact_store_s3_secret_access_key is None
    assert warm.config.artifact_store_s3_credential_source == "seat_lease"
    assert warm.config.artifact_store_s3_access_key_id is None


def test_scrub_wake_secrets_clears_env_and_resume_reapplies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Snapshots hold no secrets; the next resume payload restores them."""
    payload = {
        "vault_auth_token": "sl_lease",
        "vault_resolve_url": "http://10.0.0.1:8000/api/v1/vault/resolve",
        "github_personal_access_token": "ghp-from-resume",
    }
    _apply_wake_secrets(payload)
    assert os.environ["MOTET_VAULT_AUTH_TOKEN"]
    _scrub_wake_secrets()
    for name in (
        "MOTET_VAULT_AUTH_TOKEN",
        "MOTET_VAULT_RESOLVE_URL",
        "MOTET_VAULT_ENABLED",
        "GITHUB_PERSONAL_ACCESS_TOKEN",
    ):
        assert name not in os.environ, name
    from motet.core.security import vault_client as vault_mod

    assert vault_mod._vault_client is None
    _apply_wake_secrets(payload)
    assert os.environ["MOTET_VAULT_AUTH_TOKEN"] == payload["vault_auth_token"]
    assert os.environ["GITHUB_PERSONAL_ACCESS_TOKEN"] == "ghp-from-resume"
    _scrub_wake_secrets()


def test_apply_identity_ignores_vault_key_and_reads_s3_creds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MOTET_VAULT_MASTER_KEY", raising=False)
    monkeypatch.delenv("MOTET_ARTIFACT_STORE_S3_ACCESS_KEY_ID", raising=False)
    _apply_identity(
        {
            "seat_id": "fc_blank_1",
            "worker_id": "fc_blank_1",
            "redis_url": "rediss://172.28.0.1:6380/1",
            "vault_master_key": "must-not-apply",
            "artifact_s3_endpoint": "http://172.28.0.1:8333",
            "artifact_s3_access_key_id": "motet-dev",
            "artifact_s3_secret_access_key": "motet-dev-secret",
        }
    )
    # identity.json is captured by goldens: secrets ride resume.json only.
    assert "MOTET_VAULT_MASTER_KEY" not in os.environ
    assert os.environ["MOTET_ARTIFACT_STORE_S3_ENDPOINT_URL"] == "http://172.28.0.1:8333"
    assert os.environ["MOTET_ARTIFACT_STORE_S3_ACCESS_KEY_ID"] == "motet-dev"
    assert os.environ["MOTET_ARTIFACT_STORE_S3_SECRET_ACCESS_KEY"] == "motet-dev-secret"
    assert os.environ["MOTET_ARTIFACT_STORE_S3_BUCKET"] == "motet-artifacts"


def test_apply_wake_secrets_forwards_github_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN", raising=False)
    _apply_wake_secrets({"github_personal_access_token": "ghp-from-resume"})
    assert os.environ["GITHUB_PERSONAL_ACCESS_TOKEN"] == "ghp-from-resume"


def test_bind_listen_broker_sets_queue_and_start_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    fake_broker = SimpleNamespace()
    monkeypatch.setitem(
        sys.modules,
        "motet.core.workers.taskiq_app",
        SimpleNamespace(broker=fake_broker, shared_streams_for_this_worker=lambda: {},
                        own_stream_name=lambda worker_id: f"acme:worker.{worker_id}"),
    )
    _bind_listen_broker("core_fc_blank_1")
    assert fake_broker.queue_name == "acme:worker.core_fc_blank_1"  # its own stream, as its assignment names it
    assert fake_broker.consumer_id == "0"
    # A seat reads only its own stream.
    assert fake_broker.additional_streams == {}


def test_only_the_platform_worker_reads_shared_queues(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.workers import worker_assignment
    from motet.core.workers.taskiq_app import SHARED_QUEUE_NAMES, shared_streams_for_this_worker

    for assignment, reads in (("platform", True), ("acme", False), ("unassigned", False)):
        monkeypatch.setattr(worker_assignment, "get_worker_assignment", lambda a=assignment: a)
        expected = {name: ">" for name in SHARED_QUEUE_NAMES} if reads else {}
        assert shared_streams_for_this_worker() == expected
    # A process with no assignment is a fleet process, not a worker: no worker reads as one.
    monkeypatch.setattr(worker_assignment, "get_worker_assignment", lambda: None)
    assert worker_assignment.serves_whole_fleet() is True and shared_streams_for_this_worker() == {}


def test_listen_error_transient_for_redis_network_errors() -> None:
    import asyncio

    import redis.exceptions as rex

    assert _listen_error_is_transient(rex.TimeoutError("Timeout reading"))
    assert _listen_error_is_transient(rex.ConnectionError("gone"))
    assert _listen_error_is_transient(OSError("broken pipe"))
    # Taskiq surfaces the prefetcher crash as an ExceptionGroup; sibling
    # CancelledError from TaskGroup teardown must not mask the retry.
    group = BaseExceptionGroup(
        "unhandled errors in a TaskGroup",
        [rex.TimeoutError("Timeout reading"), asyncio.CancelledError()],
    )
    assert _listen_error_is_transient(group)


def test_listen_error_not_transient_for_bugs() -> None:
    import asyncio

    import redis.exceptions as rex

    assert not _listen_error_is_transient(ValueError("bug"))
    assert not _listen_error_is_transient(
        BaseExceptionGroup(
            "unhandled errors in a TaskGroup",
            [rex.TimeoutError("t"), ValueError("bug")],
        )
    )
    # A group of only cancellations carries no signal — do not retry.
    assert not _listen_error_is_transient(
        BaseExceptionGroup("g", [asyncio.CancelledError()])
    )


def test_drain_timeout_defaults_and_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_FC_DRAIN_TIMEOUT", raising=False)
    assert _drain_timeout_s() == 60.0
    monkeypatch.setenv("MOTET_FC_DRAIN_TIMEOUT", "45")
    assert _drain_timeout_s() == 45.0
    monkeypatch.setenv("MOTET_FC_DRAIN_TIMEOUT", "bogus")
    assert _drain_timeout_s() == 60.0
    monkeypatch.setenv("MOTET_FC_DRAIN_TIMEOUT", "0")
    assert _drain_timeout_s() == 60.0


def test_apply_identity_forwards_drain_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_FC_DRAIN_TIMEOUT", raising=False)
    _apply_identity(
        {"seat_id": "fc_blank_1", "worker_id": "fc_blank_1", "redis_url": "redis://h:6379/1", "drain_timeout": "45"}
    )
    assert os.environ["MOTET_FC_DRAIN_TIMEOUT"] == "45"
    assert _drain_timeout_s() == 45.0


def test_apply_identity_without_redis_url_drops_baked_redis_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """MCP server and workspace seats get an empty Redis URL: nothing baked may point them at Valkey."""
    monkeypatch.setenv("MOTET_REDIS_URL", "redis://baked:6379/0")
    monkeypatch.setenv("MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL", "redis://baked:6379/0")
    monkeypatch.setenv("MOTET_REDIS_SSL_CERT_REQS", "none")
    _apply_identity({"seat_id": "exec_1", "role": "mcp_server", "redis_url": ""})
    assert "MOTET_REDIS_URL" not in os.environ
    assert "MOTET_PURE_DISTRIBUTED_INVOKER_REDIS_URL" not in os.environ
    assert "MOTET_REDIS_SSL_CERT_REQS" not in os.environ
    _apply_identity({"seat_id": "exec_2", "role": "workspace"})
    assert "MOTET_REDIS_URL" not in os.environ


def test_loop_watchdog_reports_blocked_loop_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sync sleep on the loop thread is logged with the loop thread's stack."""
    import asyncio
    import time

    from motet.core.seat import entry

    lines: list[str] = []
    monkeypatch.setattr(entry, "_log", lines.append)
    monkeypatch.delenv("MOTET_FC_LOOP_WATCHDOG", raising=False)
    loop = asyncio.new_event_loop()
    try:
        task = entry._arm_loop_watchdog(loop, stall_seconds=0.2)
        assert task is not None

        def _block_the_loop() -> None:
            time.sleep(0.9)

        async def _scenario() -> None:
            await asyncio.sleep(0.05)
            _block_the_loop()
            await asyncio.sleep(0.4)

        loop.run_until_complete(_scenario())
        task.cancel()
    finally:
        loop.close()
    stalls = [line for line in lines if line.startswith("LOOP_STALL ")]
    assert stalls, lines
    assert "_block_the_loop" in stalls[0] and "stack=" in stalls[0]
    assert "_mib=" in stalls[0] or "meminfo=unavailable" in stalls[0]
    assert any(line.startswith("LOOP_STALL_END") for line in lines), lines


def test_loop_watchdog_idle_loop_is_not_a_stall(monkeypatch: pytest.MonkeyPatch) -> None:
    """A loop that is not running between run_until_complete calls stays quiet."""
    import asyncio
    import time

    from motet.core.seat import entry

    lines: list[str] = []
    monkeypatch.setattr(entry, "_log", lines.append)
    loop = asyncio.new_event_loop()
    try:
        task = entry._arm_loop_watchdog(loop, stall_seconds=0.2)
        loop.run_until_complete(asyncio.sleep(0.05))
        time.sleep(0.7)  # loop idle, not running
        loop.run_until_complete(asyncio.sleep(0.3))
        task.cancel()
    finally:
        loop.close()
    assert not [line for line in lines if line.startswith("LOOP_STALL")], lines


def test_loop_watchdog_disabled_by_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from motet.core.seat import entry

    monkeypatch.setenv("MOTET_FC_LOOP_WATCHDOG", "0")
    loop = asyncio.new_event_loop()
    try:
        assert entry._arm_loop_watchdog(loop) is None
    finally:
        loop.close()


_IDENT_BASE = {"redis_url": "redis://valkey:6379/1", "unix_time": 1.0}


def test_apply_identity_worker_seat_sets_worker_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import entry

    for name in ("MOTET_WORKER_ID", "MOTET_SEAT_ID", "MOTET_WORKER_POOL"):
        monkeypatch.delenv(name, raising=False)
    entry._apply_identity({**_IDENT_BASE, "seat_id": "fc_blank_1", "worker_id": "fc_blank_1"})
    assert os.environ["MOTET_SEAT_ID"] == "fc_blank_1"
    assert os.environ["MOTET_WORKER_ID"] == "fc_blank_1"
    assert os.environ["MOTET_WORKER_POOL"] == "asyncio"


def test_apply_seat_stamps_a_seat_without_a_worker_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.seat import entry

    lines: list[str] = []
    monkeypatch.setattr(entry, "_log", lines.append)
    monkeypatch.setattr(entry, "_apply_wake_secrets", lambda payload: None)
    monkeypatch.setattr(entry, "_apply_wake_network", lambda payload: None)
    monkeypatch.delenv("MOTET_WORKER_ID", raising=False)
    entry._apply_seat(
        {"seat_id": "mcp_0a1b2c3d4e", "lifecycle_shelf": "mcp_server", "lifecycle_slot": 3}
    )
    assert os.environ["MOTET_SEAT_ID"] == "mcp_0a1b2c3d4e"
    assert "MOTET_WORKER_ID" not in os.environ
    assert os.environ["MOTET_SEAT_LIFECYCLE_SHELF"] == "mcp_server"
    assert os.environ["MOTET_SEAT_LIFECYCLE_SLOT"] == "3"
    assert any(line.startswith("SEAT_SET seat_id=mcp_0a1b2c3d4e worker_id=-") for line in lines), lines


def test_golden_boot_never_registers_so_it_has_nothing_to_retire(monkeypatch: pytest.MonkeyPatch) -> None:
    """The golden touches no Valkey before its cut: no roster row, so no retire (it registers after the wake)."""
    from motet.core.seat import entry, worker

    order: list[str] = []

    class _Stop(Exception):
        pass

    def _stop() -> dict:
        order.append("wait_resume")
        raise _Stop()

    for name in ("_preload_motet", "_warm_motet_stack", "_rebind_broker", "_rebind_event_bus", "_attach_embedding_client"):
        monkeypatch.setattr(entry, name, lambda *a, **k: None)
    monkeypatch.setattr(entry, "_wait_identity", lambda: {"seat_id": "fc_golden_blank", "worker_id": "fc_golden_blank", "redis_url": "redis://x/0"})
    monkeypatch.setattr(entry, "_apply_identity", lambda ident: None)
    monkeypatch.setattr(entry, "_reset_redis_singletons", lambda: [])
    monkeypatch.setattr(entry, "_restore_event_observers", lambda observers: None)
    monkeypatch.setattr(entry, "_wait_resume", _stop)
    monkeypatch.setattr(worker, "_boot_worker_graph", lambda: order.append("boot"))
    monkeypatch.setattr(worker, "_warm_wake_path", lambda: order.append("warm"))
    monkeypatch.setattr(worker, "_retire_seat", lambda: order.append("retire"))
    monkeypatch.setattr(worker, "_quiesce_sockets", lambda: order.append("quiesce"))
    with pytest.raises(_Stop):
        entry.main()
    assert order == ["boot", "warm", "quiesce", "wait_resume"]


def test_the_golden_worker_graph_warms_the_context_without_registering(monkeypatch: pytest.MonkeyPatch) -> None:
    """Context built and cached; no readiness publish, no parent coordination, no stream groups."""
    from motet.core.seat import worker
    from motet.core.workers import parent_coordinator, worker_boot

    calls: list[str] = []
    monkeypatch.setattr(worker_boot, "_unified_initialized", False)
    monkeypatch.setattr("motet.core.workers.worker_assignment.get_worker_assignment", lambda: "unassigned")  # a golden boots blank
    monkeypatch.setattr("motet.core.workers.tasks._create_worker_context",
                        lambda: calls.append("context") or {"tool_count": 3, "serves": ['core', 'mcp'], "implements": ['core', 'mcp', 'runtime']})
    monkeypatch.setattr(parent_coordinator, "initialize_parent_coordination", lambda *a, **k: calls.append("register"))
    monkeypatch.setattr(parent_coordinator, "publish_worker_readiness_from_context", lambda *a, **k: calls.append("publish"))
    monkeypatch.setattr(worker, "_prewarm_receiver", lambda: calls.append("prewarm"))
    worker._boot_worker_graph()
    assert calls == ["context", "prewarm"]
    assert worker_boot._unified_initialized is True


def test_apply_identity_gives_a_seat_with_no_worker_id_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """An MCP server seat's identity names its seat and no worker; a stale worker id does not survive it."""
    from motet.core.seat import entry

    monkeypatch.setenv("MOTET_WORKER_ID", "stale")
    monkeypatch.setenv("MOTET_MCP_MANAGER_ID", "mcp-tenant-acme")
    entry._apply_identity({"unix_time": 1.0, "seat_id": "mcp_0a1b2c3d4e", "role": "mcp_server",
                           "mcp_manager_id": "mcp-tenant-acme"})
    assert os.environ["MOTET_SEAT_ID"] == "mcp_0a1b2c3d4e"
    assert "MOTET_WORKER_ID" not in os.environ
    # The identity sets no manager id: whatever the environment held stays as it was, and nothing reads it.
    assert os.environ["MOTET_MCP_MANAGER_ID"] == "mcp-tenant-acme"
    assert os.environ["MOTET_MCP_ENABLED"] == "false"


def test_main_preloads_per_role_and_never_the_worker_graph_on_another_role(monkeypatch) -> None:
    """An MCP server golden preloads its own runtime, never the worker's (Taskiq receiver, MotetStack)."""
    from motet.core.seat import entry, mcp_server

    order: list[str] = []
    monkeypatch.setattr(entry, "_preload_motet", lambda: order.append("preload_worker"))
    monkeypatch.setattr(entry, "_warm_motet_stack", lambda: order.append("warm_worker"))
    monkeypatch.setattr(mcp_server, "preload_mcp_server", lambda: order.append("preload_mcp_server"))
    monkeypatch.setattr(entry, "_wait_identity", lambda: (order.append("identity"), {"seat_id": "fc_golden_mcp", "role": "mcp_server"})[1])
    monkeypatch.setattr(entry, "_apply_identity", lambda ident: order.append("apply"))
    monkeypatch.setattr(mcp_server, "run_mcp_server", lambda ident: order.append("run_mcp_server") or 0)
    assert entry.main() == 0
    assert order == ["identity", "preload_mcp_server", "apply", "run_mcp_server"]


def test_main_refuses_an_identity_whose_role_has_no_runtime(monkeypatch) -> None:
    from motet.core.seat import entry

    monkeypatch.setattr(entry, "_wait_identity", lambda: {"seat_id": "manager_acme", "role": "mcp_manager"})
    with pytest.raises(ValueError, match="unknown seat role"):
        entry.main()


def test_quiesce_drops_the_dispatch_clients_through_the_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Quiesce must not freeze a seat's dispatch sockets into the snapshot. Each owning
    module registers its own reset (snapshot_state); nothing is enumerated in the seat code."""
    from unittest.mock import MagicMock

    from motet.core.distributed import redis_command_data_manager as data_mod
    from motet.core.distributed.snapshot_state import reset_snapshot_unsafe
    from motet.core.workers import command_invoker, taskiq_app

    monkeypatch.setattr(command_invoker.new_global_invoker, "primary_node", object())
    monkeypatch.setattr(command_invoker.new_global_invoker, "_initialized", True)
    monkeypatch.setattr(taskiq_app, "_kick_broker", MagicMock())
    monkeypatch.setattr(taskiq_app, "_kick_broker_started", False)  # never started: nothing to shut down
    monkeypatch.setattr(data_mod, "_redis_command_data_manager", object())
    dropped = reset_snapshot_unsafe()
    assert {"command_data_manager", "invoker_node", "kick_broker"} <= set(dropped)
    assert data_mod._redis_command_data_manager is None  # it caches the Redis manager it was built with
    assert command_invoker.new_global_invoker.primary_node is None
    assert command_invoker.new_global_invoker._initialized is False
    assert taskiq_app._kick_broker is None and taskiq_app._kick_broker_started is False
    assert taskiq_app.reset_kick_broker() is False  # idempotent
    assert "kick_broker" not in reset_snapshot_unsafe()  # and reports only what it held


def test_apply_seat_takes_the_tenants_slot_count_for_a_worker_wake(monkeypatch: pytest.MonkeyPatch) -> None:
    """The golden's identity bakes one default (64) for every tenant; the wake carries the tenant's own."""
    monkeypatch.setenv("MOTET_WORKER_CONCURRENCY", "64")
    _apply_seat({"seat_id": "core_fc_acme_1", "worker_id": "core_fc_acme_1", "concurrency": 200})
    assert os.environ["MOTET_WORKER_CONCURRENCY"] == "200"
    # Absent, blank or nonsense: the golden's value stays.
    for bad in ({}, {"concurrency": ""}, {"concurrency": "many"}, {"concurrency": 0}, {"concurrency": -5}):
        monkeypatch.setenv("MOTET_WORKER_CONCURRENCY", "64")
        _apply_seat({"seat_id": "core_fc_acme_1", "worker_id": "core_fc_acme_1", **bad})
        assert os.environ["MOTET_WORKER_CONCURRENCY"] == "64", bad


def test_apply_seat_ignores_concurrency_on_a_wake_with_no_worker_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOTET_WORKER_CONCURRENCY", raising=False)
    _apply_seat({"seat_id": "mcp_0a1b2c3d4e", "concurrency": 200})
    assert "MOTET_WORKER_CONCURRENCY" not in os.environ


def test_a_wake_sets_the_lease_and_never_the_master_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Vault note §6a: the seat reads the vault through the API as its tenant."""
    from motet.core.security import seat_vault_client as hv
    from motet.core.security import encryption_service as enc_mod
    from motet.core.security import vault_client as vault_mod
    from motet.core.security import vault_mcp_integration as mcp_mod

    monkeypatch.setenv("MOTET_VAULT_MASTER_KEY", "left-over-from-somewhere")
    monkeypatch.setenv("MOTET_ALLOW_EPHEMERAL_MASTER_KEY", "1")
    for module, attr in ((vault_mod, "_vault_client"), (enc_mod, "_encryption_service"), (mcp_mod, "_vault_mcp_integration")):
        monkeypatch.setattr(module, attr, object())  # built while the golden warmed, pinned to cloud mode
    hv._cache_put("k", {"secret": "x"})

    _apply_wake_secrets({
        "vault_auth_token": "sl_lease",
        "vault_resolve_url": "http://10.0.0.1:8000/api/v1/vault/resolve",
        "vault_enabled": "true",
        "vault_master_key": "must-not-apply",
    })
    assert os.environ["MOTET_VAULT_AUTH_TOKEN"] == "sl_lease"
    assert os.environ["MOTET_VAULT_RESOLVE_URL"].endswith("/vault/resolve")
    assert "MOTET_VAULT_MASTER_KEY" not in os.environ and "MOTET_ALLOW_EPHEMERAL_MASTER_KEY" not in os.environ
    assert vault_mod._vault_client is None and enc_mod._encryption_service is None and mcp_mod._vault_mcp_integration is None
    assert hv._CACHE == {}

    # Quiesce: the lease, the resolve settings, the clients and what they fetched all go.
    monkeypatch.setattr(enc_mod, "_encryption_service", object())
    hv._cache_put("k", {"secret": "x"})
    _scrub_wake_secrets()
    assert "MOTET_VAULT_AUTH_TOKEN" not in os.environ and "MOTET_VAULT_RESOLVE_URL" not in os.environ
    assert enc_mod._encryption_service is None and hv._CACHE == {}


def test_worker_quiesce_drops_identities_the_process_minted_for_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tenant snapshot is cloned into N seats; on dev-ec2 two clones shared one MCP client id
    (and its consumer group) and the second clone's first call took two minutes."""
    from motet.core.mcp import client as client_mod
    from motet.core.seat import worker as seat_worker
    from motet.core.workers import command_invoker, event_observer_manager as observer_mod

    lines: list[str] = []
    monkeypatch.setattr(seat_worker, "_log", lines.append)
    monkeypatch.setattr(seat_worker, "_mark", lambda line, **_: lines.append(line))
    monkeypatch.setattr(seat_worker.time, "sleep", lambda s: None)
    monkeypatch.setattr("motet.core.workers.parent_coordinator.shutdown_parent_coordination", lambda worker_id: None)
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "core_w1")
    monkeypatch.setattr(client_mod, "_global_motet_mcp_client", object())
    monkeypatch.setattr(command_invoker.new_global_invoker, "primary_node", object())
    monkeypatch.setattr(command_invoker.new_global_invoker, "_initialized", True)
    observer = object()
    manager = observer_mod.EventObserverManager()
    manager.observers.append(observer)
    manager.running = True
    monkeypatch.setattr(observer_mod, "_event_observer_manager", manager)
    seat_worker._quiesce_sockets()
    assert client_mod._global_motet_mcp_client is None
    assert command_invoker.new_global_invoker.primary_node is None
    assert observer_mod._event_observer_manager is None and manager.running is False
    assert seat_worker._saved_observers == [observer]  # re-registered on the wake
    dropped = next(line for line in lines if line.startswith("SNAPSHOT_UNSAFE_DROPPED"))
    assert {"mcp_client", "invoker_node", "event_observers"} <= set(dropped.split(" ", 1)[1].split(","))
    assert lines[-1] == "QUIESCED sockets_closed"


def test_apply_seat_writes_the_hosts_resolvers(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """The host names its resolvers in the wake payload; the guest's egress policy allows exactly those."""
    from motet.core.seat import entry

    conf = tmp_path / "resolv.conf"
    monkeypatch.setattr(entry, "RESOLV_CONF", conf)
    _apply_seat({"seat_id": "core_fc_acme_1", "worker_id": "core_fc_acme_1", "dns": ["172.31.0.2", " 172.31.0.3 "]})
    assert conf.read_text() == "nameserver 172.31.0.2\nnameserver 172.31.0.3\n"
    conf.write_text("nameserver 1.1.1.1\n")
    _apply_seat({"seat_id": "core_fc_acme_1", "worker_id": "core_fc_acme_1"})  # no dns named: the baked file stays
    assert conf.read_text() == "nameserver 1.1.1.1\n"


class _FakeRedisManager:
    def __init__(self) -> None:
        self.disconnected = 0

    async def disconnect_sockets(self) -> None:
        self.disconnected += 1


def test_a_worker_seat_quiesce_drops_a_client_reopened_during_its_wait(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    import motet.core.distributed.redis_manager as redis_manager
    from motet.core.seat import worker as seat_worker

    monkeypatch.setattr(redis_manager, "_redis_manager", _FakeRedisManager())
    monkeypatch.setattr("motet.core.workers.parent_coordinator.shutdown_parent_coordination", lambda wid: None)
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "core_w1")
    def _reopen_during_the_wait() -> bool:
        redis_manager._redis_manager = _FakeRedisManager()
        return True

    monkeypatch.setattr(
        "motet.core.workers.event_observer_manager.wait_dropped_consumer_closed", _reopen_during_the_wait
    )
    seat_worker._quiesce_sockets()
    assert redis_manager._redis_manager is None
    assert "SNAPSHOT_UNSAFE_REDROPPED redis_manager" in capsys.readouterr().out


def _quiet_worker_quiesce(monkeypatch: pytest.MonkeyPatch, seat_worker: Any, order: list) -> None:
    monkeypatch.setattr(seat_worker, "_log", order.append)
    monkeypatch.setattr(seat_worker, "_mark", lambda line, **_: order.append(line))
    monkeypatch.setattr("motet.core.workers.parent_coordinator.shutdown_parent_coordination", lambda wid: None)
    monkeypatch.setattr("motet.core.workers.worker_utils.get_worker_id", lambda: "core_w1")
    monkeypatch.setattr("motet.core.workers.event_observer_manager.take_saved_observers", lambda: [])
    monkeypatch.setattr(seat_worker, "settle_heap_for_snapshot", lambda log: order.append("HEAP_SETTLED"))


def test_a_worker_seat_quiesce_waits_for_the_observer_socket_to_close_before_it_settles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait is for the consumer's close, with its own bound, and its seconds are on the console."""
    from motet.core.seat import worker as seat_worker

    order: list = []
    _quiet_worker_quiesce(monkeypatch, seat_worker, order)
    monkeypatch.setattr(
        "motet.core.distributed.snapshot_state.reset_snapshot_unsafe", lambda: order.append("reset") or ["event_observers"]
    )
    for closed, word in ((True, "OBSERVERS_CLOSED"), (False, "OBSERVERS_CLOSE_TIMEOUT")):
        order.clear()
        monkeypatch.setattr(
            "motet.core.workers.event_observer_manager.wait_dropped_consumer_closed",
            lambda closed=closed: order.append("waited") or closed,
        )
        seat_worker._quiesce_sockets()
        assert order[:3] == ["reset", "SNAPSHOT_UNSAFE_DROPPED event_observers", "waited"]
        assert order[3].startswith(f"{word} seconds=")
        # The second drop names what it dropped again; then the heap, then the marker.
        assert order[4] == "reset" and order[5].startswith("SNAPSHOT_UNSAFE_REDROPPED event_observers threads=")
        assert order[6:] == ["HEAP_SETTLED", "QUIESCED sockets_closed"]


def test_a_worker_seat_quiesce_lets_a_starting_observer_thread_start_before_the_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An observer thread that starts its consumer after the drop would leave a pub/sub socket in the snapshot."""
    from motet.core.seat import worker as seat_worker
    from motet.core.workers.concurrency_primitives import WorkerEvent

    order: list = []
    _quiet_worker_quiesce(monkeypatch, seat_worker, order)
    monkeypatch.setattr("motet.core.distributed.snapshot_state.reset_snapshot_unsafe", lambda: order.append("reset") or [])
    started = WorkerEvent()

    def _start_late() -> None:
        order.append("consumer started")
        started.set()

    timer = threading.Timer(0.1, _start_late)
    monkeypatch.setattr(seat_worker, "_observers_started", [started])
    timer.start()
    seat_worker._quiesce_sockets()
    timer.join()
    assert order.index("consumer started") < order.index("reset")
    assert seat_worker._observers_started == []

    # One that never starts holds the quiesce for its bound only, and the console says so.
    order.clear()
    monkeypatch.setattr(seat_worker, "_observers_started", [WorkerEvent()])
    monkeypatch.setattr(seat_worker, "OBSERVER_START_WAIT_S", 0.01)
    seat_worker._quiesce_sockets()
    assert order[0] == "OBSERVERS_START_TIMEOUT seconds=0.01" and order[1] == "reset"


def test_the_observer_thread_marks_its_consumer_started(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from motet.core.seat import worker as seat_worker

    restored: list = []

    async def _start() -> None:
        restored.append("started")
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, loop.stop)  # the thread's run_forever ends, so the test leaves no thread

    monkeypatch.setattr(seat_worker, "_restore_event_observers", lambda observers: restored.append("restored"))
    monkeypatch.setattr("motet.core.workers.event_observer_manager.start_event_observers", _start)
    monkeypatch.setattr(seat_worker, "_observers_started", [])
    seat_worker._start_observers_background()
    (started,) = seat_worker._observers_started
    assert started.wait(5.0)
    assert restored == ["restored", "started"]


def test_apply_seat_moves_the_console_level_the_wake_names(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.observability import logging as motet_logging
    from motet.core.seat import entry

    levels: list = []
    monkeypatch.setattr(motet_logging, "set_console_level", levels.append)
    monkeypatch.setattr(entry, "_log", lambda msg: None)
    monkeypatch.delenv("MOTET_LOG_LEVEL", raising=False)
    _apply_seat({"seat_id": "core_fc_acme_1", "worker_id": "core_fc_acme_1", "log_level": "warning"})
    assert levels == ["WARNING"]
    assert os.environ["MOTET_LOG_LEVEL"] == "WARNING"


def test_apply_seat_keeps_the_level_when_the_wake_names_none(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.observability import logging as motet_logging

    levels: list = []
    monkeypatch.setattr(motet_logging, "set_console_level", levels.append)
    _apply_seat({"seat_id": "core_fc_acme_1", "worker_id": "core_fc_acme_1"})
    assert levels == []
