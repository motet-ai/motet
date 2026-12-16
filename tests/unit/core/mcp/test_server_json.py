"""
Motet - MCP Registry server.json Import Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-02

Description:
    A server.json read into add choices: a streamable-http remote with a
    secret header (Authorization as the key's Bearer, another header as the
    key's own), an oci stdio package with its arguments, plain environment
    and secret variable as the key's, npm and pypi read and marked for a
    later step, an sse remote, an HTTP package and other registries refused
    with the reason, what the file leaves to fill in listed as needs, and
    an id suggested from the registry name. A file without its name,
    description, version or any remote or package is refused.

Dependencies:
    - pytest
    - motet.core.mcp.server_json: the module under test

Usage:
    pytest tests/unit/core/mcp/test_server_json.py -q
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from motet.core.mcp.server_json import ServerJsonError, read_server_json, suggest_id

pytestmark = pytest.mark.unit


def _doc(**extra: Any) -> Dict[str, Any]:
    doc: Dict[str, Any] = {"$schema": "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json",
                           "name": "io.github.acme/crm-mcp", "description": "Acme CRM", "version": "1.2.0"}
    doc.update(extra)
    return doc


def test_a_streamable_http_remote_with_a_secret_header_is_a_key_server() -> None:
    found = read_server_json(_doc(remotes=[
        {"type": "streamable-http", "url": "https://mcp.acme.example/mcp",
         "headers": [{"name": "Authorization", "isSecret": True, "isRequired": True}]},
        {"type": "streamable-http", "url": "https://mcp.acme.example/{region}/mcp",
         "headers": [{"name": "X-API-Key", "isSecret": True}]},
        {"type": "sse", "url": "https://mcp.acme.example/sse"}]))
    first, second, sse = found["choices"]
    assert (first["kind"], first["supported"], first["auth"], first["key_header"]) == ("remote", True, "key", "")
    assert second["key_header"] == "X-API-Key" and second["needs"] == ["fill in {region} in the URL"]
    assert not sse["supported"] and "Streamable HTTP" in sse["why_not"]
    assert (found["suggested_id"], found["version"]) == ("crm_mcp", "1.2.0")


def test_an_oci_stdio_package_is_an_image_server_with_its_program_inputs() -> None:
    found = read_server_json(_doc(packages=[{
        "registryType": "oci", "identifier": "ghcr.io/acme/crm-mcp:1.2.0", "transport": {"type": "stdio"},
        "packageArguments": [{"type": "named", "name": "--region", "default": "eu"},
                             {"type": "positional", "valueHint": "workspace", "isRequired": True},
                             {"type": "named", "name": "--verbose"}],
        "runtimeArguments": [{"type": "named", "name": "-e", "value": "X=1"}],
        "environmentVariables": [{"name": "CRM_TOKEN", "isSecret": True, "isRequired": True},
                                 {"name": "CRM_MODE", "default": "read"},
                                 {"name": "CRM_TEAM", "isRequired": True, "choices": ["a", "b"]},
                                 {"name": "OTHER_SECRET", "isSecret": True}]}]))
    [choice] = found["choices"]
    assert choice["supported"] and choice["kind"] == "image"
    assert choice["image"] == {"ref": "ghcr.io/acme/crm-mcp:1.2.0", "command": "", "args": ["--region", "eu"],
                               "env": {"CRM_MODE": "read"}, "key_env": "CRM_TOKEN", "size_class": "small"}
    assert choice["needs"] == ["a value for workspace", "a value for CRM_TEAM (one of a, b)",
                               "OTHER_SECRET: only one secret is supported, the server's key (CRM_TOKEN)",
                               "its runtime arguments are docker run's; a seat does not take them"]


@pytest.mark.parametrize("registry, identifier", [("npm", "@acme/crm"), ("pypi", "acme-crm")])
def test_an_npm_or_pypi_package_is_a_server_built_from_it(registry: str, identifier: str) -> None:
    [choice] = read_server_json(_doc(packages=[{
        "registryType": registry, "identifier": identifier, "version": "1.2.0", "transport": {"type": "stdio"},
        "packageArguments": [{"type": "named", "name": "--region", "value": "eu"}],
        "environmentVariables": [{"name": "CRM_TOKEN", "isSecret": True}]}]))["choices"]
    assert choice["supported"] and choice["kind"] == "image"
    assert choice["image"]["ref"] == "" and choice["image"]["key_env"] == "CRM_TOKEN"
    assert choice["image"]["package"] == {"registry": registry, "name": identifier, "version": "1.2.0", "bin": ""}
    [unpinned] = read_server_json(_doc(packages=[{"registryType": registry, "identifier": identifier,
                                                  "transport": {"type": "stdio"}}]))["choices"]
    assert "the package's exact version" in unpinned["needs"]


@pytest.mark.parametrize("package, said", [
    ({"registryType": "oci", "identifier": "acme/crm:1", "transport": {"type": "streamable-http", "url": "http://x"}},
     "runs as an HTTP server"),
    ({"registryType": "nuget", "identifier": "Acme.Crm", "version": "1", "transport": {"type": "stdio"}},
     "nuget packages are not supported"),
])
def test_other_packages_are_read_and_say_why_they_cannot_be_added_yet(package: Dict[str, Any], said: str) -> None:
    [choice] = read_server_json(_doc(packages=[package]))["choices"]
    assert not choice["supported"] and said in choice["why_not"]
    assert choice["source"]["identifier"] == package["identifier"]


def test_a_file_that_is_not_a_server_json_is_refused_and_ids_are_only_suggested() -> None:
    with pytest.raises(ServerJsonError, match="names its description, version"):
        read_server_json({"name": "io.github.acme/x"})
    with pytest.raises(ServerJsonError, match="no remote and no package"):
        read_server_json(_doc())
    with pytest.raises(ServerJsonError, match="JSON object"):
        read_server_json([])
    assert suggest_id("io.github.acme/9-Server.Name") == "mcp_9_server_name"
    assert suggest_id("io.github.acme/") == ""
