"""
Motet - SDK and Runtime Type Parity Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-08

Description:
    Four types exist on both sides of the bundle contract: the SDK's copy
    is what bundle code imports, the runtime's what the runtime raises or
    returns, and a bundle process converts between them on the wire. These
    tests hold the pairs to one shape so a field or an attribute added on
    one side cannot drift from the other:

    - ``CommandExecutionError``: the same constructor, attributes and text
    - ``BaseCommandData``: every SDK field is a runtime field with the same
      default, and the SDK model admits the runtime's extra fields
    - ``ArtifactMetadata``: the same fields and defaults; a runtime row
      parses as the SDK model
    - ``BundlePermissionRefused``: both a ``PermissionError`` with the
      bundle id, the area and the reason

Dependencies:
    - motet_sdk.models / motet_sdk.process.errors: the SDK side
    - motet.core.commands, motet.core.artifacts, motet.core.bundles: the runtime side

Usage:
    pytest tests/unit/sdk/test_sdk_runtime_type_parity.py -q
"""

from __future__ import annotations

import inspect
from enum import Enum
from typing import Any

from pydantic_core import PydanticUndefined

from motet.core.artifacts.types import ArtifactMetadata as RuntimeArtifactMetadata
from motet.core.bundles.permissions import BundlePermissionRefused as RuntimePermissionRefused
from motet.core.commands.base_command_data import BaseCommandData as RuntimeBaseCommandData
from motet.core.commands.response_models import CommandExecutionError as RuntimeCommandExecutionError
from motet_sdk.models import ArtifactMetadata as SdkArtifactMetadata
from motet_sdk.models import BaseCommandData as SdkBaseCommandData
from motet_sdk.models import CommandExecutionError as SdkCommandExecutionError
from motet_sdk.process.errors import BundlePermissionRefused as SdkPermissionRefused


def _default(field: Any) -> Any:
    if field.default_factory is not None:
        return ("factory", field.default_factory().__class__.__name__)
    value = field.default
    return value.value if isinstance(value, Enum) else value


def test_command_execution_error_has_one_shape() -> None:
    def shape(fn: Any) -> list:
        return [(p.name, p.kind, p.default) for p in inspect.signature(fn).parameters.values()]

    assert shape(RuntimeCommandExecutionError.__init__) == shape(SdkCommandExecutionError.__init__)
    facts = dict(error_type="ValueError", message="bad input", details={"field": "x"}, recoverable=False,
                 command_type="shop.review", command_id="c1")
    runtime, sdk = RuntimeCommandExecutionError(**facts), SdkCommandExecutionError(**facts)
    assert vars(runtime) == vars(sdk)
    assert (str(runtime), repr(runtime)) == (str(sdk), repr(sdk))


def test_base_command_data_fields_agree_and_the_sdk_admits_the_runtimes_extras() -> None:
    runtime_fields = RuntimeBaseCommandData.model_fields
    missing = [name for name in SdkBaseCommandData.model_fields if name not in runtime_fields]
    assert missing == [], missing
    for name, field in SdkBaseCommandData.model_fields.items():
        assert _default(runtime_fields[name]) == _default(field), name
    assert SdkBaseCommandData.model_config.get("extra") == "allow"
    runtime_only = [name for name in runtime_fields if name not in SdkBaseCommandData.model_fields]
    row = SdkBaseCommandData.model_validate({name: None for name in runtime_only})
    assert set(row.model_dump()) >= set(runtime_only)


def test_artifact_metadata_fields_agree_and_a_runtime_row_parses_as_the_sdk_model() -> None:
    assert set(SdkArtifactMetadata.model_fields) == set(RuntimeArtifactMetadata.model_fields)
    for name, field in SdkArtifactMetadata.model_fields.items():
        runtime_default = _default(RuntimeArtifactMetadata.model_fields[name])
        sdk_default = _default(field)
        if runtime_default is PydanticUndefined or sdk_default is PydanticUndefined:
            assert runtime_default is sdk_default, name  # required on both sides
        else:
            assert runtime_default == sdk_default, name
    row = RuntimeArtifactMetadata(id="a1", content_type="text/plain", bytes=3, checksum_sha256="abc", created_at=1.0)
    parsed = SdkArtifactMetadata.model_validate(row.model_dump(mode="json"))
    assert (parsed.kind, parsed.payload_format, parsed.metadata) == ("unknown", "envelope", {})


def test_bundle_permission_refused_carries_the_same_facts_on_both_sides() -> None:
    runtime = RuntimePermissionRefused("shop", "tools", "shop may not run core.device_shell")
    sdk = SdkPermissionRefused("motet.bundle.PermissionRefused", "shop may not run core.device_shell",
                               {"bundle_id": "shop", "area": "tools"})
    assert isinstance(runtime, PermissionError) and isinstance(sdk, PermissionError)
    assert (runtime.bundle_id, runtime.area, str(runtime)) == (sdk.bundle_id, sdk.area, str(sdk))
