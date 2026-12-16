"""
Motet - Artifact RAG End-to-End Integration Test

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Exercises the file flow end to end across real Redis artifact storage,
    the HTTP embedding service and Valkey Search: indexing an upload, the
    Files section that lists it, core.search_artifacts finding its passage,
    and an attached file's text reaching the model through the attachment
    content stage, over streaming and non-streaming HTTP chat.

Dependencies:
    - pytest for Docker-backed integration execution
    - fastapi.testclient for HTTP upload/chat coverage
    - motet.core.artifacts for source and derived artifact storage
    - motet.core.embedding for sibling-server embedding calls
    - motet.core.commands.builtin.rag for indexing and retrieval commands
    - motet.core.orchestration.orchestrator for HTTP chat streaming through agent_turn
    - motet.core.orchestration.context (FilesContextProvider, AttachmentContentProvider)
    - motet.core.tools.builtin.search_artifacts for the agent's search

Usage:
    docker compose -f tests/docker-compose.test.yml --profile workers up -d embedding-server
    docker compose -f tests/docker-compose.test.yml run --rm \
      -e MOTET_EMBEDDING_TOPOLOGY=sibling \
      -e MOTET_EMBEDDING_ENDPOINT=http://embedding-server:8091 \
      test-runner python -m pytest tests/integration/test_artifact_rag_e2e.py -v

Notes:
    - The test skips when no embedding endpoint is configured or reachable.
    - The HTTP tests put their tenant and project in the catalog first
      (``provision_catalog_project``); the API refuses an unknown project.
    - The production-like HTTP test runs decorated command execution in-process
      to keep orchestration deterministic without requiring Taskiq workers.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from motet.core.artifacts import ArtifactKind, RedisArtifactStore, ScopedArtifactStore
from motet.core.distributed.redis_manager import get_sync_redis_client
from motet.core.embedding import create_embedding_service
from motet.core.commands.builtin import artifacts as artifact_commands
from motet.core.commands.builtin import derivation as derivation_commands
from motet.core.commands.builtin import rag as rag_commands
from motet.core.commands.command_data_classes import (
    DeriveUploadTextData,
    PrepareArtifactIndexData,
    RagRetrieveContextData,
)
from motet.core.orchestration.context.attachment_content import AttachmentContentProvider
from motet.core.orchestration.context.files_context import FilesContextProvider
from motet.core.orchestration.context.types import ContextPipelineState
from motet.core.rag import ArtifactChunkRepository
from motet.core.tools.builtin import search_artifacts
from motet.core.tools.citations import tool_sources
from motet.core.types import Message, Response
from motet.interfaces.http import create_app
from tests.fixtures.catalog_projects import provision_catalog_project


class _LoggerStub:
    def __getattr__(self, _name: str) -> Any:
        return lambda *args, **kwargs: None


def _parse_sse_events(body: str) -> list[dict[str, Any]]:
    """Parse the small subset of SSE frames used by the chat endpoint."""

    events: list[dict[str, Any]] = []
    current_event: str | None = None
    current_data: list[str] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            if current_event:
                payload = "\n".join(current_data)
                try:
                    data = json.loads(payload) if payload else {}
                except json.JSONDecodeError:
                    data = payload
                events.append({"event": current_event, "data": data})
            current_event = None
            current_data = []
            continue
        if line.startswith("event:"):
            current_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            current_data.append(line.split(":", 1)[1].strip())

    if current_event:
        payload = "\n".join(current_data)
        try:
            data = json.loads(payload) if payload else {}
        except json.JSONDecodeError:
            data = payload
        events.append({"event": current_event, "data": data})
    return events


def _wrapped(command_fn: Any) -> Any:
    """Return the undecorated command body when the command decorator is present."""

    return getattr(command_fn, "__wrapped__", command_fn)


def _require_embedding_endpoint() -> str:
    endpoint = os.getenv("MOTET_EMBEDDING_ENDPOINT", "").strip().rstrip("/")
    if not endpoint:
        pytest.skip("MOTET_EMBEDDING_ENDPOINT is required for artifact RAG E2E")
    try:
        urllib.request.urlopen(f"{endpoint}/healthz", timeout=5).read()
    except Exception as e:
        pytest.skip(f"Embedding endpoint is not reachable for artifact RAG E2E: {e}")
    return endpoint


@pytest.mark.integration
@pytest.mark.e2e
@pytest.mark.requires_redis
def test_text_artifact_is_indexed_listed_and_searched(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_embedding_endpoint()

    run_id = uuid.uuid4().hex
    tenant_id = f"tenant-rag-e2e-{run_id}"
    principal_id = f"principal-rag-e2e-{run_id}"
    project_id = "motet-rag-e2e"
    conversation_id = f"conversation-rag-e2e-{run_id}"
    service_name = f"artifact_store_rag_e2e_{run_id}"

    raw_store = RedisArtifactStore(service_name=service_name)
    scoped_store = ScopedArtifactStore(
        raw_store,
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
    )
    embedding_service = create_embedding_service(topology="sibling")
    repository = ArtifactChunkRepository(embedding_dim=embedding_service.get_embedding_dimension())

    cfg = SimpleNamespace(
        artifact_rag_enabled=True,
        artifact_rag_top_k=3,
        artifact_rag_similarity_threshold=0.0,
        artifact_rag_chunk_size=3200,
        artifact_rag_chunk_overlap=400,
        artifact_rag_token_budget=1200,
    )

    class _MotetStub:
        def __init__(self) -> None:
            self.tenant_id = tenant_id
            self.principal_id = principal_id
            self.project_id = project_id
            self.conversation_id = conversation_id
            self.task_id = f"task-{run_id}"
            self.command_id = f"command-{run_id}"
            self.stack = SimpleNamespace(config=cfg)
            self.artifact_store = scoped_store
            self.metadata: dict[str, Any] = {}
            self._worker_context = {"embedding_service": embedding_service}

        def log_fields(self, **extra: Any) -> dict[str, Any]:
            return {
                "tenant_id": self.tenant_id,
                "principal_id": self.principal_id,
                "project_id": self.project_id,
                "conversation_id": self.conversation_id,
                **extra,
            }

        def do(self, command: Any, data: Any) -> dict[str, Any]:
            assert command is rag_commands.rag_retrieve_context
            return _wrapped(rag_commands.rag_retrieve_context)(data)

    motet = _MotetStub()
    monkeypatch.setattr(rag_commands, "get_motet_context", lambda: motet)
    monkeypatch.setattr(search_artifacts, "get_motet_context_optional", lambda: motet)

    source_id = ""
    derived_id = ""
    try:
        source_id = scoped_store.put(
            payload=b"Original upload bytes for the Neptune launch archive.",
            content_type="text/plain",
            kind=ArtifactKind.USER_UPLOAD,
            metadata={
                "filename": "neptune-launch.txt",
                "conversation_id": conversation_id,
                "role": "user",
            },
            ttl_seconds=300,
        )
        derived_id = scoped_store.put(
            payload=(
                "The Neptune launch budget is 42 million credits. "
                "The approved launch window is dawn on Sol 12. "
                "Unrelated catering notes mention basil sandwiches."
            ),
            content_type="text/plain",
            kind=ArtifactKind.DERIVED_TEXT,
            source_artifact_id=source_id,
            metadata={
                "source_filename": "neptune-launch.txt",
                "conversation_id": conversation_id,
                "role": "user",
            },
            ttl_seconds=300,
        )

        index_result = _wrapped(rag_commands.prepare_artifact_index)(
            PrepareArtifactIndexData(
                source_artifact_id=source_id,
                derived_artifact_id=derived_id,
                force_reindex=True,
            )
        )
        assert index_result["chunks_indexed"] >= 1

        retrieve_result = _wrapped(rag_commands.rag_retrieve_context)(
            RagRetrieveContextData(
                query_text="What is the Neptune launch budget?",
                scope="conversation",
                conversation_id=conversation_id,
                role="user",
                top_k=3,
                token_budget=1200,
            )
        )
        assert retrieve_result["chunk_count"] >= 1
        assert "Neptune launch budget" in retrieve_result["chunks"][0]["content_text"]
        assert retrieve_result["chunks"][0]["source_artifact_id"] == source_id

        state = ContextPipelineState(messages=[Message(role="user", content="What is the Neptune launch budget?")])
        out = FilesContextProvider().apply(state, data=SimpleNamespace(), motet=motet, logger=_LoggerStub())

        assert out.context_info["files_total"] == 1
        assert [m.role for m in out.messages] == ["system", "system", "user"]
        listing = out.messages[1].content
        assert "neptune-launch.txt" in listing and source_id in listing and "this conversation" in listing

        found = search_artifacts.run({"query": "What is the Neptune launch budget?"})
        assert found["status"] == "ok" and found["scope"] == "principal"
        assert found["passages"][0]["artifact_id"] == source_id
        assert found["passages"][0]["this_conversation"] is True
        assert "42 million credits" in found["passages"][0]["text"]
        assert tool_sources("core.search_artifacts", found)[0]["artifact_id"] == source_id
    finally:
        if source_id:
            repository.delete_source_chunks(tenant_id=tenant_id, source_artifact_id=source_id)
        if derived_id:
            scoped_store.delete(derived_id)
        if source_id:
            scoped_store.delete(source_id)
        try:
            repository._redis.execute_command("FT.DROPINDEX", repository.index_name(tenant_id), "DD")
        except Exception:
            pass
        time.sleep(0.01)


@pytest.mark.integration
@pytest.mark.e2e
@pytest.mark.requires_redis
def test_another_persons_file_is_found_only_once_it_is_shared_with_the_project(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_embedding_endpoint()

    run_id = uuid.uuid4().hex
    tenant_id = f"tenant-rag-share-{run_id}"
    project_id = "motet-rag-share"
    service_name = f"artifact_store_rag_share_{run_id}"
    raw_store = RedisArtifactStore(service_name=service_name)
    embedding_service = create_embedding_service(topology="sibling")
    repository = ArtifactChunkRepository(embedding_dim=embedding_service.get_embedding_dimension())
    cfg = SimpleNamespace(artifact_rag_enabled=True, artifact_rag_top_k=3, artifact_rag_similarity_threshold=0.0,
                          artifact_rag_chunk_size=3200, artifact_rag_chunk_overlap=400, artifact_rag_token_budget=1200)

    def _motet(principal_id: str) -> Any:
        return SimpleNamespace(
            tenant_id=tenant_id, principal_id=principal_id, project_id=project_id,
            conversation_id=f"conv-{principal_id}-{run_id}", task_id=f"task-{run_id}", command_id=f"cmd-{run_id}",
            stack=SimpleNamespace(config=cfg), metadata={}, _worker_context={"embedding_service": embedding_service},
            artifact_store=ScopedArtifactStore(raw_store, tenant_id=tenant_id, principal_id=principal_id,
                                               project_id=project_id),
            log_fields=lambda **extra: dict(tenant_id=tenant_id, **extra),
            do=lambda command, data: _wrapped(rag_commands.rag_retrieve_context)(data),
        )

    bob, ada = _motet("bob"), _motet("ada")
    source_id = ""
    try:
        monkeypatch.setattr(rag_commands, "get_motet_context", lambda: bob)
        source_id = bob.artifact_store.put(
            payload=b"Team handbook", content_type="text/plain", kind=ArtifactKind.USER_UPLOAD,
            metadata={"filename": "team-handbook.txt", "conversation_id": bob.conversation_id, "role": "user"},
            ttl_seconds=300)
        derived_id = bob.artifact_store.put(
            payload="The Orion carry-over allowance is seventeen days per year for every team member.",
            content_type="text/plain", kind=ArtifactKind.DERIVED_TEXT, source_artifact_id=source_id,
            metadata={"source_filename": "team-handbook.txt", "conversation_id": bob.conversation_id, "role": "user"},
            ttl_seconds=300)
        assert _wrapped(rag_commands.prepare_artifact_index)(PrepareArtifactIndexData(
            source_artifact_id=source_id, derived_artifact_id=derived_id, force_reindex=True))["chunks_indexed"] >= 1

        monkeypatch.setattr(rag_commands, "get_motet_context", lambda: ada)
        monkeypatch.setattr(search_artifacts, "get_motet_context_optional", lambda: ada)
        query = {"query": "How many carry-over days does the Orion allowance give?"}
        assert search_artifacts.run(query)["passages"] == []  # bob's file is private

        repository.set_source_shared(tenant_id=tenant_id, source_artifact_id=source_id, shared=True)
        found = search_artifacts.run(query)["passages"]

        assert found and found[0]["artifact_id"] == source_id and found[0]["project_file"] is True
        assert "seventeen days" in found[0]["text"]
        files = repository.indexed_files(tenant_id=tenant_id, project_id=project_id, principal_id="ada")
        assert [(f.source_artifact_id, f.principal_id, f.shared) for f in files] == [(source_id, "bob", True)]

        repository.set_source_shared(tenant_id=tenant_id, source_artifact_id=source_id, shared=False)
        assert search_artifacts.run(query)["passages"] == []
    finally:
        if source_id:
            repository.delete_source_chunks(tenant_id=tenant_id, source_artifact_id=source_id)
        try:
            repository._redis.execute_command("FT.DROPINDEX", repository.index_name(tenant_id), "DD")
        except Exception:
            pass


@pytest.mark.integration
@pytest.mark.e2e
@pytest.mark.requires_redis
def test_http_upload_to_streaming_chat_answers_from_the_attached_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_embedding_endpoint()

    run_id = uuid.uuid4().hex
    tenant_id = f"tenant-rag-real-http-{run_id}"
    principal_id = f"principal-rag-real-http-{run_id}"
    project_id = "motet-rag-real-http"
    conversation_id = f"conversation-rag-real-http-{run_id}"
    service_name = f"artifact_store_rag_real_http_{run_id}"

    raw_store = RedisArtifactStore(service_name=service_name)
    scoped_store = ScopedArtifactStore(
        raw_store,
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
    )
    embedding_service = create_embedding_service(topology="sibling")
    repository = ArtifactChunkRepository(embedding_dim=embedding_service.get_embedding_dimension())
    redis_client = get_sync_redis_client(f"artifact_rag_real_http_{run_id}")
    created_artifact_ids: list[str] = []

    cfg = SimpleNamespace(
        artifact_rag_enabled=True,
        artifact_rag_index_on_derivation=True,
        artifact_rag_top_k=3,
        artifact_rag_similarity_threshold=0.0,
        artifact_rag_chunk_size=3200,
        artifact_rag_chunk_overlap=400,
        artifact_rag_token_budget=1200,
        artifact_rag_hybrid_enabled=True,
        artifact_rag_vector_weight=0.7,
        artifact_rag_lexical_weight=0.3,
        artifact_rag_candidate_multiplier=4,
        memory_backend="redis",
    )
    stack_holder: dict[str, Any] = {}

    class _InProcessInvoker:
        def execute_command(self, command: Any) -> dict[str, Any]:
            command_type = command.get_command_type()

            result = command._do_execute(self._worker_context())
            data = result.get("data") if isinstance(result, dict) else None
            if command_type == "core.create_artifact" and isinstance(data, dict):
                artifact_id = str(data.get("artifact_id") or "")
                if artifact_id:
                    created_artifact_ids.append(artifact_id)
            elif command_type == "core.derive_upload_text" and isinstance(data, dict):
                artifact_id = str(data.get("id") or "")
                if artifact_id:
                    created_artifact_ids.append(artifact_id)
            return {"status": "completed", "result": result}

        def _worker_context(self) -> dict[str, Any]:
            stack = stack_holder.get("stack") or SimpleNamespace(config=cfg, tool_registry=None)
            return {
                "redis": redis_client,
                "distributed_invoker": self,
                "embedding_service": embedding_service,
                "stack": stack,
                "tool_registry": getattr(stack, "tool_registry", None),
                "memory_manager": getattr(stack, "memory", None),
                "event_bus": getattr(stack, "event_bus", None),
                "observer_manager": getattr(stack, "observer_manager", None),
            }

    in_process_invoker = _InProcessInvoker()

    def _attachment_mock_response(messages: list[Any]) -> str:
        texts: list[str] = []
        for message in messages:
            texts.append(str(getattr(message, "content", "") or ""))
            for part in list(getattr(message, "content_parts", None) or []):
                text = getattr(part, "text", None)
                if isinstance(text, str):
                    texts.append(text)
        joined = "\n".join(texts)
        if "Orion risk register" in joined and "escrow rotation every 30 days" in joined:
            return (
                "The uploaded Orion risk register requires escrow rotation every 30 days. "
                "Citation: orion-risk-register.txt."
            )
        return "The attached file did not reach the model."

    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    monkeypatch.setenv("MOTET_MODEL_PROVIDER", "mock")
    monkeypatch.setenv("MOTET_MODEL_NAME", "mock-small")
    monkeypatch.setenv("MOTET_ARTIFACT_RAG_ENABLED", "true")
    monkeypatch.setenv("MOTET_ARTIFACT_RAG_INDEX_ON_DERIVATION", "true")
    monkeypatch.setattr("motet.core.artifacts.get_artifact_store", lambda: raw_store)
    monkeypatch.setattr("motet.core.media.derivation_service.get_artifact_store", lambda: raw_store)
    monkeypatch.setattr("motet.core.workers.global_invoker.execute_command", in_process_invoker.execute_command)
    # motet.dispatch routes and enqueues its children in the caller: run them here instead.
    monkeypatch.setattr(
        "motet.core.commands.context.MotetContext._route_and_enqueue",
        lambda self, children: [in_process_invoker.execute_command(child) and str(child.command_id)
                                for child in children],
    )
    monkeypatch.setattr(
        "motet.core.models.adapters.providers.mock._mock_response",
        _attachment_mock_response,
    )

    import motet.core.stack as core_module

    original_stack_cls = core_module.MotetStack

    def _tracked_stack(config: Any) -> Any:
        for key, value in vars(cfg).items():
            if hasattr(config, key):
                setattr(config, key, value)
        config.model_provider = "mock"
        config.model_name = "mock-small"
        stack = original_stack_cls(config)
        stack_holder["stack"] = stack
        return stack

    monkeypatch.setattr(core_module, "MotetStack", _tracked_stack)

    provision_catalog_project(tenant_id, project_id)
    app = create_app()
    headers = {
        "X-Principal-Id": principal_id,
        "X-Tenant-Id": tenant_id,
        "X-Project-Id": project_id,
    }
    source_id = ""
    try:
        with TestClient(app) as client:
            upload = client.post(
                "/api/v1/artifacts",
                headers=headers,
                params={"kind": "user_upload", "conversation_id": conversation_id},
                files={
                    "file": (
                        "orion-risk-register.txt",
                        (
                            "The Orion risk register says the required mitigation is "
                            "escrow rotation every 30 days. Catering notes mention mint tea."
                        ).encode("utf-8"),
                        "text/plain",
                    )
                },
            )
            assert upload.status_code == 200, upload.text
            source_id = upload.json()["artifact_id"]

            status = client.get(
                "/api/v1/artifacts/indexing-status",
                headers=headers,
                params=[("artifact_id", source_id)],
            )
            assert status.status_code == 200, status.text
            items = status.json()["items"]
            assert items and items[0]["summary"] == "indexed"
            assert items[0]["total_chunks_indexed"] >= 1

            with client.stream(
                "POST",
                "/api/v1/chat",
                headers=headers,
                json={
                    "messages": [
                        {
                            "role": "user",
                            "content": "What mitigation does the uploaded Orion document require?",
                            "attachments": [
                                {
                                    "artifact_id": source_id,
                                    "filename": "orion-risk-register.txt",
                                    "content_type": "text/plain",
                                    "bytes": 128,
                                }
                            ],
                        }
                    ],
                    "conversation_id": conversation_id,
                    "stream": True,
                    "overrides": {
                        "model_provider": "mock",
                        "model_name": "mock-small",
                    },
                },
            ) as chat:
                assert chat.status_code == 200, chat.text
                assert "text/event-stream" in chat.headers.get("content-type", "")
                events = _parse_sse_events(chat.read().decode("utf-8"))

        token_text = "".join(
            event["data"].get("t", "")
            for event in events
            if event["event"] == "token" and isinstance(event["data"], dict)
        )
        end_events = [event for event in events if event["event"] == "end"]

        assert any(
            event["event"] == "agent_turn_start"
            and isinstance(event["data"], dict)
            and event["data"].get("agent_id") == "core.default"
            for event in events
        )
        assert "escrow rotation every 30 days" in token_text
        assert "Citation: orion-risk-register.txt" in token_text
        assert end_events
        assert end_events[-1]["data"].get("content")
        # The mock model reads no files, so the turn cites none.
        assert end_events[-1]["data"].get("citations") == []
    finally:
        for artifact_id in reversed(created_artifact_ids):
            scoped_store.delete(artifact_id)
        if source_id:
            repository.delete_source_chunks(tenant_id=tenant_id, source_artifact_id=source_id)
        try:
            repository._redis.execute_command("FT.DROPINDEX", repository.index_name(tenant_id), "DD")
        except Exception:
            pass
        try:
            redis_client.close()
        except Exception:
            pass
        time.sleep(0.01)


@pytest.mark.integration
@pytest.mark.e2e
@pytest.mark.requires_redis
def test_http_upload_to_chat_puts_the_attached_file_in_the_message(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_embedding_endpoint()

    run_id = uuid.uuid4().hex
    tenant_id = f"tenant-rag-http-{run_id}"
    principal_id = f"principal-rag-http-{run_id}"
    project_id = "motet-rag-http"
    conversation_id = f"conversation-rag-http-{run_id}"
    service_name = f"artifact_store_rag_http_{run_id}"

    raw_store = RedisArtifactStore(service_name=service_name)
    scoped_store = ScopedArtifactStore(
        raw_store,
        tenant_id=tenant_id,
        principal_id=principal_id,
        project_id=project_id,
    )
    embedding_service = create_embedding_service(topology="sibling")
    repository = ArtifactChunkRepository(embedding_dim=embedding_service.get_embedding_dimension())
    created_artifact_ids: list[str] = []
    captured_context_info: dict[str, Any] = {}

    cfg = SimpleNamespace(
        artifact_rag_enabled=True,
        artifact_rag_index_on_derivation=True,
        artifact_rag_top_k=3,
        artifact_rag_similarity_threshold=0.0,
        artifact_rag_chunk_size=3200,
        artifact_rag_chunk_overlap=400,
        artifact_rag_token_budget=1200,
        artifact_rag_hybrid_enabled=True,
        artifact_rag_vector_weight=0.7,
        artifact_rag_lexical_weight=0.3,
        artifact_rag_candidate_multiplier=4,
    )

    class _MotetStub:
        def __init__(self) -> None:
            self.tenant_id = tenant_id
            self.principal_id = principal_id
            self.project_id = project_id
            self.conversation_id = conversation_id
            self.task_id = f"task-{run_id}"
            self.command_id = f"command-{run_id}"
            self.stack = SimpleNamespace(config=cfg)
            self.artifact_store = scoped_store
            self._worker_context = {"embedding_service": embedding_service}

        def resolve_conversation_id(self, requested: str | None = None) -> str:
            return requested or self.conversation_id

        def log_fields(self, **extra: Any) -> dict[str, Any]:
            return {
                "tenant_id": self.tenant_id,
                "principal_id": self.principal_id,
                "project_id": self.project_id,
                "conversation_id": self.conversation_id,
                **extra,
            }

        def do(self, command: Any, data: Any) -> dict[str, Any]:
            assert command is rag_commands.rag_retrieve_context
            return _wrapped(rag_commands.rag_retrieve_context)(data)

        def dispatch(self, commands: list[Any]) -> list[str]:
            task_ids: list[str] = []
            for child in commands:
                command_type = child.get_command_type()
                if command_type.endswith("derive_upload_text"):
                    assert isinstance(child.data, DeriveUploadTextData)
                    result = _wrapped(derivation_commands.derive_upload_text)(child.data)
                    derived_id = str(result.get("id") or "")
                    if derived_id:
                        created_artifact_ids.append(derived_id)
                elif command_type.endswith("prepare_artifact_index"):
                    _wrapped(rag_commands.prepare_artifact_index)(child.data)
                task_ids.append(f"task-{command_type}-{len(task_ids)}")
            return task_ids

    motet = _MotetStub()

    def _execute_command(command: Any) -> dict[str, Any]:
        command_type = command.get_command_type()
        if not command_type.endswith("create_artifact"):
            raise AssertionError(f"Unexpected command from upload API: {command_type}")
        result = _wrapped(artifact_commands.create_artifact)(command.data)
        artifact_id = str(result.get("artifact_id") or "")
        if artifact_id:
            created_artifact_ids.append(artifact_id)
        return {"status": "completed", "result": {"status": "success", "data": result}}

    class _FakeMotetStack:
        def __init__(self, config: Any) -> None:
            self.config = config
            for key, value in vars(cfg).items():
                setattr(self.config, key, value)

        async def chat(self, messages: list[Message], context: dict[str, Any] | None = None) -> Response:
            core_messages = [
                Message(role=getattr(message, "role", "user"), content=getattr(message, "content", ""),
                        attachments=getattr(message, "attachments", None))
                for message in messages
            ]
            state = ContextPipelineState(messages=core_messages)
            prepared = AttachmentContentProvider().apply(
                state, data=SimpleNamespace(context=context or {}), motet=motet, logger=_LoggerStub(),
            )
            captured_context_info.update(prepared.context_info)
            context_text = "\n".join(
                part.text
                for part in (prepared.messages[0].content_parts or [])
                if getattr(part, "type", None) == "text"
            )
            return Response(content=f"Prepared context:\n{context_text}")

    monkeypatch.setenv("MOTET_ALLOW_INSECURE_PRINCIPAL_HEADERS", "true")
    monkeypatch.setattr(artifact_commands, "get_motet_context", lambda: motet)
    monkeypatch.setattr(derivation_commands, "get_motet_context", lambda: motet)
    monkeypatch.setattr(rag_commands, "get_motet_context", lambda: motet)
    monkeypatch.setattr("motet.core.media.derivation_service.get_artifact_store", lambda: raw_store)
    monkeypatch.setattr("motet.core.workers.global_invoker.execute_command", _execute_command)
    monkeypatch.setattr("motet.core.stack.MotetStack", _FakeMotetStack)

    provision_catalog_project(tenant_id, project_id)
    app = create_app()
    headers = {
        "X-Principal-Id": principal_id,
        "X-Tenant-Id": tenant_id,
        "X-Project-Id": project_id,
    }
    source_id = ""
    try:
        with TestClient(app) as client:
            upload = client.post(
                "/api/v1/artifacts",
                headers=headers,
                params={"kind": "user_upload", "conversation_id": conversation_id},
                files={
                    "file": (
                        "orion-risk-register.txt",
                        (
                            "The Orion risk register says the mitigation is escrow rotation "
                            "every 30 days. Catering notes mention mint tea."
                        ).encode("utf-8"),
                        "text/plain",
                    )
                },
            )
            assert upload.status_code == 200, upload.text
            source_id = upload.json()["artifact_id"]

            chat = client.post(
                "/api/v1/chat",
                headers=headers,
                json={
                    "messages": [
                        {
                            "role": "user",
                            "content": "What mitigation does the Orion uploaded document require?",
                            "attachments": [
                                {
                                    "artifact_id": source_id,
                                    "filename": "orion-risk-register.txt",
                                    "content_type": "text/plain",
                                    "bytes": 120,
                                }
                            ],
                        }
                    ],
                    "conversation_id": conversation_id,
                    "stream": False,
                },
            )
            assert chat.status_code == 200, chat.text

        chat_body = chat.json()
        body = chat_body["content"]
        assert captured_context_info["attachments_whole"] == [source_id]
        assert "<attachment " in body and "filename='orion-risk-register.txt'" in body
        assert "Orion risk register" in body
        assert "escrow rotation every 30 days" in body
    finally:
        for artifact_id in reversed(created_artifact_ids):
            scoped_store.delete(artifact_id)
        if source_id:
            repository.delete_source_chunks(tenant_id=tenant_id, source_artifact_id=source_id)
        try:
            repository._redis.execute_command("FT.DROPINDEX", repository.index_name(tenant_id), "DD")
        except Exception:
            pass
