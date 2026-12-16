"""
Motet - Artifact answers evaluation: the in-stack operations

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-30

Description:
    Everything the artifact answers evaluation does on a running stack,
    through the platform invoker and the stack's artifact store, the way the
    memory evaluation's layer 2 and the latency bench drive turns:

      - ``derive_once``: uploads a corpus file once and runs the real
        ``core.derive_upload_text`` (PDF pages through vision OCR), then
        keeps the derived text in a local cache keyed by the file's hash, so
        later runs do not pay for OCR again; when the derivation fails on a
        PDF (a finding the report records) the stack's own text-layer
        extraction stands in;
      - ``upload``: stores a copy of a file as a person's upload in a
        conversation, with the cached derived text linked to it as the
        derivation would, and runs ``core.prepare_artifact_index`` on it as
        that person (the stack's embedding server, its strategies, its
        timeouts);
      - ``turn``: one real ``agent_turn`` with the message's attachments and
        a pinned model, reduced to a ``TurnRecord``;
      - ``forget_chat`` and ``cleanup``: chats marked "don't remember" so
        long-term memory does not carry answers between scenarios, and every
        artifact the run stored deleted (which drops its chunks).

Dependencies:
    - motet.core.workers.command_invoker: dispatching commands as a person
    - motet.core.artifacts: the stack's artifact store, scoped to a person
    - motet.core.conversations: binding a chat and switching off its memory

Usage:
    world = World(tenant_id="acme", project_id="default", cache_dir=Path("results/derived"))
    text = world.derive_once(corpus.file("master-services-agreement.pdf"))
    upload = world.upload(person, conversation_id, corpus_file, text)
    record = world.turn(person, conversation_id, "What is the cap?", [upload], provider, model)

Notes:
    - Runs inside a stack container that holds the platform's Valkey URL,
      vault key and artifact store settings (``motet-api`` on the local dev
      stack).
    - Copies carry the derived text of the real derivation, so indexing and
      retrieval see what production sees; only the OCR call is reused.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from tests.evaluation.artifact_answers.corpus import CorpusFile
from tests.evaluation.artifact_answers.scoring import TurnRecord

ARTIFACT_TTL_SECONDS = 2 * 24 * 3600


@dataclass
class Upload:
    filename: str
    content_type: str
    size: int
    source_id: str
    derived_id: Optional[str]
    chunks_indexed: Optional[int]
    index_seconds: float
    index_error: Optional[str] = None

    def attachment(self) -> Dict[str, Any]:
        return {"artifact_id": self.source_id, "filename": self.filename, "content_type": self.content_type,
                "bytes": self.size}


def _unwrap(result: Any) -> Dict[str, Any]:
    """The command's data from an invoker result, or raise with its error."""
    if not isinstance(result, dict):
        raise RuntimeError(f"unexpected result {str(result)[:200]}")
    if result.get("status") not in ("completed", "success"):
        raise RuntimeError(f"status {result.get('status')!r}: {str(result.get('error'))[:300]}")
    envelope = result.get("result") if isinstance(result.get("result"), dict) else result
    if envelope.get("status") not in (None, "success", "completed"):
        raise RuntimeError(f"envelope {envelope.get('status')!r}: {str(envelope.get('error'))[:300]}")
    data = envelope.get("data")
    return data if isinstance(data, dict) else {}


class World:
    """One tenant and project on a running stack."""

    def __init__(self, *, tenant_id: str, project_id: str, cache_dir: Path, timeout_seconds: int = 600) -> None:
        from motet.core.artifacts import get_artifact_store
        from motet.core.workers.command_invoker import new_global_invoker

        self.tenant_id = tenant_id
        self.project_id = project_id
        self.cache_dir = cache_dir
        self.timeout_seconds = timeout_seconds
        self.invoker = new_global_invoker
        self.invoker.initialize()
        self.raw_store = get_artifact_store()
        self.stored: List[tuple] = []  # (principal_id, artifact_id)
        self.derivation_errors: Dict[str, str] = {}  # filename to why the real derivation failed

    # --- people and chats -----------------------------------------------------------------------------------

    def store_for(self, principal_id: str) -> Any:
        from motet.core.artifacts.scoped_store import ScopedArtifactStore

        return ScopedArtifactStore(self.raw_store, tenant_id=self.tenant_id, principal_id=principal_id,
                                   project_id=self.project_id)

    def forget_chat(self, principal_id: str, conversation_id: str) -> None:
        """Bind the chat to the person and switch off its long-term memory before its first turn."""
        from motet.core.conversations.ownership import authorize_conversation_access_sync
        from motet.core.conversations.registry import set_memory_extraction_sync

        authorize_conversation_access_sync(project_id=self.project_id, tenant_id=self.tenant_id,
                                           principal_id=principal_id, conversation_id=conversation_id,
                                           bind_if_unclaimed=True)
        set_memory_extraction_sync(self.project_id, self.tenant_id, principal_id, conversation_id, False,
                                   create=True, agent_id="core.default", surface_id="artifact-answers-eval")

    def _execute(self, command: Any) -> Dict[str, Any]:
        return _unwrap(self.invoker.execute_command(command))

    # --- derivation, once per file ---------------------------------------------------------------------------

    def derive_once(self, item: CorpusFile, *, ocr_provider: Optional[str] = None,
                    ocr_model: Optional[str] = None) -> str:
        """The file's derived text from the real derivation, cached by content hash and OCR model."""
        from motet.core.artifacts import ArtifactKind
        from motet.core.commands.builtin.derivation import derive_upload_text
        from motet.core.commands.command_data_classes import DeriveUploadTextData

        digest = hashlib.sha256(item.data).hexdigest()[:16]
        tag = f"{ocr_provider or 'default'}-{ocr_model or 'default'}".replace("/", "_")
        path = self.cache_dir / f"{item.filename}.{digest}.{tag}.txt"
        if path.exists() and path.stat().st_size:
            return path.read_text(encoding="utf-8")
        if path.with_suffix(".textlayer.txt").exists() and path.with_suffix(".textlayer.txt").stat().st_size:
            self.derivation_errors[item.filename] = "cached: the real derivation failed on an earlier run"
            return path.with_suffix(".textlayer.txt").read_text(encoding="utf-8")
        principal_id = f"aeval-derive-{uuid.uuid4().hex[:8]}"
        store = self.store_for(principal_id)
        source_id = store.put(payload=item.data, content_type=item.content_type, kind=ArtifactKind.USER_UPLOAD,
                              metadata={"filename": item.filename, "role": "user"},
                              ttl_seconds=ARTIFACT_TTL_SECONDS)
        self.derivation_errors.pop(item.filename, None)
        try:
            data = self._execute(derive_upload_text(
                task_id=f"aeval-derive-{uuid.uuid4().hex[:8]}",
                data=DeriveUploadTextData(source_artifact_id=source_id, model_provider=ocr_provider,
                                          model_name=ocr_model),
                conversation_id="", timeout_seconds=self.timeout_seconds,
                tenant_id=self.tenant_id, project_id=self.project_id, principal_id=principal_id,
            ))
            derived_id = str(data.get("id") or "")
            if not derived_id:
                raise RuntimeError(f"derivation of {item.filename} made no text: {data}")
            text = store.get(derived_id)
            text = text.decode("utf-8") if isinstance(text, bytes) else str(text or "")
        except Exception as exc:  # noqa: BLE001 - a failed derivation is a finding; the run continues on the text layer
            if item.content_type != "application/pdf":
                raise
            from motet.core.media.text_extraction import extract_text_from_bytes

            self.derivation_errors[item.filename] = f"{type(exc).__name__}: {str(exc)[:300]}"
            print(f"derivation of {item.filename} failed ({self.derivation_errors[item.filename][:160]}); "
                  "using the stack's text-layer extraction", flush=True)
            text = extract_text_from_bytes(item.data, item.content_type)
            path = path.with_suffix(".textlayer.txt")
        finally:
            for meta in store.list(source_artifact_id=source_id, limit=50):
                store.delete(meta.id)
            store.delete(source_id)
        if not text.strip():
            # An empty derivation (lost OCR, a scan with no text layer) is never cached: the next run derives again.
            self.derivation_errors.setdefault(item.filename, "derivation produced no text")
            return text
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return text

    # --- uploads -----------------------------------------------------------------------------------------------

    def upload(self, principal_id: str, conversation_id: str, item: CorpusFile, derived_text: str) -> Upload:
        """A copy of the file as the person's upload in the chat, with its derived text, indexed as them."""
        from motet.core.artifacts import ArtifactKind
        from motet.core.commands.builtin.rag import prepare_artifact_index
        from motet.core.commands.command_data_classes import PrepareArtifactIndexData

        store = self.store_for(principal_id)
        metadata = {"filename": item.filename, "conversation_id": conversation_id, "role": "user"}
        source_id = store.put(payload=item.data, content_type=item.content_type, kind=ArtifactKind.USER_UPLOAD,
                              metadata=metadata, ttl_seconds=ARTIFACT_TTL_SECONDS)
        self.stored.append((principal_id, source_id))
        derived_id = store.put(payload=derived_text, content_type="text/plain", kind=ArtifactKind.DERIVED_TEXT,
                               source_artifact_id=source_id,
                               metadata={"source_filename": item.filename, "conversation_id": conversation_id,
                                         "role": "user", "derivation_method": "artifact_answers_eval_copy"},
                               ttl_seconds=ARTIFACT_TTL_SECONDS)
        self.stored.append((principal_id, derived_id))
        t0 = time.perf_counter()
        chunks: Optional[int] = None
        error: Optional[str] = None
        try:
            data = self._execute(prepare_artifact_index(
                task_id=f"aeval-index-{uuid.uuid4().hex[:8]}",
                data=PrepareArtifactIndexData(source_artifact_id=source_id, derived_artifact_id=derived_id,
                                              force_reindex=True),
                conversation_id=conversation_id, timeout_seconds=self.timeout_seconds,
                tenant_id=self.tenant_id, project_id=self.project_id, principal_id=principal_id,
            ))
            chunks = int(data.get("chunks_indexed") or 0)
        except Exception as exc:  # noqa: BLE001 - an indexing failure is a finding, recorded on the upload
            error = f"{type(exc).__name__}: {str(exc)[:300]}"
        return Upload(filename=item.filename, content_type=item.content_type, size=len(item.data),
                      source_id=source_id, derived_id=derived_id, chunks_indexed=chunks,
                      index_seconds=round(time.perf_counter() - t0, 2), index_error=error)

    # --- turns ------------------------------------------------------------------------------------------------

    def turn(self, principal_id: str, conversation_id: str, text: str, attachments: List[Upload],
             provider: str, model: str, conversation_files: List[str]) -> TurnRecord:
        from motet.core.commands.command_data_classes import AgentTurnData
        from motet.core.orchestration.turn.agent_turn import agent_turn

        message: Dict[str, Any] = {"role": "user", "content": text}
        if attachments:
            message["attachments"] = [upload.attachment() for upload in attachments]
        cmd = agent_turn(
            task_id=f"aeval-{uuid.uuid4().hex[:12]}",
            data=AgentTurnData(agent_id="core.default", messages=[message],
                               overrides={"model_provider": provider, "model_name": model}),
            conversation_id=conversation_id, timeout_seconds=self.timeout_seconds,
            tenant_id=self.tenant_id, project_id=self.project_id, principal_id=principal_id,
        )
        t0 = time.perf_counter()
        try:
            data = _unwrap(self.invoker.execute_command(cmd))
        except Exception as exc:  # noqa: BLE001 - a failed turn is a failed case, reported
            return TurnRecord(error=f"{type(exc).__name__}: {exc}"[:400], seconds=round(time.perf_counter() - t0, 2),
                              conversation_files=list(conversation_files))
        return parse_turn(data, seconds=time.perf_counter() - t0, conversation_files=conversation_files)

    # --- cleanup ----------------------------------------------------------------------------------------------

    def cleanup(self) -> int:
        """Delete every artifact this run stored (each delete drops its chunks)."""
        deleted = 0
        for principal_id, artifact_id in reversed(self.stored):
            try:
                if self.store_for(principal_id).delete(artifact_id):
                    deleted += 1
            except Exception as exc:  # noqa: BLE001 - cleanup continues; the TTL removes what is left
                print(f"cleanup: {artifact_id}: {type(exc).__name__}: {exc}")
        self.stored.clear()
        return deleted


def parse_turn(data: Dict[str, Any], *, seconds: float, conversation_files: List[str]) -> TurnRecord:
    """A ``TurnRecord`` from a finished ``agent_turn``'s data."""
    loop = data.get("result") if isinstance(data.get("result"), dict) else {}
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    tools = [str(row.get("tool_name")) for row in (loop.get("tool_summaries") or []) if isinstance(row, dict)]
    calls = loop.get("iterations_used")
    cost = data.get("cost_usd")
    record = TurnRecord(
        response=str(data.get("final_response") or loop.get("final_response") or ""),
        tools=tools,
        model_calls=int(calls) if isinstance(calls, int) else None,
        cost_usd=float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None,
        input_tokens=usage.get("prompt_tokens"),
        cached_input_tokens=usage.get("cache_read_tokens"),
        output_tokens=usage.get("completion_tokens"),
        seconds=round(seconds, 2),
        citations=[{"file": c.get("file"), "page": c.get("page"), "cited": bool(c.get("cited"))}
                   for c in (data.get("citations") or []) if isinstance(c, dict)],
        conversation_files=list(conversation_files),
    )
    if data.get("stop_reason") == "error":
        record.error = f"stop_reason error: {record.response[:200]}"
    return record
