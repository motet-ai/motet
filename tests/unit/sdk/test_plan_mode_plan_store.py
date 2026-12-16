"""
Unit tests for plan-mode bundle plan_store helpers (#173B).
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
import time
from pathlib import Path

import pytest

PLAN_STORE_PATH = (
    Path(__file__).resolve().parents[3]
    / "motet-sdk"
    / "examples"
    / "bundles"
    / "plan-mode-tools"
    / "tools"
    / "_plan_store.py"
)


def _load_plan_store():
    """Load plan_store.py without requiring the full bundle package on sys.path."""
    name = "plan_mode_plan_store_under_test"
    spec = importlib.util.spec_from_file_location(name, PLAN_STORE_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def store():
    mod = _load_plan_store()
    mod.clear_fallback_store()
    yield mod
    mod.clear_fallback_store()


def test_render_markdown_checkboxes(store):
    PlanDocument = store.PlanDocument
    PlanTodo = store.PlanTodo
    plan = PlanDocument(
        goal="Ship dark mode",
        summary="Add theme toggle.",
        todos=[
            PlanTodo(id="t1", title="Add setting", status="completed"),
            PlanTodo(id="t2", title="Wire CSS", status="in_progress"),
            PlanTodo(id="t3", title="Tests", status="pending"),
            PlanTodo(id="t4", title="Docs", status="cancelled", notes="defer"),
        ],
        files=["ui/theme.ts"],
        acceptance=["Toggle persists"],
        open_questions=[],
        updated_at="2026-08-05T00:00:00+00:00",
    )
    md = store.render_markdown(plan)
    assert "**Goal:** Ship dark mode" in md
    assert "[x] `t1`" in md
    assert "[~] `t2`" in md
    assert "[ ] `t3`" in md
    assert "[-] `t4`" in md
    assert "ui/theme.ts" in md


def test_update_todo_demotes_other_in_progress(store):
    PlanDocument = store.PlanDocument
    PlanTodo = store.PlanTodo
    plan = PlanDocument(
        todos=[
            PlanTodo(id="t1", title="A", status="in_progress"),
            PlanTodo(id="t2", title="B", status="pending"),
        ]
    )
    updated = store.apply_update_todo(plan, "t2", status="in_progress")
    by_id = {t.id: t for t in updated.todos}
    assert by_id["t1"].status == "pending"
    assert by_id["t2"].status == "in_progress"
    assert updated.updated_at


def test_save_load_fallback_without_redis(store):
    PlanDocument = store.PlanDocument
    PlanTodo = store.PlanTodo

    class _Ctx:
        conversation_id = "conv-test-1"
        redis = None

        def resolve_conversation_id(self, explicit_id=None):
            return explicit_id or self.conversation_id

    ctx = _Ctx()
    plan = PlanDocument(
        goal="g",
        summary="s",
        todos=[PlanTodo(id="t1", title="one")],
    )
    key = store.save_plan(ctx, plan)
    assert key.endswith("conv-test-1")
    loaded = store.load_plan(ctx)
    assert loaded is not None
    assert loaded.goal == "g"
    assert loaded.todos[0].title == "one"


def test_apply_update_plan_replaces_todos(store):
    PlanDocument = store.PlanDocument
    PlanTodo = store.PlanTodo
    plan = PlanDocument(todos=[PlanTodo(id="t1", title="old")])
    updated = store.apply_update_plan(
        plan,
        summary="new summary",
        todos=[{"id": "t1", "title": "new", "status": "pending"}],
    )
    assert updated.summary == "new summary"
    assert updated.todos[0].title == "new"


def test_render_markdown_includes_approval(store):
    PlanDocument = store.PlanDocument
    PlanTodo = store.PlanTodo
    plan = PlanDocument(
        goal="g",
        todos=[PlanTodo(id="t1", title="one")],
        approval_status="draft",
    )
    md = store.render_markdown(plan)
    assert "**Approval:** draft — awaiting approval" in md


def test_apply_approval_and_require_gate(store):
    PlanDocument = store.PlanDocument
    PlanTodo = store.PlanTodo
    plan = PlanDocument(
        todos=[PlanTodo(id="t1", title="one")],
        approval_status="draft",
    )
    assert store.require_approved_for_build(plan) is not None

    approved = store.apply_approval(plan, "approved")
    assert approved.approval_status == "approved"
    assert store.require_approved_for_build(approved) is None

    rejected = store.apply_approval(plan, "rejected")
    assert rejected.approval_status == "rejected"
    err = store.require_approved_for_build(rejected)
    assert err is not None
    assert "rejected" in err.lower()


def test_update_plan_resets_approval_to_draft(store):
    PlanDocument = store.PlanDocument
    PlanTodo = store.PlanTodo
    plan = PlanDocument(
        todos=[PlanTodo(id="t1", title="one")],
        approval_status="approved",
    )
    updated = store.apply_update_plan(plan, summary="revised")
    assert updated.summary == "revised"
    assert updated.approval_status == "draft"


def test_load_plan_defaults_missing_approval_status(store):
    class _Ctx:
        conversation_id = "conv-legacy"
        redis = None

        def resolve_conversation_id(self, explicit_id=None):
            return explicit_id or self.conversation_id

    ctx = _Ctx()
    # Simulate a pre-approval payload without approval_status.
    key = store.conversation_key("conv-legacy")
    store._FALLBACK_STORE[key] = (
        '{"version":1,"goal":"g","summary":"s","todos":[{"id":"t1","title":"one"}],'
        '"files":[],"acceptance":[],"open_questions":[],"updated_at":""}'
    )
    loaded = store.load_plan(ctx)
    assert loaded is not None
    assert loaded.approval_status == "draft"
    assert loaded.todos[0].id == "t1"
    assert loaded.latest_artifact_id == ""


def test_snapshot_plan_artifact_via_commands_run(store):
    PlanDocument = store.PlanDocument
    PlanTodo = store.PlanTodo

    class _Commands:
        def run(self, command_type, data=None, **kwargs):
            assert command_type == "core.create_artifact"
            assert data["content_type"] == "text/markdown"
            assert data["kind"] == "tool_artifact"
            assert b"**Goal:**" in data["payload"]
            tags = data["metadata"]["artifact_tags"]
            assert "plan-mode" in tags
            assert "plan-draft" in tags
            assert "plan-snapshot-write" in tags
            return {"artifact_id": "art-from-commands"}

    class _Ctx:
        conversation_id = "conv-snap-1"
        redis = None
        commands = _Commands()
        artifact_store = None

        def resolve_conversation_id(self, explicit_id=None):
            return explicit_id or self.conversation_id

    plan = PlanDocument(
        goal="Ship it",
        summary="Do the thing.",
        todos=[PlanTodo(id="t1", title="one")],
        approval_status="draft",
    )
    aid = store.snapshot_plan_artifact(_Ctx(), plan, reason="write")
    assert aid == "art-from-commands"


def test_snapshot_plan_artifact_falls_back_to_store_put(store):
    PlanDocument = store.PlanDocument
    PlanTodo = store.PlanTodo

    class _Store:
        def put(self, **kwargs):
            assert kwargs["content_type"] == "text/markdown"
            assert kwargs["kind"] == "tool_artifact"
            assert "plan-mode" in kwargs["metadata"]["tags"]
            return "art-from-put"

    class _Ctx:
        conversation_id = "conv-snap-2"
        redis = None
        commands = None
        artifact_store = _Store()

        def resolve_conversation_id(self, explicit_id=None):
            return explicit_id or self.conversation_id

    plan = PlanDocument(
        todos=[PlanTodo(id="t1", title="one")],
        approval_status="approved",
    )
    aid = store.snapshot_plan_artifact(_Ctx(), plan, reason="approve")
    assert aid == "art-from-put"


def test_save_plan_with_artifact_records_latest_id(store):
    PlanDocument = store.PlanDocument
    PlanTodo = store.PlanTodo

    class _Store:
        def put(self, **kwargs):
            return "art-latest-1"

    class _Ctx:
        conversation_id = "conv-snap-3"
        redis = None
        commands = None
        artifact_store = _Store()

        def resolve_conversation_id(self, explicit_id=None):
            return explicit_id or self.conversation_id

    ctx = _Ctx()
    plan = PlanDocument(
        goal="g",
        todos=[PlanTodo(id="t1", title="one")],
        approval_status="draft",
    )
    saved, key, artifact_id = store.save_plan_with_artifact(
        ctx, plan, snapshot_reason="write"
    )
    assert artifact_id == "art-latest-1"
    assert saved.latest_artifact_id == "art-latest-1"
    assert key.endswith("conv-snap-3")
    loaded = store.load_plan(ctx)
    assert loaded is not None
    assert loaded.latest_artifact_id == "art-latest-1"


def test_save_plan_with_artifact_survives_missing_store(store):
    PlanDocument = store.PlanDocument
    PlanTodo = store.PlanTodo

    class _Ctx:
        conversation_id = "conv-snap-4"
        redis = None
        commands = None
        artifact_store = None

        def resolve_conversation_id(self, explicit_id=None):
            return explicit_id or self.conversation_id

    ctx = _Ctx()
    plan = PlanDocument(todos=[PlanTodo(id="t1", title="one")])
    saved, key, artifact_id = store.save_plan_with_artifact(
        ctx, plan, snapshot_reason="write"
    )
    assert artifact_id is None
    assert saved.latest_artifact_id == ""
    assert store.load_plan(ctx) is not None
    assert key.endswith("conv-snap-4")


def _load_plan_tools():
    """Load the plan-mode tools as a package, so their ``from ._plan_store`` imports resolve."""
    name = "plan_mode_tools_under_test"
    tools_dir = PLAN_STORE_PATH.parent
    spec = importlib.util.spec_from_file_location(
        name, tools_dir / "__init__.py", submodule_search_locations=[str(tools_dir)]
    )
    assert spec and spec.loader
    pkg = importlib.util.module_from_spec(spec)
    sys.modules[name] = pkg
    spec.loader.exec_module(pkg)
    return importlib.import_module(f"{name}.update_todo"), importlib.import_module(f"{name}._plan_store")


def test_parallel_update_todo_calls_keep_every_change():
    """dev-ovh 2026-12-14: a model marked three todos done in one step and two
    reported the plan's earlier state. Each call loaded, changed and saved the
    whole plan, so the last save dropped the others' changes. plan_lock now
    runs them one after another."""
    import threading

    from motet_sdk.command import bound_context
    from motet_sdk.testing import MemoryState

    update_todo_mod, plan_store = _load_plan_tools()

    class SlowState(MemoryState):
        """MemoryState whose plan reads are slow, so unlocked calls interleave; claims are atomic."""

        def __init__(self) -> None:
            super().__init__(lambda: {"conversation_id": "conv-race"})
            self._guard = threading.Lock()

        def get(self, key, scope="project"):
            value = super().get(key, scope)
            if key == "plan":
                time.sleep(0.05)
            return value

        def set(self, key, value, ttl_seconds=None, scope="project", if_absent=False):
            with self._guard:
                return super().set(key, value, ttl_seconds=ttl_seconds, scope=scope, if_absent=if_absent)

    class Ctx:
        conversation_id = "conv-race"
        state = SlowState()

    ctx = Ctx()
    plan = plan_store.PlanDocument(
        todos=[plan_store.PlanTodo(id=f"t{i}", title=f"step {i}") for i in (1, 2, 3)],
        approval_status="approved",
    )
    plan_store.save_plan(ctx, plan)

    results = {}

    def mark_done(todo_id: str) -> None:
        with bound_context(ctx):
            results[todo_id] = update_todo_mod.update_todo({"todo_id": todo_id, "status": "completed"})

    threads = [threading.Thread(target=mark_done, args=(f"t{i}",)) for i in (1, 2, 3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert all(r["status"] == "updated" for r in results.values()), results
    stored = plan_store.load_plan(ctx)
    assert {t.id: t.status for t in stored.todos} == {"t1": "completed", "t2": "completed", "t3": "completed"}
    assert ctx.state.get("plan:lock", scope="conversation") is None
