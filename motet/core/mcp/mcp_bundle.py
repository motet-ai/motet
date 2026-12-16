"""
Motet - MCP Servers as mcp Bundles

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-09

Description:
    The one shape an MCP server takes as an ``mcp`` bundle the platform
    publishes for someone: a ``manifest.yaml`` in the server's own
    namespace (named after the server, with a version and a description)
    and its ``server.yaml``, zipped and base64-encoded as an upload publish
    (``deploy_bundle_upload``) takes them. The operator's servers
    (``bundles.operator_mcp``) and an organization's own servers
    (``mcp.tenant_server_admin``) are both published from here.

Dependencies:
    - PyYAML: the manifest and server.yaml, with sorted keys
    - zipfile, base64: the upload's archive

Usage:
    from motet.core.mcp.mcp_bundle import bundle_zip_b64, mcp_bundle_files

    files = mcp_bundle_files("linear", server, version="1.0.3", description="https://mcp.linear.app/mcp")
    data = DeployBundleUploadData(zip_b64=bundle_zip_b64(files), ...)

Notes:
    - The archive's entries carry a fixed timestamp and are written in
      sorted order, so the same files are the same bytes and a publish
      that changes nothing keeps its version.
"""

from __future__ import annotations

import base64
import io
import zipfile
from typing import Any, Dict

import yaml


def mcp_bundle_files(server_id: str, server: Dict[str, Any], *, version: str, description: str) -> Dict[str, bytes]:
    """A server as an ``mcp`` bundle: a manifest in the server's own namespace and its ``server.yaml``."""
    manifest = {"format_version": "1", "type": "mcp", "namespace": server_id, "name": server_id,
                "version": version, "description": description}
    return {"manifest.yaml": yaml.safe_dump(manifest, sort_keys=True).encode(),
            "server.yaml": yaml.safe_dump(server, sort_keys=True).encode()}


def bundle_zip_b64(files: Dict[str, bytes]) -> str:
    """A bundle's files as the base64 zip an upload publish takes, with fixed timestamps."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for path in sorted(files):
            info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            archive.writestr(info, files[path])
    return base64.b64encode(buf.getvalue()).decode()


__all__ = ["bundle_zip_b64", "mcp_bundle_files"]
