"""
Motet - Project delete tests: the purge of a disabled project

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-10

Description:
    ``delete_project`` refuses the default project, an unknown one and an
    active one. A purge deletes the project's keys (memory, term index,
    checkpoints, project and person bundle state, file listings), its
    conversations' keys, registry and ownership rows, its vectors, files,
    vault rows, Lockbox records, handler queues and MCP person views, and
    leaves another project's (one whose id is a prefix of it, one named
    ``owner``) alone; the catalog row goes last. A step that fails leaves
    the project in the catalog with ``deleted`` false, the other steps
    still run, and a second run finishes it, with the conversations the
    first run found. The change-log keys chosen are exactly the project's.
    The catalog step deletes by tenant and project in one transaction and
    moves the projections' revisions.

Dependencies:
    - motet.core.tenancy.project_purge: the delete under test
    - tests.fixtures.memory_redis.MemoryRedis: the tenant's and the platform's keys

Usage:
    pytest tests/unit/core/test_project_delete.py -q

Notes:
    - The catalog, the records database and the seat backend are fakes;
      their SQL and calls are checked here, their effect in their own tests.
"""

from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from motet.core.tenancy import project_purge
from motet.core.tenancy.project_purge import ProjectDeleteRefused, delete_project, project_change_log_keys
from tests.fixtures.memory_redis import MemoryRedis

T, P = "acme", "research"


class _Registry:
    def __init__(self, projects: Dict[str, str]) -> None:
        self.projects = dict(projects)
        self.deleted: List[str] = []

    def get_project(self, tenant_id: str, project_id: str) -> Any:
        from motet.core.tenancy.tenant_registry import ProjectNotFoundError

        if project_id not in self.projects:
            raise ProjectNotFoundError(project_id)
        return SimpleNamespace(id=project_id, status=self.projects[project_id])

    def delete_project(self, tenant_id: str, project_id: str) -> None:
        self.projects.pop(project_id)
        self.deleted.append(project_id)


class _Artifacts:
    def __init__(self, stuck: tuple = ()) -> None:
        self.live = {"a1", "a2", "other"}
        self.stuck = set(stuck)

    def delete(self, *, artifact_id: str, tenant_id: str, project_id: str) -> bool:
        if artifact_id in self.stuck:
            return False
        self.live.discard(artifact_id)
        return True

    def get_metadata(self, artifact_id: str, tenant_id: str, principal_id: Any, project_id: str) -> Any:
        return {"id": artifact_id} if artifact_id in self.live else None


class _Vault:
    def __init__(self) -> None:
        self.ids = [f"oauth:tokens:github:{T}:{P}:ada", f"lockbox:entry:aws:{T}:{P}:ada", f"lockbox:org:jira:{T}:{P}",
                    f"oauth:tokens:github:{T}:{P}x:ada", f"oauth:tokens:github:{T}:default:ada", "tenant:kek"]
        self.deleted: List[str] = []

    def list_ids(self, homes: Any) -> List[Any]:
        return [(T, i) for i in self.ids if i not in self.deleted]

    def delete(self, home: str, credential_id: str) -> bool:
        self.deleted.append(credential_id)
        return True


def _seed(redis: MemoryRedis) -> None:
    for key in (f"mem:{P}:f1", f"mem:{P}:idx:global", f"tidx:{P}:fact:t:h1", f"turn_checkpoint:{T}:{P}:c1",
                f"workflow_checkpoint:{T}:{P}:r1", f"workflow_control:{T}:{P}:r1", f"workflow_checkpoint:paused:{P}",
                f"bundle_state:shop:p:{P}:cart", f"bundle_state:shop:u:{P}:ada:cart", "conversation:c1:transcript_seq",
                "conv:children:c1", "bundle_state:shop:c:c1:draft",
                # another project's, and keys that share words with it
                f"mem:{P}x:f1", "mem:owner:f1", "mem:default:f1", f"turn_checkpoint:{T}:default:c9",
                "bundle_state:shop:p:default:cart", "conversation:c9:transcript_seq", "conv:children:c9",
                "conv:owner:owner:c9", "conv:owner:ada"):
        redis.set(f"{T}:{key}", "v")
    redis.hset(f"{T}:conv:{P}:ada", "c1", "{}")
    redis.set(f"{T}:conv:owner:{P}:c1", "ada")
    redis.sadd(f"{T}:idx:art:tenant:{T}:project:{P}:kind:upload", "a1", "a2")
    redis.sadd(f"{T}:idx:art:tenant:{T}:project:default:kind:upload", "other")
    redis.zadd(f"{T}:memory:summary_due", {json.dumps([P, "ada", "c1", ""], separators=(",", ":")): 1.0,
                                           json.dumps(["default", "ada", "c9", ""], separators=(",", ":")): 2.0})
    redis.sadd(f"{T}:handlers:projects:shop:review", P, "default")
    redis.rpush(f"{T}:handlers:queue:shop:review:{P}", "e1")
    redis.hset(f"{T}:mcp:tools_person:github", mapping={f"{P}|ada": "[]", "default|ada": "[]"})
    sep = "\x1f"
    redis.hset(f"{T}:lockbox:uses", mapping={sep.join(("aws", P, "ada", "conversation:c1")): "{}",
                                            sep.join(("aws", "default", "ada", "conversation:c9")): "{}"})


@pytest.fixture()
def world(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    redis = MemoryRedis()
    _seed(redis)
    registry = _Registry({P: "disabled", "default": "active", "live": "active"})
    vault = _Vault()
    seen: Dict[str, Any] = {"discarded": [], "marked": [], "vectors": [], "own_deleted": [], "listing": [
        {"id": "c1", "owner_id": "ada"}]}
    monkeypatch.setattr("motet.core.tenancy.tenant_registry.TenantRegistry", lambda: registry)
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.wake_if_asleep", lambda tid: None)
    monkeypatch.setattr("motet.core.tenancy.tenant_purge._final_ingest", lambda tid: {"status": "success"})
    monkeypatch.setattr(project_purge, "_catalog", lambda tid, pid: {"rows": {"catalog.schedules": 1},
                                                                     "service_account_refs": ["sa1"],
                                                                     "schedule_ids": ["s1"]})
    monkeypatch.setattr(project_purge, "_records", lambda tid, pid, ids, owners: {
        "change_log": len(project_change_log_keys([f"mem:{pid}:f1", "mem:default:f1"], tid, pid, ids, owners))})
    monkeypatch.setattr("motet.core.conversations.registry.list_project_conversations_sync",
                        lambda pid, tid, limit=None: (list(seen["listing"]), False))
    monkeypatch.setattr("motet.core.distributed.seats.workspace_tombstones.mark_conversations_deleted",
                        lambda tid, ids: seen["marked"].append(list(ids)))
    monkeypatch.setattr("motet.core.distributed.seats.tenant.discard_conversation_workspaces",
                        lambda *, tenant_id, conversation_ids: seen["discarded"].append(conversation_ids)
                        or {"discarded": ["ws1"]})
    monkeypatch.setattr("motet.core.distributed.seats.own_workspaces.all_workspaces", lambda tid: {
        "w1": SimpleNamespace(id="w1", project_id=P), "w2": SimpleNamespace(id="w2", project_id="default")})
    monkeypatch.setattr("motet.core.distributed.seats.own_workspaces.delete",
                        lambda tid, wid: seen["own_deleted"].append(wid) or [])
    monkeypatch.setattr("motet.core.security.vault_record.get_vault_record", lambda: vault)
    monkeypatch.setattr("motet.core.tenancy.tenant_purge.forget_vault_copies", lambda tid, ids: 0)
    vectors = SimpleNamespace(clear_all=lambda **kw: seen["vectors"].append(kw) or 3)
    return {"redis": redis, "registry": registry, "vault": vault, "seen": seen, "vectors": vectors}


def _run(world: Dict[str, Any], artifacts: Any = None, project: str = P) -> Dict[str, Any]:
    return delete_project(T, project, redis=world["redis"], artifact_store=artifacts or _Artifacts(),
                          vector_store=world["vectors"], requested_by="acme-admin")


def test_the_default_an_unknown_and_an_active_project_are_refused(world: Dict[str, Any]) -> None:
    for project, words in (("default", "default project"), ("nope", "does not exist"), ("live", "disable it first")):
        with pytest.raises(ProjectDeleteRefused, match=words):
            _run(world, project=project)
    assert world["registry"].deleted == []


def test_a_purge_deletes_the_project_and_only_the_project(world: Dict[str, Any]) -> None:
    redis, seen = world["redis"], world["seen"]
    artifacts = _Artifacts()
    report = _run(world, artifacts)
    assert report["deleted"] is True and report["errors"] == [], report["errors"]
    assert world["registry"].deleted == [P]
    left = sorted(k.decode() if isinstance(k, bytes) else k for k in redis.scan_iter(match=f"{T}:*"))
    assert left == sorted(f"{T}:{k}" for k in (
        f"mem:{P}x:f1", "mem:owner:f1", "mem:default:f1", f"turn_checkpoint:{T}:default:c9",
        "bundle_state:shop:p:default:cart", "conversation:c9:transcript_seq", "conv:children:c9",
        "conv:owner:owner:c9", "conv:owner:ada", f"idx:art:tenant:{T}:project:default:kind:upload",
        "memory:summary_due", "handlers:projects:shop:review", "mcp:tools_person:github", "lockbox:uses"))
    assert [m for m in redis.zrange(f"{T}:memory:summary_due", 0, -1)] in ([b'["default","ada","c9",""]'],
                                                                         ['["default","ada","c9",""]'])
    assert redis.smembers(f"{T}:handlers:projects:shop:review") in ({b"default"}, {"default"})
    assert len(redis.hkeys(f"{T}:mcp:tools_person:github")) == 1 and len(redis.hkeys(f"{T}:lockbox:uses")) == 1
    assert artifacts.live == {"other"}
    assert sorted(world["vault"].deleted) == sorted(world["vault"].ids[:3])
    assert seen["marked"] == [["c1"]] and seen["discarded"] == [["c1"]] and seen["own_deleted"] == ["w1"]
    assert seen["vectors"] == [{"tenant_id": T, "project_id": P}]
    assert report["records"] == {"change_log": 1} and report["catalog"]["schedule_ids"] == ["s1"]
    assert redis.get(project_purge.deleting_key(T, P)) is None


def test_a_failed_step_keeps_the_project_and_a_second_run_finishes_it(world: Dict[str, Any]) -> None:
    redis, seen = world["redis"], world["seen"]
    stuck = _Artifacts(stuck=("a2",))
    first = _run(world, stuck)
    assert first["deleted"] is False and first["errors"] == ["files: 1 could not be deleted"]
    assert world["registry"].deleted == [] and P in world["registry"].projects
    assert seen["vectors"] and world["vault"].deleted  # the steps after it still ran
    assert json.loads(redis.get(project_purge.deleting_key(T, P)))["conversation_ids"] == ["c1"]
    seen["listing"] = []  # the registry went with the first run
    stuck.stuck.clear()
    redis.sadd(f"{T}:idx:art:tenant:{T}:project:{P}:kind:upload", "a2")
    second = _run(world, stuck)
    assert second["deleted"] is True and world["registry"].deleted == [P]
    assert seen["marked"][-1] == ["c1"]  # the conversations the first run found
    assert stuck.live == {"other"}


def test_a_step_that_raises_is_reported_and_the_rest_still_runs(world: Dict[str, Any]) -> None:
    def broken(**_kw: Any) -> int:
        raise RuntimeError("vector index away")

    world["vectors"] = SimpleNamespace(clear_all=broken)
    report = _run(world)
    assert report["deleted"] is False and report["errors"] == ["memory: vector index away"]
    assert world["vault"].deleted and world["registry"].deleted == []
    world["vectors"] = SimpleNamespace(clear_all=lambda **kw: 0)
    assert _run(world)["deleted"] is True


def test_the_change_log_keys_chosen_are_exactly_the_projects() -> None:
    keys = [f"mem:{P}:f1", f"mem:{P}x:f1", f"tidx:{P}:fact:t:1", f"conv:{P}:ada", f"conv:{P}:bo",
            f"conv:owner:{P}:c1", "conv:owner:other:c1", "conversation:c1:transcript_seq", "conversation:c9:x",
            "conv:children:c1", "conv:children:c9", f"bundle_state:shop:u:{P}:ada:k", "bundle_state:shop:c:c1:k",
            f"turn_checkpoint:{T}:{P}:x", f"turn_checkpoint:{T}:default:x"]
    assert sorted(project_change_log_keys(keys, T, P, ["c1"], ["ada"])) == sorted([
        f"mem:{P}:f1", f"tidx:{P}:fact:t:1", f"conv:{P}:ada", f"conv:owner:{P}:c1", "conversation:c1:transcript_seq",
        "conv:children:c1", f"bundle_state:shop:u:{P}:ada:k", "bundle_state:shop:c:c1:k", f"turn_checkpoint:{T}:{P}:x"])
    # A project named like a key word reaches only its own registry rows.
    assert project_change_log_keys(["conv:children:c9", "conv:children:ada"], T, "children", [], ["ada"]) == [
        "conv:children:ada"]


def test_the_vault_ids_chosen_are_the_projects_tokens_and_entries() -> None:
    ids = [f"oauth:tokens:github:{T}:{P}:ada", f"lockbox:org:jira:{T}:{P}", f"oauth:tokens:github:{T}:{P}x:ada",
           f"oauth:tokens:github:other:{P}:ada", "tenant:kek"]
    assert project_purge.project_credential_ids(ids, T, P) == ids[:2]


class _Cursor:
    def __init__(self) -> None:
        self.sql: List[Any] = []
        self.rowcount = 1
        self.connection = SimpleNamespace(transaction=contextlib.nullcontext)

    def execute(self, sql: str, params: Any = None) -> None:
        self.sql.append((" ".join(sql.split()), params))

    def fetchall(self) -> List[Any]:
        return [("x1",)]

    def fetchone(self) -> Any:
        return (2,)


def test_the_catalog_step_deletes_by_tenant_and_project_and_moves_the_revisions() -> None:
    cursor = _Cursor()
    pool = SimpleNamespace(run=lambda name, fn: fn(cursor))
    out = project_purge._catalog(T, P, pool)
    deletes = [s for s, _ in cursor.sql if s.startswith("DELETE")]
    assert {s.split()[2] for s in deletes} == {t for t, _ in project_purge.PROJECT_TABLES}
    assert all(params == (T, P) for s, params in cursor.sql if s.startswith("DELETE"))
    assert any(s.startswith("UPDATE catalog.memory_policies") for s, _ in cursor.sql)
    bumps = [params[0] for s, params in cursor.sql if "catalog.revisions" in s]
    assert sorted(bumps) == ["memory_policy", "oversight", "tool_policy"]
    assert out["service_account_refs"] == ["x1"] and out["schedule_ids"] == ["x1"]


def test_the_deletes_progress_key_is_a_platform_key_the_inventory_declares() -> None:
    """Local stack, 2026-12-10: the key belonged to no family, so the platform worker's Valkey client refused it
    and the conversations step failed on every delete."""
    from motet.core.valkey_gateway.planes import PLATFORM_PLANE, plane_of

    assert plane_of(project_purge.deleting_key("acme", "research")) == PLATFORM_PLANE


def test_the_platform_worker_deletes_vectors_with_a_store_that_embeds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The platform worker has no embedding service, so it had no vector store and the memory step failed on
    every delete. Deleting needs the index and key names only."""
    from motet.core.memory import valkey_vector_store as vvs

    store = vvs.delete_only_store()
    assert store._index_for("acme") == "imf_memory_vectors_idx:acme"
    assert store._tenant_hash_prefix("acme") == "acme:memvec:"
    with pytest.raises(RuntimeError, match="deletes vectors only"):
        store._embedding_fn("a fact")

    seen: List[Any] = []
    monkeypatch.setattr(vvs.ValkeyVectorStore, "_clear_by_filter",
                        lambda self, expr, *, tenant_id, limit=10000: seen.append((expr, tenant_id)) or 3)
    assert store.clear_all(tenant_id="acme", project_id="research") == 3
    [(expr, tenant)] = seen
    assert tenant == "acme" and "research" in expr


def test_the_delete_command_gives_the_purge_a_vector_store(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.commands.builtin import tenancy
    from motet.core.memory import valkey_vector_store as vvs

    given: Dict[str, Any] = {}
    monkeypatch.setattr(tenancy, "require_platform_caller", lambda motet, name: None)
    monkeypatch.setattr(tenancy, "_require_platform_worker", lambda name: None)
    monkeypatch.setattr(vvs, "delete_only_store", lambda: "the delete-only store")
    monkeypatch.setattr(project_purge, "delete_project",
                        lambda tenant, project, **kw: given.update(kw, tenant=tenant, project=project) or {"deleted": True})
    data = tenancy.DeleteProjectData(tenant_id="acme", project_id="research", requested_by="acme-admin")
    assert tenancy.delete_project.__wrapped__(data=data, motet=object()) == {"deleted": True}
    assert given == {"vector_store": "the delete-only store", "requested_by": "acme-admin", "tenant": "acme",
                     "project": "research"}

