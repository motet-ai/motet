"""
Motet - MCP Bundle Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-20

Description:
    An ``mcp`` bundle is a manifest and ``server.yaml``: one MCP server, its
    name the server id. The SDK reads ``server.yaml`` as the bundle's
    ``mcp`` part and holds it to its shape (no ``service_id``, no
    ``x-build``, an image and a command); the platform's lint holds it to the
    runtime's server settings model. The catalog records the server, and publish
    pins the image it names by digest in the stack's build registry. The
    ``weather`` test bundle and ``motet bundle init --type mcp`` pass
    the platform's lint.

Dependencies:
    - motet_sdk.bundle_types: the type and shape checks
    - motet_sdk.cli._scaffold: the files init writes
    - motet.core.bundles.bundle_lint: the platform's lint gate
    - motet.core.bundles.bundle_catalog: the catalog a publish stores
    - motet.core.bundles.bundle_image_build: the image pin

Usage:
    pytest tests/unit/bundles/test_mcp_bundles.py -q
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List

import pytest
import yaml

from motet.core.bundles import bundle_image_build as build
from motet.core.bundles.bundle_catalog import _extract_bundle_catalog
from motet.core.bundles.bundle_lint import _lint_bundle
from motet_sdk.bundle_types import bundle_parts, manifest_problems

pytestmark = pytest.mark.unit

WEATHER = Path(__file__).resolve().parents[2] / "bundles" / "weather-mcp"
MANIFEST = {"format_version": "1", "type": "mcp", "namespace": "weather", "name": "weather", "version": "0.1.0"}
SERVER = {"transport": "stdio", "exec_image": "motet-weather-mcp:local", "command": "mcp-weather"}


def _files(manifest: Dict = MANIFEST, server: object = SERVER, **more: bytes) -> Dict[str, bytes]:
    files = {"manifest.yaml": yaml.safe_dump(manifest).encode()}
    if server is not None:
        files["server.yaml"] = yaml.safe_dump(server).encode() if isinstance(server, dict) else str(server).encode()
    files.update(more)
    return files


def _errors(files: Dict[str, bytes]) -> List[str]:
    return [p.message for p in _lint_bundle(files)[1] if p.severity == "error"]


def test_server_yaml_is_the_mcp_part_and_an_mcp_bundle_needs_it() -> None:
    assert bundle_parts(_files()) == {"mcp": ["server.yaml"]}
    assert manifest_problems(MANIFEST, _files()) == []
    assert any("holds server.yaml" in p for p in manifest_problems(MANIFEST, _files(server=None)))
    mixed = manifest_problems(MANIFEST, _files(**{"commands/find.py": b"x = 1\n"}))
    assert any("parts of 2 types" in p for p in mixed)


@pytest.mark.parametrize("server, said", [
    ({**SERVER, "service_id": "weather"}, "the bundle's name is the server id"),
    ({**SERVER, "x-build": {"dockerfile": "Dockerfile"}}, "does not build one"),
    ({**SERVER, "bundle_version": "v1"}, "the platform sets those"),
    ({"transport": "stdio", "command": "mcp-weather"}, "names no exec_image"),
    ({"transport": "stdio", "exec_image": "motet-weather-mcp:local"}, "names no command"),
    ("- not a mapping\n", "must be a mapping"),
    ({**SERVER, "transport": "http", "base_url": "https://mcp.example.com/mcp"}, "its seat does not start"),
    ({**SERVER, "transport": "http", "start_server": True, "base_url": "https://mcp.example.com/mcp"},
     "on its seat's loopback"),
    ({**SERVER, "transport": "streamable-http", "start_server": True, "base_url": "http://127.0.0.1/mcp"},
     "on its seat's loopback"),
    ({**SERVER, "transport": "http", "start_server": True}, "on its seat's loopback"),
])
def test_the_sdk_holds_server_yaml_to_its_shape(server: object, said: str) -> None:
    problems = manifest_problems(MANIFEST, _files(server=server))
    assert any(said in p for p in problems), problems


def test_an_http_server_its_seat_starts_on_its_loopback_passes() -> None:
    server = {**SERVER, "transport": "http", "start_server": True, "base_url": "http://127.0.0.1:3301/mcp"}
    assert manifest_problems(MANIFEST, _files(server=server)) == []


def test_the_platforms_lint_holds_server_yaml_to_the_managers_model(monkeypatch: pytest.MonkeyPatch) -> None:
    from motet.core.security import lockbox_templates as templates

    # A template that takes only a token, beside the shipped ones (GitHub takes either kind).
    monkeypatch.setitem(templates.all_templates(), "token_only",
                        templates.LockboxTemplate(id="token_only", title="Token only", kinds=["token"]))
    assert _errors(_files()) == []
    named = {"type": "oauth2", "entry": "google_workspace", "from": "person", "env_var": "GOOGLE_BEARER_TOKEN"}
    assert _errors(_files(server={**SERVER, "auth": named, "visibility": "user"})) == []
    assert any("requires visibility 'user'" in e
               for e in _errors(_files(server={**SERVER, "auth": named, "visibility": "project"})))
    # A sign-in is defined once, by its entry's Lockbox template: a server names the entry and defines none of it.
    own = {"type": "oauth2", "provider": "google", "auth_url": "https://accounts.example/auth", "scopes": ["drive"]}
    said = _errors(_files(server={**SERVER, "auth": own, "visibility": "user"}))
    assert any("names the lockbox entry each caller signs in with" in e for e in said)
    assert any("auth defines provider, auth_url, scopes, which belong to the lockbox template" in e for e in said)
    # The entry must be one whose template takes that kind.
    token_as_sign_in = {"type": "oauth2", "entry": "token_only", "from": "person"}
    assert any("'token_only' is not a lockbox entry that takes a sign-in" in e
               for e in _errors(_files(server={**SERVER, "auth": token_as_sign_in, "visibility": "user"})))
    sign_in_as_token = {"type": "api_key", "entry": "google_workspace", "from": "person", "env_var": "T"}
    assert any("'google_workspace' is not a lockbox entry that takes a token" in e
               for e in _errors(_files(server={**SERVER, "auth": sign_in_as_token, "visibility": "user"})))
    unknown = {"type": "api_key", "entry": "figma", "from": "person", "env_var": "T"}
    assert any("'figma' is not a lockbox entry that takes a token" in e
               for e in _errors(_files(server={**SERVER, "auth": unknown, "visibility": "user"})))
    # An organization's own service is the organization's: a server's settings name no organization, so its
    # definition is read where the entry is used; an id that is no entry id is refused.
    own_service = {"type": "oauth2", "entry": f"org_{MANIFEST['name']}", "from": "person", "env_var": "T"}
    assert _errors(_files(server={**SERVER, "auth": own_service, "visibility": "user"})) == []
    # Another of the organization's services is named only by a bundle that organization publishes.
    elsewhere = {**own_service, "entry": "org_supabase"}
    assert any("org_supabase is not one of the platform's services" in e
               for e in _errors(_files(server={**SERVER, "auth": elsewhere, "visibility": "user"})))
    assert any("is not a lockbox entry id" in e for e in _errors(_files(server={
        **SERVER, "auth": {**own_service, "entry": "org_x:y"}, "visibility": "user"})))
    assert any("instances must be 0 or 1" in e for e in _errors(_files(server={**SERVER, "instances": 3})))
    assert any("state_model" in e for e in _errors(_files(server={**SERVER, "state_model": "sometimes"})))
    # A server that fails the shape checks is reported once, by them.
    assert len([e for e in _errors(_files(server={"transport": "stdio"})) if "server.yaml" in e]) == 2


def test_the_catalog_records_the_server_and_its_id() -> None:
    catalog = _extract_bundle_catalog("weather", _files())
    assert catalog["type"] == "mcp" and catalog["namespace"] == "weather"
    assert catalog["server"] == SERVER and catalog["mcp_servers"] == ["weather"]
    assert not catalog["commands"] and not catalog["tools"]


def _bundle(root: Path) -> Dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_the_weather_test_bundle_and_the_mcp_scaffold_pass_the_platforms_lint() -> None:
    from motet_sdk.cli._scaffold import scaffold_files

    assert _errors(_bundle(WEATHER)) == []
    assert _extract_bundle_catalog("weather", _bundle(WEATHER))["server"]["exec_image"] == "motet-weather-mcp:local"
    scaffold = {rel: text.encode() for rel, text in scaffold_files("sales_crm", "CRM", kind="mcp",
                                                                    namespace="sales").items()}
    assert _errors(scaffold) == []


class _Engine:
    """The docker calls the pin makes: what is local, what was tagged and pushed."""

    def __init__(self, local: List[str]) -> None:
        self.local = set(local)
        self.tagged: List[tuple] = []
        self.pushed: List[str] = []

    def ensure_local(self, ref: str) -> bool:
        return ref in self.local

    def tag(self, source: str, target: str) -> None:
        self.tagged.append((source, target))

    def push_and_pin(self, ref: str) -> str:
        self.pushed.append(ref)
        return ref.rsplit(":", 1)[0] + "@sha256:" + "ab" * 32

    facts = ("amd64", "linux", 80 * 2**20)

    def image_facts(self, ref: str) -> tuple:
        return self.facts

    def engine_platform(self) -> tuple:
        return ("amd64", "linux")


@pytest.fixture
def deployer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(build.ENV_ENABLED, "true")
    monkeypatch.setenv(build.ENV_REGISTRY, "localhost:5050")


def test_publish_pins_the_server_image_in_the_build_registry(deployer: None) -> None:
    engine = _Engine(["motet-weather-mcp:local"])
    server = build.pin_mcp_server_image(bundle_id="weather", bundle_version="0.1.0-abc", server=SERVER,
                                        backend=engine)  # type: ignore[arg-type]

    assert engine.tagged == [("motet-weather-mcp:local", "localhost:5050/motet-mcp-weather:0.1.0-abc")]
    assert server["exec_image"] == "localhost:5050/motet-mcp-weather@sha256:" + "ab" * 32
    assert server["image_source"] == "motet-weather-mcp:local" and server["command"] == "mcp-weather"


def test_a_pinned_image_is_kept_and_an_unreachable_one_fails_the_publish(deployer: None,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    pinned = "localhost:5050/motet-mcp-weather@sha256:" + "cd" * 32
    engine = _Engine([pinned])
    kept = build.pin_mcp_server_image(bundle_id="weather", bundle_version="0.1.0", server={**SERVER,
                                      "exec_image": pinned}, backend=engine)  # type: ignore[arg-type]
    assert kept["exec_image"] == pinned and not engine.pushed and not engine.tagged

    with pytest.raises(build.BundleImageBuildError, match="is not reachable"):
        build.pin_mcp_server_image(bundle_id="weather", bundle_version="0.1.0", server=SERVER,
                                   backend=_Engine([]))  # type: ignore[arg-type]
    monkeypatch.setenv(build.ENV_ENABLED, "false")
    with pytest.raises(build.BundleImageBuildError, match="pinned by the deployer"):
        build.pin_mcp_server_image(bundle_id="weather", bundle_version="0.1.0", server=SERVER,
                                   backend=engine)  # type: ignore[arg-type]


def test_a_tenants_image_is_copied_even_by_digest_and_the_platforms_own_pin_is_kept(deployer: None) -> None:
    foreign = "ghcr.io/acme/sales-mcp@sha256:" + "ef" * 32
    engine = _Engine([foreign])
    copied = build.pin_mcp_server_image(bundle_id="sales", bundle_version="1", server={**SERVER, "exec_image": foreign},
                                        copy_digest=True, backend=engine)  # type: ignore[arg-type]
    assert engine.tagged == [(foreign, "localhost:5050/motet-mcp-sales:1")]
    assert copied["exec_image"] == "localhost:5050/motet-mcp-sales@sha256:" + "ab" * 32
    assert copied["image_source"] == foreign
    assert build.platform_pinned_mcp_image("sales", copied["exec_image"])
    assert not build.platform_pinned_mcp_image("sales", foreign)

    again = _Engine([copied["exec_image"]])
    kept = build.pin_mcp_server_image(bundle_id="sales", bundle_version="2", server=copied, copy_digest=True,
                                      backend=again)  # type: ignore[arg-type]
    assert kept["exec_image"] == copied["exec_image"] and not again.pushed


@pytest.mark.parametrize("facts, said", [(("amd64", "linux", 3 * 2**30), "3.0 GiB, more than the 2.0 GiB"),
                                         (("arm64", "linux", 2**20), "built for linux/arm64")])
def test_a_tenants_image_too_large_or_for_another_platform_is_refused(deployer: None, facts: tuple, said: str) -> None:
    foreign = "ghcr.io/acme/sales-mcp@sha256:" + "ef" * 32
    engine = _Engine([foreign])
    engine.facts = facts
    with pytest.raises(build.BundleImageBuildError, match=said):
        build.pin_mcp_server_image(bundle_id="sales", bundle_version="1", server={**SERVER, "exec_image": foreign},
                                   copy_digest=True, backend=engine)  # type: ignore[arg-type]
    assert not engine.pushed
