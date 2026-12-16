"""Unit tests for Taskiq broker URL and enqueue helpers (ADR-0146)."""

from unittest.mock import AsyncMock, Mock, patch

from motet.core.workers.taskiq_app import (
    broker_connect_args,
    enqueue_process_command,
    enqueue_process_commands,
)


def test_broker_url_prefers_taskiq_env(monkeypatch) -> None:
    monkeypatch.setenv("MOTET_TASKIQ_BROKER_URL", "redis://taskiq:6379/3")
    monkeypatch.setenv("MOTET_REDIS_URL", "redis://other:6379/0")
    assert broker_connect_args()[0] == "redis://taskiq:6379/3"


def test_broker_connect_args_strips_redis_ssl_query(monkeypatch) -> None:
    import ssl as ssl_mod

    monkeypatch.setenv(
        "MOTET_REDIS_URL",
        "rediss://redis-tls:6380/0?ssl_cert_reqs=CERT_NONE",
    )
    monkeypatch.delenv("MOTET_TASKIQ_BROKER_URL", raising=False)
    monkeypatch.setenv("MOTET_REDIS_SSL_CERT_REQS", "none")
    monkeypatch.setenv("MOTET_REDIS_CA_CERT", "/tls/ca.crt")
    url, kwargs = broker_connect_args()
    assert "ssl_cert_reqs" not in url
    assert kwargs["ssl_cert_reqs"] == ssl_mod.CERT_NONE
    assert kwargs["ssl_ca_certs"] == "/tls/ca.crt"
    assert kwargs["ssl_check_hostname"] is False


def test_enqueue_process_command_returns_waiter_id() -> None:
    with patch(
        "motet.core.workers.taskiq_app.kick_process_command",
        new_callable=AsyncMock,
    ) as kick:
        waiter = enqueue_process_command("{}", queue_name="worker.core_worker1")
    assert waiter
    kick.assert_awaited_once()
    assert kick.await_args.kwargs["queue_name"] == "worker.core_worker1"
    assert kick.await_args.kwargs["task_id"] == waiter


def test_kick_loop_survives_two_runs() -> None:
    from motet.core.workers.taskiq_app import _ensure_kick_loop, _run_on_kick_loop

    async def _one() -> int:
        return 1

    assert _run_on_kick_loop(_one()) == 1
    assert _run_on_kick_loop(_one()) == 1
    assert _ensure_kick_loop().is_running()


def test_transport_wake_uses_process_command_task_name() -> None:
    from types import SimpleNamespace

    from motet.core.constants import PROCESS_COMMAND_TASK
    from motet.core.workers.taskiq_app import TransportTaskIdMiddleware

    middleware = TransportTaskIdMiddleware()
    args = [{"envelope": {"command_id": "cmd-1", "command_type": "core.gather"}}]
    message = SimpleNamespace(
        task_name=PROCESS_COMMAND_TASK,
        task_id="abc",
        args=args,
    )
    with patch(
        "motet.core.workers.command_tasks._persist_missing_wait_outcome"
    ) as persist:
        middleware._wake(message, state="SUCCESS")
        persist.assert_called_once()
        assert persist.call_args.kwargs["waiter_id"] == "abc"
        assert persist.call_args.kwargs["identity"]["command_id"] == "cmd-1"

    other = SimpleNamespace(task_name="imf.other.task", task_id="abc", args=args)
    with patch(
        "motet.core.workers.command_tasks._persist_missing_wait_outcome"
    ) as persist:
        middleware._wake(other, state="SUCCESS")
        persist.assert_not_called()

    with patch(
        "motet.core.workers.command_tasks._persist_missing_wait_outcome",
        side_effect=RuntimeError("redis down"),
    ):
        middleware._wake(message, state="FAILURE")


def test_transport_wake_skips_without_identity() -> None:
    from types import SimpleNamespace

    from motet.core.constants import PROCESS_COMMAND_TASK
    from motet.core.workers.taskiq_app import TransportTaskIdMiddleware

    middleware = TransportTaskIdMiddleware()
    message = SimpleNamespace(
        task_name=PROCESS_COMMAND_TASK,
        task_id="abc",
        args=[],
    )
    with patch(
        "motet.core.distributed.task_control.signal_command_result"
    ) as sig:
        middleware._wake(message, state="FAILURE")
        sig.assert_not_called()


def test_enqueue_process_commands_one_hop_n_kiqs() -> None:
    hops: list[tuple[str, str, str]] = []

    async def fake_kick(data: str, *, queue_name: str, task_id: str) -> None:
        hops.append((data, queue_name, task_id))

    run_calls: list[object] = []

    def fake_run(coro, *, timeout: float = 30.0):
        import asyncio

        run_calls.append(coro)
        return asyncio.run(coro)

    with (
        patch("motet.core.workers.taskiq_app.kick_process_command", new=fake_kick),
        patch("motet.core.workers.taskiq_app._run_on_kick_loop", new=fake_run),
    ):
        ids = enqueue_process_commands(
            [
                {"command_data": "1", "queue_name": "worker.w1", "task_id": "a"},
                {"command_data": "2", "queue_name": "worker.w2", "task_id": "b"},
            ]
        )
    assert ids == ["a", "b"]
    assert len(run_calls) == 1
    assert hops == [("1", "worker.w1", "a"), ("2", "worker.w2", "b")]


def test_enqueue_process_commands_empty_is_noop() -> None:
    def boom(*_args, **_kwargs):
        raise AssertionError("must not hop or start the kick loop")

    with (
        patch("motet.core.workers.taskiq_app._run_on_kick_loop", new=boom),
        patch("motet.core.workers.taskiq_app.kick_process_command", new=boom),
        patch("motet.core.workers.taskiq_app._ensure_kick_loop", new=boom),
    ):
        assert enqueue_process_commands([]) == []


def test_run_on_kick_loop_uses_portal_await_when_portal_open() -> None:
    dummy_fut = Mock()
    dummy_fut.result.side_effect = AssertionError("must not block the portal")
    submitted: list[object] = []

    def _submit(coro, _loop):
        submitted.append(coro)
        return dummy_fut

    with (
        patch("motet.core.workers.taskiq_app._ensure_kick_loop", return_value=Mock()),
        patch("asyncio.run_coroutine_threadsafe", side_effect=_submit),
        patch("motet.core.workers.sync_portal.has_command_portal", return_value=True),
        patch(
            "motet.core.workers.sync_portal.portal_await",
            return_value="yielded",
        ) as portal_await,
    ):
        from motet.core.workers.taskiq_app import _run_on_kick_loop

        async def _one() -> int:
            return 1

        assert _run_on_kick_loop(_one()) == "yielded"
        portal_await.assert_called_once()
        dummy_fut.result.assert_not_called()
        wait_coro = portal_await.call_args[0][0]
        wait_coro.close()
        for coro in submitted:
            coro.close()


def test_run_on_kick_loop_uses_future_result_off_portal() -> None:
    dummy_fut = Mock()
    dummy_fut.result.return_value = 7
    submitted: list[object] = []

    def _submit(coro, _loop):
        submitted.append(coro)
        return dummy_fut

    with (
        patch("motet.core.workers.taskiq_app._ensure_kick_loop", return_value=Mock()),
        patch("asyncio.run_coroutine_threadsafe", side_effect=_submit),
        patch("motet.core.workers.sync_portal.has_command_portal", return_value=False),
    ):
        from motet.core.workers.taskiq_app import _run_on_kick_loop

        async def _one() -> int:
            return 1

        assert _run_on_kick_loop(_one()) == 7
        dummy_fut.result.assert_called_once_with(timeout=30.0)
        for coro in submitted:
            coro.close()


def test_a_wake_command_to_the_platform_is_kicked_onto_its_wake_lane(monkeypatch) -> None:
    import asyncio
    import json

    from motet.core.workers import taskiq_app

    labels: list[str] = []
    dispatched: list[str] = []

    class _Kicker:
        def with_broker(self, _b):
            return self

        def with_task_id(self, _t):
            return self

        def with_labels(self, queue_name: str):
            labels.append(queue_name)
            return self

        async def kiq(self, _data):
            return None

    async def _dispatched(_data, *, queue_name: str) -> None:
        dispatched.append(queue_name)

    monkeypatch.setattr(taskiq_app, "ensure_kick_broker_started", AsyncMock())
    monkeypatch.setattr(taskiq_app, "_get_kick_broker", Mock())
    monkeypatch.setattr("motet.core.workers.command_tasks.process_distributed_command.kicker", lambda: _Kicker())
    monkeypatch.setattr("motet.core.audit.events.emit_dispatched", _dispatched)
    wake = json.dumps({"envelope": {"command_type": "core.ensure_tenant_seat"}})
    release = json.dumps({"envelope": {"command_type": "core.release_tenant_seats"}})
    for data in (wake, release):
        asyncio.run(taskiq_app.kick_process_command(data, queue_name="worker.platform", task_id="w"))
    assert labels == ["worker.platform:wake", "worker.platform"]
    assert dispatched == labels
