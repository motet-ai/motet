"""
Motet - Installed bundles checked on their runtimes' new bases (unit)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-11

Description:
    Before new goldens, every installed hosted package is described on its
    runtime's new base as a seat would load it. Each package is checked once
    however many owners run it, each with its pinned image's packages (they
    hold its SDK), two bundles on one image included; a bundle without code
    is not checked; a describe that fails,
    or stored bytes that are not there, fail the check with the error; and
    the command line reports and exits 0, 1 or 2. An install whose package
    record is missing fails the check. An owner whose Valkey sleeps is held
    and woken before the read and put back to sleep after; one that does
    not wake stops the check (its hold released), and one that stays up
    after is left to the idle sweep. A passed check records the digest of
    its inputs (bases, installed versions, pinned images, served interface);
    with ``--use-record`` a matching digest skips the describes and wakes no
    one, any change, a missing or unreadable record, or ``--force`` runs
    them, and a failed check records nothing.

Dependencies:
    - motet.core.bundles.base_check
    - tests.fixtures.bundle_installs / memory_redis: installs in a fake Valkey
    - describe and the package fetch are faked

Usage:
    pytest tests/unit/bundles/test_base_check.py -q
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pytest

from motet.core.bundles import base_check
from motet.core.bundles.bundle_artifact import _package_artifact
from tests.fixtures.bundle_installs import install_bundle
from tests.fixtures.memory_redis import MemoryRedis

pytestmark = pytest.mark.unit

BASE = "registry.local/bundle-base:new"
SALES_IMAGE = "registry.local/motet-bundle-worker-sales@sha256:" + "a" * 64
PYTHON_BASE = "registry.local/bundle-base:py3.14-new"
SHARED_IMAGE = "registry.local/motet-bundle-worker-python3.14@sha256:" + "b" * 64
FILES = {"manifest.yaml": b"name: sales\n", "commands/hello.py": b"# hi\n"}


def _hosted(image: str) -> Dict[str, Any]:
    return {"exec": {"worker_image_ref": image, "worker_build": {"runtime": "python3.14"}}}


@pytest.fixture
def redis() -> MemoryRedis:
    client = MemoryRedis()
    install_bundle(client, "sales", "v1", hosted=True, catalog=_hosted(SALES_IMAGE), tenants=["acme", "globex"])
    install_bundle(client, "hello", "v2", hosted=True, catalog=_hosted(SHARED_IMAGE), tenants=["acme"])
    install_bundle(client, "agents-only", "v3", catalog={}, tenants=["acme"])
    return client


class _Describe:
    def __init__(self, fail: Optional[Dict[str, str]] = None) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.fail = fail or {}

    def __call__(self, image: str, bundle_id: str, files: Dict[str, bytes], *, packages_from: Optional[str]) -> Dict:
        self.calls.append({"image": image, "bundle": bundle_id, "files": sorted(files), "packages_from": packages_from})
        if bundle_id in self.fail:
            from motet_sdk.bundle_build.describe import DescribeError

            raise DescribeError(self.fail[bundle_id], details={"stderr_tail": "TypeError: unexpected keyword"})
        return {"commands": [{"name": f"{bundle_id}.x"}], "tools": [], "sdk": {"version": "0.6.0"}}


def _fetch(_redis: Any, owner: str, name: str, version: str) -> Optional[bytes]:
    return _package_artifact(FILES)


def test_each_hosted_package_is_checked_once_with_its_own_packages(redis: MemoryRedis) -> None:
    describe = _Describe()
    report = base_check.check_installed_bundles(redis, BASE, describe=describe, fetch=_fetch, parallel=1)

    assert report["checked"] == 2 and report["passed"] == 2 and report["failed"] == []
    calls = {c["bundle"]: c for c in describe.calls}
    assert sorted(calls) == ["hello", "sales"]  # agents-only has no code: not hosted, not checked
    # On its runtime's base beside the bundle-base ref, with its image's packages: they hold its SDK.
    assert calls["sales"] == {"image": PYTHON_BASE, "bundle": "sales", "files": sorted(FILES),
                              "packages_from": SALES_IMAGE}
    assert calls["hello"]["packages_from"] == SHARED_IMAGE and calls["hello"]["image"] == PYTHON_BASE
    sales = next(r for r in report["results"] if r["name"] == "sales")
    assert sorted(sales["owners"]) == ["acme", "globex"] and sales["sdk"] == "0.6.0"


def test_a_package_that_does_not_describe_fails_the_check_with_its_error(redis: MemoryRedis) -> None:
    describe = _Describe(fail={"sales": "describe failed in registry.local/bundle-base:new (exit 3)"})
    report = base_check.check_installed_bundles(redis, BASE, describe=describe, fetch=_fetch, parallel=2)

    assert report["passed"] == 1 and [f["name"] for f in report["failed"]] == ["sales"]
    failed = report["failed"][0]
    assert failed["error"].startswith("DescribeError: describe failed")
    assert "unexpected keyword" in failed["stderr_tail"]
    assert sorted(failed["owners"]) == ["acme", "globex"]


def test_stored_bytes_that_are_not_there_fail_the_check(redis: MemoryRedis) -> None:
    report = base_check.check_installed_bundles(redis, BASE, describe=_Describe(),
                                                fetch=lambda *_a: None, parallel=1)
    assert report["passed"] == 0 and len(report["failed"]) == 2
    assert all("stored bytes are not there" in f["error"] for f in report["failed"])


def test_an_install_whose_package_record_is_missing_fails_the_check(redis: MemoryRedis,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """No seat could load it either: it is reported, not skipped."""
    from motet.core.bundles import bundle_registry

    real = bundle_registry.get_package
    monkeypatch.setattr(bundle_registry, "get_package",
                        lambda client, owner, name, version: None if name == "hello" else real(client, owner, name, version))
    report = base_check.check_installed_bundles(redis, BASE, describe=_Describe(), fetch=_fetch, parallel=1)
    (failed,) = report["failed"]
    assert failed["name"] == "hello" and "record is not there" in failed["error"]
    assert report["passed"] == 1  # sales still checked


def test_the_check_needs_a_base() -> None:
    with pytest.raises(ValueError, match="bundle-base"):
        base_check.check_installed_bundles(MemoryRedis(), "  ")


def test_the_command_line_reports_and_exits_by_outcome(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    outcome: Dict[str, Any] = {"failed": []}

    def _check(_redis: Any, base: str, **_: Any) -> Dict[str, Any]:
        if outcome.get("raise"):
            raise ConnectionError("valkey down")
        return {"base_image": base, "checked": 1, "passed": 1 - len(outcome["failed"]), "failed": outcome["failed"],
                "seconds": 0.1, "results": [{"name": "sales", "bundle_version": "v1", "ok": not outcome["failed"],
                                              "seconds": 0.1}]}

    monkeypatch.setattr(base_check, "check_installed_bundles", _check)
    monkeypatch.setattr(base_check, "check_inputs", lambda base: {"key": "k1"})
    monkeypatch.setattr("motet.core.distributed.redis_manager.get_sync_redis_client", lambda *a, **k: None)
    monkeypatch.setattr("motet.core.distributed.tenant_valkeys._platform", lambda: MemoryRedis())

    def _report() -> Dict[str, Any]:
        line = [l for l in capsys.readouterr().out.splitlines() if l.startswith(base_check.REPORT_MARKER)][-1]
        return json.loads(line[len(base_check.REPORT_MARKER) + 1:])

    assert base_check.main(["--base", BASE]) == 0
    assert _report() == {"base_image": BASE, "checked": 1, "passed": 1, "failed": [], "seconds": 0.1,
                         "key": "k1", "skipped": False}
    outcome["failed"] = [{"name": "sales"}]
    assert base_check.main(["--base", BASE]) == 1
    outcome["raise"] = True
    assert base_check.main(["--base", BASE]) == 2
    assert _report()["error"] == "ConnectionError: valkey down"


# --- a sleeping owner's installs are read too ---


@pytest.fixture
def sleep(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """Valkey sleep on, with ``asleep`` the sleeping tenants; records each wake, park and the holds at the time."""
    from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry, set_seat_registry
    from motet.core.distributed import tenant_valkey_sleep as tvs

    registry = SeatRegistry(MemorySeatStore())
    set_seat_registry(registry)
    state: Dict[str, Any] = {"asleep": {"globex"}, "log": [], "registry": registry, "wake_error": None}

    def wake_asleep(tenants: Any) -> List[str]:
        state["log"].append(("wake", sorted(tenants), {t: registry.holds(t) for t in tenants}))
        if state["wake_error"]:
            raise state["wake_error"]
        state["asleep"] -= set(tenants)
        return sorted(tenants)

    monkeypatch.setattr(tvs, "sleep_enabled", lambda: True)
    monkeypatch.setattr(tvs, "asleep_now", lambda: frozenset(state["asleep"]))
    monkeypatch.setattr(tvs, "wake_asleep", wake_asleep)
    monkeypatch.setattr(tvs, "sleep_now", lambda tenant, registry=None: state["log"].append(("park", tenant)) or "asleep")
    yield state
    set_seat_registry(None)


def test_a_sleeping_owner_is_held_woken_before_the_read_and_put_back_to_sleep(redis: MemoryRedis, sleep: Dict[str, Any]) -> None:
    describe = _Describe()

    def fetch(_redis: Any, owner: str, name: str, version: str) -> Optional[bytes]:
        sleep["log"].append(("read", owner, name))
        return _fetch(_redis, owner, name, version)

    report = base_check.check_installed_bundles(redis, BASE, describe=describe, fetch=fetch, parallel=1)
    assert report["woken"] == ["globex"] and report["passed"] == 2
    log = sleep["log"]
    assert log[0] == ("wake", ["globex"], {"globex": [base_check.HOLDER]})  # held before the wake
    assert log[-1] == ("park", "globex") and all(entry[0] == "read" for entry in log[1:-1])
    assert sleep["registry"].holds("globex") == []  # the hold is released after the check


def test_an_owner_that_does_not_wake_stops_the_check_and_releases_its_hold(redis: MemoryRedis, sleep: Dict[str, Any]) -> None:
    sleep["wake_error"] = RuntimeError("tenant 'globex' did not wake")
    describe = _Describe()
    with pytest.raises(RuntimeError, match="did not wake"):
        base_check.check_installed_bundles(redis, BASE, describe=describe, fetch=_fetch, parallel=1)
    assert describe.calls == [] and sleep["registry"].holds("globex") == []


def test_awake_owners_and_sleep_off_wake_nothing(redis: MemoryRedis, sleep: Dict[str, Any],
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    sleep["asleep"] = {"nobody-with-installs"}
    assert base_check.check_installed_bundles(redis, BASE, describe=_Describe(), fetch=_fetch, parallel=1)["woken"] == []
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.sleep_enabled", lambda: False)
    sleep["asleep"] = {"globex"}
    assert base_check.check_installed_bundles(redis, BASE, describe=_Describe(), fetch=_fetch, parallel=1)["woken"] == []
    assert sleep["log"] == []


def test_an_owner_that_stays_up_after_the_check_is_left_for_the_idle_sweep(redis: MemoryRedis, sleep: Dict[str, Any],
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.sleep_now",
                        lambda tenant, registry=None: (_ for _ in ()).throw(ConnectionError("host down")))
    report = base_check.check_installed_bundles(redis, BASE, describe=_Describe(), fetch=_fetch, parallel=1)
    assert report["woken"] == ["globex"] and report["failed"] == []


# --- the passed-check record: skip only when every input is unchanged ---


def _row(**over: Any) -> Dict[str, Any]:
    row = {"owner": "acme", "publisher": "platform", "name": "sales", "bundle_version": "v1", "record_missing": False,
           "artifact_id": "a1", "artifact_sha256": "s1", "runtime": "python3.14", "image_ref": SALES_IMAGE,
           "built_runtime": "python3.14", "built_base": PYTHON_BASE}
    row.update(over)
    return row


class _Images:
    """image ref to id; a ref not listed is not in docker."""

    def __init__(self) -> None:
        self.ids: Dict[str, str] = {}

    def __call__(self, ref: str) -> str:
        return self.ids.get(ref, "") or f"sha256:{ref[-8:]}"


def _key(rows: List[Dict[str, Any]], images: Optional[_Images] = None) -> str:
    return base_check.check_inputs(BASE, rows=rows, image_id=images or _Images())["key"]


def test_the_key_moves_with_each_input_and_nothing_else() -> None:
    base = _key([_row()])
    assert _key([_row()]) == base
    for change in ({"bundle_version": "v2"}, {"publisher": "acme"}, {"image_ref": SHARED_IMAGE},
                   {"artifact_sha256": "s2"}, {"runtime": "node26"}, {"owner": "globex"}):
        assert _key([_row(**change)]) != base, change
    assert _key([_row(), _row(owner="globex")]) != base  # one more install
    assert _key([]) != base
    moved = _Images()
    moved.ids[PYTHON_BASE] = "sha256:other"  # the base rebuilt under the same tag
    assert _key([_row()], moved) != base
    pinned = _Images()
    pinned.ids[SALES_IMAGE] = "sha256:rebuilt"
    assert _key([_row()], pinned) != base


def test_the_key_needs_a_base_and_reads_no_tenant_valkey() -> None:
    with pytest.raises(ValueError, match="bundle-base"):
        base_check.check_inputs(" ", rows=[])


def _run(platform: MemoryRedis, redis: MemoryRedis, describe: _Describe, rows: List[Dict[str, Any]], **kw: Any) -> Dict:
    return base_check.check_with_record(
        redis, platform, BASE, inputs=lambda base: base_check.check_inputs(base, rows=rows, image_id=_Images()),
        describe=describe, fetch=_fetch, parallel=1, **kw)


def test_a_matching_record_skips_the_describes_and_wakes_no_one(redis: MemoryRedis,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    platform, rows = MemoryRedis(), [_row()]
    first = _Describe()
    assert _run(platform, redis, first, rows, use_record=True)["skipped"] is False and first.calls
    woke: List[Any] = []
    monkeypatch.setattr(base_check, "owners_awake", lambda *_a: woke.append(1))
    second = _Describe()
    report = _run(platform, redis, second, rows, use_record=True)
    assert report["skipped"] is True and report["woken"] == [] and report["checked"] == 0
    assert second.calls == [] and woke == []


def test_any_changed_input_runs_the_check_and_records_the_new_key(redis: MemoryRedis) -> None:
    platform = MemoryRedis()
    _run(platform, redis, _Describe(), [_row()], use_record=True)
    describe = _Describe()
    report = _run(platform, redis, describe, [_row(bundle_version="v2")], use_record=True)
    assert report["skipped"] is False and describe.calls
    assert base_check.read_passed(platform) == report["key"]


@pytest.mark.parametrize("stored", [None, b"not json", b"[1]", b'{"key": ""}', b'{"other": 1}'])
def test_a_missing_or_unreadable_record_runs_the_check(redis: MemoryRedis, stored: Optional[bytes]) -> None:
    platform = MemoryRedis()
    if stored is not None:
        platform.set(base_check.PASSED_KEY, stored)
    describe = _Describe()
    assert _run(platform, redis, describe, [_row()], use_record=True)["skipped"] is False
    assert describe.calls


def test_a_record_that_raises_on_read_runs_the_check(redis: MemoryRedis) -> None:
    class _Broken(MemoryRedis):
        def get(self, *_a: Any, **_k: Any) -> Any:
            raise ConnectionError("valkey down")

    describe = _Describe()
    assert _run(_Broken(), redis, describe, [_row()], use_record=True)["skipped"] is False and describe.calls


def test_a_failed_check_is_never_recorded_as_passed(redis: MemoryRedis) -> None:
    platform, rows = MemoryRedis(), [_row()]
    report = _run(platform, redis, _Describe(fail={"sales": "boom", "hello": "boom"}), rows, use_record=True)
    assert report["failed"] and base_check.read_passed(platform) is None
    describe = _Describe()  # the next deploy runs it again
    assert _run(platform, redis, describe, rows, use_record=True)["skipped"] is False and describe.calls


def test_a_failure_after_a_pass_does_not_keep_the_old_key_for_new_inputs(redis: MemoryRedis) -> None:
    platform = MemoryRedis()
    _run(platform, redis, _Describe(), [_row()], use_record=True)
    changed = [_row(bundle_version="v2")]
    assert _run(platform, redis, _Describe(fail={"sales": "boom", "hello": "boom"}), changed, use_record=True)["failed"]
    describe = _Describe()
    assert _run(platform, redis, describe, changed, use_record=True)["skipped"] is False and describe.calls


def test_force_and_the_standalone_check_always_run_in_full(redis: MemoryRedis) -> None:
    platform, rows = MemoryRedis(), [_row()]
    _run(platform, redis, _Describe(), rows, use_record=True)
    for kw in ({"use_record": True, "force": True}, {"use_record": False}):
        describe = _Describe()
        assert _run(platform, redis, describe, rows, **kw)["skipped"] is False and describe.calls


def test_inputs_that_cannot_be_read_run_the_check_and_record_nothing(redis: MemoryRedis) -> None:
    platform = MemoryRedis()
    describe = _Describe()

    def _down(_base: str) -> Dict[str, Any]:
        raise ConnectionError("postgres down")

    report = base_check.check_with_record(redis, platform, BASE, use_record=True, inputs=_down,
                                          describe=describe, fetch=_fetch, parallel=1)
    assert report["skipped"] is False and describe.calls and base_check.read_passed(platform) is None


def test_the_record_comes_from_postgres_without_a_tenant_valkey() -> None:
    """Hosted installs only, each with its package row; an install with no package row is kept (it fails the check)."""

    class _Pool:
        def run(self, _name: str, fn: Any) -> Any:
            class _Cur:
                def __init__(self) -> None:
                    self.rows: List[Any] = []

                def execute(self, sql: str) -> None:
                    self.rows = INSTALLS if "bundle_installs" in sql else PACKAGES

                def fetchall(self) -> List[Any]:
                    return self.rows

            return fn(_Cur())

    hosted = {"type": "tools", "exec": {"worker_image_ref": SALES_IMAGE, "runtime": "python3.14"}}
    INSTALLS = [("acme", "sales", json.dumps({"publisher": "platform", "bundle_version": "v1"})),
                ("acme", "docs", json.dumps({"publisher": "platform", "bundle_version": "v9"})),
                ("acme", "ghost", json.dumps({"publisher": "platform", "bundle_version": "v3"}))]
    PACKAGES = [("acme", "sales", "v1", json.dumps({"artifact_id": "a1", "artifact_sha256": "s1", "catalog": hosted})),
                ("acme", "docs", "v9", json.dumps({"catalog": {}}))]
    rows = base_check.read_install_rows(_Pool())
    assert [(r["name"], r["record_missing"], r["image_ref"]) for r in rows] == [("ghost", True, ""), ("sales", False, SALES_IMAGE)]


def test_an_image_docker_does_not_have_makes_the_inputs_unreadable(redis: MemoryRedis, caplog: Any) -> None:
    class _NoPinned(_Images):
        def __call__(self, ref: str) -> str:
            return "" if ref == SALES_IMAGE else super().__call__(ref)

    class _NoBase(_Images):
        def __call__(self, ref: str) -> str:
            return "" if ref == PYTHON_BASE else super().__call__(ref)

    for images, missing in ((_NoPinned(), SALES_IMAGE), (_NoBase(), PYTHON_BASE)):
        with pytest.raises(base_check.ImageIdMissing, match=missing):
            base_check.check_inputs(BASE, rows=[_row()], image_id=images)
        platform = MemoryRedis()
        describe = _Describe()
        report = base_check.check_with_record(
            redis, platform, BASE, use_record=True,
            inputs=lambda base, i=images: base_check.check_inputs(base, rows=[_row()], image_id=i),
            describe=describe, fetch=_fetch, parallel=1)
        assert report["skipped"] is False and describe.calls
        assert base_check.read_passed(platform) is None  # nothing recorded: the next deploy runs it again


def test_a_pass_is_not_recorded_when_an_input_moved_during_the_run(redis: MemoryRedis) -> None:
    platform, calls = MemoryRedis(), []

    def _inputs(base: str) -> Dict[str, Any]:
        calls.append(1)
        return {"key": f"k{len(calls)}"}  # the second read (after the describes) differs

    report = base_check.check_with_record(redis, platform, BASE, use_record=True, inputs=_inputs,
                                          describe=_Describe(), fetch=_fetch, parallel=1)
    assert report["skipped"] is False and base_check.read_passed(platform) is None
