"""
Motet - Tests for removing the build registry's unused images

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    An image goes a week after the last package version, index entry or
    stack that named it, with its layers; one in use, tagged or not, stays;
    a push and a clean-up never overlap; a failed read removes nothing.

Dependencies:
    - pytest, a Valkey on localhost:6379, the in-memory bundle record
    - motet.core.bundles.registry_images: the module under test
    - tests.fixtures.plane_guard: refuses a key no family covers

Usage:
    pytest tests/unit/bundles/test_registry_images.py -q

Notes:
    - ``_Stock`` stands in for the registry: its container's command and its HTTP API.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, Iterator, List, Set, Tuple

import httpx
import pytest

from motet.core.bundles import registry_images as ri
from tests.fixtures.plane_guard import PlaneGuard

DAY = 86400.0


def _digest(n: int) -> str:
    return f"sha256:{n:064x}"


class _Stock:
    """The registry: images by (repository, digest) with the parts each lists."""

    def __init__(self) -> None:
        self.images: Dict[Tuple[str, str], List[str]] = {}
        self.freed = 0
        self.fails = False
        self.on_list: Any = None

    def add(self, repository: str, n: int, parts: Tuple[int, ...] = ()) -> str:
        self.images[(repository, _digest(n))] = [_digest(p) for p in parts]
        return f"localhost:5050/{repository}@{_digest(n)}"

    def numbers(self) -> Set[int]:
        return {int(digest[7:], 16) for _repository, digest in self.images}

    # the docker backend's two calls
    def container_on_port(self, port: str) -> str:
        return "c0ffee" if port == "5050" else ""

    def exec_in(self, container: str, argv: List[str], *, timeout_s: int) -> str:
        assert argv[:2] == ["registry", "garbage-collect"]
        if "--dry-run" in argv:
            out = "".join(f"{r}: marking manifest {d} \n{r}: marking blob {_digest(999)}\n" for r, d in self.images)
            if self.on_list:
                self.on_list()
            return out
        if self.fails:
            raise RuntimeError("the registry's command failed")
        self.freed += 1
        return ""

    def request(self, method: str, url: str, **_kw: Any) -> httpx.Response:
        repository, _, digest = url.removeprefix("http://registry:5000/v2/").partition("/manifests/")
        found = self.images.get((repository, digest))
        request = httpx.Request(method, url)
        if found is None:
            return httpx.Response(404, request=request)
        if method == "DELETE":
            del self.images[(repository, digest)]
            return httpx.Response(202, request=request)
        return httpx.Response(200, request=request, json={"manifests": [{"digest": d} for d in found]} if found else {})


@pytest.fixture
def stock(monkeypatch: pytest.MonkeyPatch, memory_bundle_record: Any) -> Iterator[_Stock]:
    stock = _Stock()
    monkeypatch.setenv("MOTET_DEPLOYER_BUILD_REGISTRY", "localhost:5050")
    monkeypatch.setenv(ri.ENV_REGISTRY_API, "http://registry:5000")
    monkeypatch.setattr(httpx, "request", stock.request)
    monkeypatch.setattr("motet.core.distributed.seats.stack_disks.pinned_stack_refs", lambda env=None: {})
    monkeypatch.setattr(ri, "worker_sleep", lambda _s: time.sleep(0.01))
    # Every key is placed as a hosted stack's routing client places it: one it does not know raises.
    real = ri._client
    monkeypatch.setattr(ri, "_client", lambda: PlaneGuard(real()))
    keys = (ri.UNUSED_KEY, ri.PUSHES_KEY, ri.CLEANING_KEY, ri.FREE_LAYERS_KEY)
    ri._client().delete(*keys)
    yield stock
    ri._client().delete(*keys)


def _publish(record: Any, version: str, ref: str) -> None:
    record.write("acme", lambda tx: tx.put_package("crm", version, {"catalog": {"exec": {"worker_image_ref": ref}}}, 1.0))


def _run(stock: _Stock, now: float) -> Dict[str, Any]:
    return ri.remove_unused_images(backend=stock, now=now)


def test_an_image_goes_a_week_after_nothing_names_it(stock: _Stock, memory_bundle_record: Any) -> None:
    record = memory_bundle_record
    _publish(record, "1", stock.add("motet-bundle-worker-crm", 1))
    _publish(record, "2", stock.add("motet-bundle-worker-crm", 2, parts=(3, 4)))   # an index and its parts
    stock.add("motet-bundle-worker-crm", 3)
    stock.add("motet-bundle-worker-crm", 4)
    record.write("acme", lambda tx: tx.put_image("key", {"mcp_image_ref": stock.add("motet-mcp-weather", 5)}))
    stock.add("motet-mcp-weather", 6)
    stock.add("someone-elses", 7)

    assert _run(stock, 0.0) == {"status": "success", "images": 6, "unused": 1, "removed": 0, "waiting": 0}
    record.write("acme", lambda tx: tx.delete_package("crm", "2"))
    assert _run(stock, 6 * DAY)["unused"] == 4 and stock.freed == 0
    assert _run(stock, 7 * DAY)["removed"] == 1 and stock.numbers() == {1, 2, 3, 4, 5, 7} and stock.freed == 1
    assert _run(stock, 13 * DAY)["removed"] == 3 and stock.numbers() == {1, 5, 7}
    assert _run(stock, 14 * DAY)["removed"] == 0 and stock.freed == 2, "nothing to free, so the registry is left alone"


def test_an_image_named_again_starts_its_week_again(stock: _Stock, memory_bundle_record: Any) -> None:
    record = memory_bundle_record
    _publish(record, "1", stock.add("motet-bundle-worker-crm", 1))
    ref = stock.add("motet-bundle-worker-crm", 2)
    _run(stock, 0.0)
    _publish(record, "2", ref)
    _run(stock, 6 * DAY)
    record.write("acme", lambda tx: tx.delete_package("crm", "2"))
    assert _run(stock, 8 * DAY)["removed"] == 0
    assert _run(stock, 15 * DAY)["removed"] == 1


def test_an_image_pushed_again_while_the_registry_is_read_stays(stock: _Stock, memory_bundle_record: Any) -> None:
    """The same content has the same digest: the push finds it there, and no version names it for another moment."""
    _publish(memory_bundle_record, "1", stock.add("motet-bundle-worker-crm", 1))
    ref = stock.add("motet-mcp-weather", 2, parts=(3,))
    stock.add("motet-mcp-weather", 3)
    _run(stock, 0.0)
    stock.on_list = lambda: ri.guarded_push(lambda: ref, push_seconds=60)
    assert _run(stock, 8 * DAY)["removed"] == 0 and stock.numbers() == {1, 2, 3}, "its parts stay with it"


def test_a_push_whose_parts_cannot_be_read_starts_every_week_again(stock: _Stock, memory_bundle_record: Any) -> None:
    _publish(memory_bundle_record, "1", stock.add("motet-bundle-worker-crm", 1))
    stock.add("motet-bundle-worker-crm", 2)
    _run(stock, 0.0)
    gone = "localhost:5050/motet-mcp-weather@" + _digest(9)
    assert ri.guarded_push(lambda: gone, push_seconds=60) == gone
    assert _run(stock, 8 * DAY)["removed"] == 0 and stock.numbers() == {1, 2}


def test_a_clean_up_that_lost_its_lock_removes_nothing_more(stock: _Stock, memory_bundle_record: Any,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """A push that found no clean-up may be under way: the pass stops, and leaves the lock of whoever has it now."""
    _publish(memory_bundle_record, "1", stock.add("motet-bundle-worker-crm", 1))
    for n in (2, 3):
        stock.add("motet-bundle-worker-crm", n)
    _run(stock, 0.0)
    request = stock.request

    def _lapses(method: str, url: str, **kw: Any) -> httpx.Response:
        if method == "DELETE":
            ri._client().set(ri.CLEANING_KEY, "another pass", ex=60)
        return request(method, url, **kw)

    monkeypatch.setattr(httpx, "request", _lapses)
    with pytest.raises(RuntimeError, match="nothing more is removed"):
        _run(stock, 8 * DAY)
    assert stock.numbers() == {1, 3} and stock.freed == 0 and ri._client().exists(ri.CLEANING_KEY)


def test_a_push_gives_up_on_a_clean_up_that_never_ends(stock: _Stock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ri, "CLEANING_WAIT_SECONDS", 0)
    ri._client().set(ri.CLEANING_KEY, "a killed pass", ex=60)
    with pytest.raises(ri.RegistryBusy, match="publish again"):
        ri.guarded_push(lambda: pytest.fail("pushed into a clean-up"), push_seconds=60)
    assert not ri._client().zcard(ri.PUSHES_KEY)


def test_a_push_and_a_clean_up_keep_out_of_each_others_way(stock: _Stock, memory_bundle_record: Any,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    _publish(memory_bundle_record, "1", stock.add("motet-bundle-worker-crm", 1))
    ref = stock.add("motet-bundle-worker-crm", 2)
    _run(stock, 0.0)
    monkeypatch.setattr(ri, "PUSHES_WAIT_SECONDS", 0)
    during: List[Dict[str, Any]] = []

    def _push() -> str:
        during.append(_run(stock, 8 * DAY))
        return "localhost:5050/motet-mcp-weather@" + _digest(9)

    ri.guarded_push(_push, push_seconds=60)
    assert during[0]["removed"] == 0 and during[0]["waiting"] == 1, "put off to the next pass"

    ri._client().set(ri.CLEANING_KEY, "1", ex=60)
    pushed: List[str] = []
    waiter = threading.Thread(target=lambda: pushed.append(ri.guarded_push(lambda: ref, push_seconds=60)))
    waiter.start()
    time.sleep(0.1)
    assert not pushed, "the push waits for the clean-up"
    ri._client().delete(ri.CLEANING_KEY)
    waiter.join(5)
    assert pushed == [ref] and not ri._client().zcard(ri.PUSHES_KEY)


def test_layers_a_failed_pass_left_are_freed_by_the_next(stock: _Stock, memory_bundle_record: Any) -> None:
    _publish(memory_bundle_record, "1", stock.add("motet-bundle-worker-crm", 1))
    stock.add("motet-bundle-worker-crm", 2)
    _run(stock, 0.0)
    stock.fails = True
    with pytest.raises(RuntimeError):
        _run(stock, 7 * DAY)
    assert stock.numbers() == {1} and not ri._client().exists(ri.CLEANING_KEY)
    stock.fails = False
    assert _run(stock, 8 * DAY)["removed"] == 0 and stock.freed == 1


def test_a_read_that_fails_or_an_empty_record_removes_nothing(stock: _Stock, memory_bundle_record: Any,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    ref = stock.add("motet-bundle-worker-crm", 1)
    assert _run(stock, 0.0)["status"] == "skipped", "a record with no version at all is not one to judge by"
    _publish(memory_bundle_record, "1", ref)
    stock.add("motet-bundle-worker-crm", 2)
    _run(stock, 0.0)

    def _broken() -> List[Any]:
        raise RuntimeError("Postgres is away")

    monkeypatch.setattr(memory_bundle_record, "all_images", _broken)
    with pytest.raises(RuntimeError):
        _run(stock, 9 * DAY)
    assert stock.numbers() == {1, 2}


def test_a_registry_that_is_not_the_stacks_is_left_alone(stock: _Stock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOTET_DEPLOYER_BUILD_REGISTRY", "registry.example.com:443/acme")
    assert _run(stock, 0.0)["status"] == "skipped"
    monkeypatch.delenv(ri.ENV_REGISTRY_API)
    assert _run(stock, 0.0)["status"] == "skipped"
    ri._client().set(ri.CLEANING_KEY, "1", ex=60)
    assert ri.guarded_push(lambda: "x@" + _digest(1), push_seconds=60).startswith("x@")
