"""
Motet - mcp Bundle Tool Lists at Publish Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-15

Description:
    Publish lists an mcp bundle version in a seat of its own in the
    publisher's listing tenant (the operator tenant for the platform) and
    stores the list with the version, keyed by the version, its image
    digest and the list format. The platform ensures an MCP server seat
    for the version's discovery instance, sends its ``spawn`` over the
    seat's stream link, reads every page of ``tools/list`` and discards
    the seat. The listing tenant is held awake from the seat's start to
    the answer. A server that lists nothing, fails, or cannot run in a
    seat fails the publish; a stored version with its list is not listed
    again.

Dependencies:
    - motet.core.bundles.mcp_listing: the publish side
    - motet.core.mcp.stream_link_client: the link the listing is asked over (its spawn and request are stand-ins)
    - motet.core.distributed.seats.registry: the hold on the listing tenant

Usage:
    pytest tests/unit/bundles/test_mcp_listing.py -q
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from motet.core.bundles import mcp_listing

pytestmark = pytest.mark.unit

PINNED = "localhost:5050/motet-mcp-weather@sha256:" + "ab" * 32
SERVER = {"transport": "stdio", "exec_image": PINNED, "command": "mcp-weather", "image_source": "weather:local"}
TOOLS = [{"name": "get_daily", "description": "Daily forecast", "inputSchema": {"type": "object"}}]


def test_the_platforms_versions_are_listed_in_the_operator_tenant() -> None:
    assert mcp_listing.listing_tenant("platform") == "operator"
    assert mcp_listing.listing_tenant("acme") == "acme"


def test_a_stored_list_is_current_for_its_version_and_image_only() -> None:
    from motet.core.mcp.tool_lists import TOOL_LIST_FORMAT

    key = mcp_listing.list_version_key("v1", PINNED)
    assert key == f"v1:sha256:{'ab' * 32}:{TOOL_LIST_FORMAT}"
    catalog = {"server": SERVER, "server_tools": {"tools": TOOLS, "version": key}}
    assert mcp_listing.stored_list_current(catalog, "v1")
    assert not mcp_listing.stored_list_current(catalog, "v2")
    assert not mcp_listing.stored_list_current({"server": SERVER}, "v1")


@pytest.fixture
def listing(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """The platform's own ensure, the seat's answers over its link, and the discard, recorded."""
    from motet.core.distributed.seats.registry import MemorySeatStore, SeatRegistry
    from motet.core.mcp import stream_link_client

    seats = SeatRegistry(MemorySeatStore())
    seen: Dict[str, Any] = {"seats": seats, "held": [], "ensures": [], "spawns": [], "requests": [], "discarded": [],
                            "pages": [{"tools": TOOLS[:1], "nextCursor": "p2"}, {"tools": TOOLS[1:]}]}
    monkeypatch.setattr("motet.core.distributed.seats.registry.get_seat_registry", lambda: seats)
    monkeypatch.setattr("motet.core.utils.async_helpers.run_blocking_io", lambda fn, *a, **k: fn(*a, **k))

    def _ensure(**kwargs: Any) -> Dict[str, Any]:
        seen["ensures"].append(kwargs)
        # The start records the listing tenant's holds as it sees them.
        seen["held"].append(seats.holds(kwargs["tenant_id"]))
        return {"seat_id": "mcp_listing01", "link": {"secret": "seat-secret"}}

    def _spawn(self: Any, spawn: Any, *, timeout_seconds: int = 240) -> Dict[str, Any]:
        seen["spawns"].append(spawn)
        return {"ready": True, "already": False}

    def _request(self: Any, method: str, params: Any = None, **_kw: Any) -> Dict[str, Any]:
        seen["requests"].append((method, dict(params or {})))
        return seen["pages"][len(seen["requests"]) - 1]

    monkeypatch.setattr("motet.core.distributed.seats.tenant.ensure_mcp_server_seat", _ensure)
    monkeypatch.setattr("motet.core.distributed.seats.tenant.discard_mcp_server_seat",
                        lambda **kw: seen["discarded"].append(kw["seat_id"]) or {"success": True})
    monkeypatch.setattr("motet.core.distributed.tenant_valkey_sleep.wake_if_asleep", lambda tenant: False)
    monkeypatch.setattr(stream_link_client.StreamLink, "spawn", _spawn)
    monkeypatch.setattr(stream_link_client.StreamLink, "request", _request)
    return seen


def test_a_version_is_listed_by_a_seat_of_its_own_in_the_listing_tenant(listing: Dict[str, Any]) -> None:
    listed = mcp_listing.list_version_tools(bundle_id="weather", bundle_version="v1", server=SERVER,
                                            publisher="platform")

    assert listed == {"tools": TOOLS, "version": mcp_listing.list_version_key("v1", PINNED),
                      "listed_by": "seat:mcp_listing01"}
    (ensure,) = listing["ensures"]
    assert ensure["warm"] is False and ensure["bundle_version"] == "v1" and ensure["bundle_publisher"] == "platform"
    assert not {"manager_id", "stream_link", "http_port"} & set(ensure)
    assert ensure["tenant_id"] == mcp_listing.listing_tenant("platform")
    assert "discovery-tenant" in ensure["instance_key"] and "publish-v1" in ensure["instance_key"]
    (spawn,) = listing["spawns"]
    assert spawn.command == "mcp-weather" and spawn.revision == "v1" and spawn.http_url == ""
    # Every page is read, the seat is discarded, and the tenant was held while it listed.
    assert listing["requests"] == [("tools/list", {}), ("tools/list", {"cursor": "p2"})]
    assert listing["discarded"] == ["mcp_listing01"] and listing["held"][0]
    assert not listing["seats"].holds(ensure["tenant_id"])


def test_a_listing_seat_is_discarded_when_its_server_does_not_list(listing: Dict[str, Any],
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.mcp import stream_link_client

    def _refused(self: Any, method: str, params: Any = None, **_kw: Any) -> Dict[str, Any]:
        raise stream_link_client.StreamLinkError("weather did not start: no such program")

    monkeypatch.setattr(stream_link_client.StreamLink, "request", _refused)

    with pytest.raises(mcp_listing.VersionListingError, match="did not list: StreamLinkError: weather did not start"):
        mcp_listing.list_version_tools(bundle_id="weather", bundle_version="v1", server=SERVER, publisher="platform")

    assert listing["discarded"] == ["mcp_listing01"]
    assert listing["seats"].holds("operator") == []  # a failed listing lets its hold go


def test_a_server_that_lists_no_tools_fails_the_publish(listing: Dict[str, Any]) -> None:
    listing["pages"] = [{"tools": []}]
    with pytest.raises(mcp_listing.VersionListingError, match="listed no tools"):
        mcp_listing.list_version_tools(bundle_id="weather", bundle_version="v1", server=SERVER, publisher="platform")
    assert listing["discarded"] == ["mcp_listing01"]


def test_a_seat_that_does_not_start_fails_the_publish_and_lets_the_hold_go(listing: Dict[str, Any],
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_seat(**kwargs: Any) -> Dict[str, Any]:
        raise RuntimeError("no active seat host")

    monkeypatch.setattr("motet.core.distributed.seats.tenant.ensure_mcp_server_seat", _no_seat)
    with pytest.raises(mcp_listing.VersionListingError, match="listing seat could not be started: no active seat host"):
        mcp_listing.list_version_tools(bundle_id="weather", bundle_version="v1", server=SERVER, publisher="platform")
    assert listing["discarded"] == [] and listing["seats"].holds("operator") == []


def test_an_http_server_that_is_only_a_url_is_refused_before_a_seat_starts(listing: Dict[str, Any]) -> None:
    with pytest.raises(mcp_listing.VersionListingError, match="runs in its seat"):
        mcp_listing.list_version_tools(bundle_id="weather", bundle_version="v1",
                                       server={**SERVER, "transport": "http", "base_url": "https://example.com/mcp"},
                                       publisher="platform")

    assert listing["ensures"] == [] and listing["discarded"] == []
    assert listing["seats"].holds("operator") == []


def test_an_http_server_its_seat_starts_is_listed_over_the_link(listing: Dict[str, Any]) -> None:
    listing["pages"] = [{"tools": TOOLS}]
    mcp_listing.list_version_tools(
        bundle_id="weather", bundle_version="v1", publisher="platform",
        server={**SERVER, "transport": "http", "start_server": True, "base_url": "http://127.0.0.1:3301/mcp"})

    (spawn,) = listing["spawns"]
    assert spawn.http_url == "http://127.0.0.1:3301/mcp"


def test_a_per_conversation_server_is_listed_under_the_discovery_conversation(listing: Dict[str, Any]) -> None:
    listing["pages"] = [{"tools": TOOLS}]
    mcp_listing.list_version_tools(
        bundle_id="weather", bundle_version="v1", publisher="platform",
        server={**SERVER, "visibility": "user", "lifecycle_duration": "conversation"})

    (ensure,) = listing["ensures"]
    assert ensure["instance_key"].endswith(":conversation:discovery-conversation")
