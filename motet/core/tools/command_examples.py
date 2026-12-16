"""
Motet - Command example data

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Builds an example ``command_data`` payload from a command's Pydantic
    data model, for the discovery tools (``core.commands_list`` and
    ``core.command_describe``) to show the model what a call looks like.
    A field with a default shows that default (JSON-safe: an enum default
    is its value); a required field gets a placeholder for its type
    ("string_value", 0, False, [], {}); a list of messages, or a field
    named for messages, gets one example user message; anything else is
    None.

Dependencies:
    - pydantic_core: the PydanticUndefined sentinel and JSON-safe conversion of defaults

Usage:
    from motet.core.tools.command_examples import example_command_data

    example = example_command_data(MyCommandData)  # {"query": "string_value", "limit": 5}

Notes:
    - The result is always JSON-serializable; callers decide whether to
      drop None placeholders.
"""

from __future__ import annotations

from typing import Any, Dict, List

import structlog
from pydantic_core import PydanticUndefined, to_jsonable_python

logger = structlog.get_logger(__name__)

_SCALAR_EXAMPLES: Dict[Any, Any] = {str: "string_value", int: 0, bool: False}


def _message_example() -> List[Dict[str, str]]:
    return [{"role": "user", "content": "example message"}]


def _is_messages(field_name: str, annotation: Any = None) -> bool:
    return "message" in field_name.lower() or (annotation is not None and "Message" in str(annotation))


def _from_factory(field_name: str, factory: Any) -> Any:
    if factory is list:
        return _message_example() if _is_messages(field_name) else []
    if factory is dict:
        return {}
    try:
        return to_jsonable_python(factory(), fallback=str)
    except Exception as e:
        logger.warning("command_example_factory_failed", field=field_name, error=str(e),
                       error_type=type(e).__name__)
        return None


def _from_annotation(field_name: str, annotation: Any) -> Any:
    if annotation is None:
        return _message_example() if _is_messages(field_name) else None
    origin = getattr(annotation, "__origin__", None)
    if origin is list or annotation is list:
        return _message_example() if _is_messages(field_name, annotation if origin else None) else []
    if origin is dict or annotation is dict:
        return {}
    if origin is not None:
        return None
    if annotation in _SCALAR_EXAMPLES:
        return _SCALAR_EXAMPLES[annotation]
    return _message_example() if _is_messages(field_name, annotation) else None


def example_command_data(data_class: Any) -> Dict[str, Any]:
    """An example payload for ``data_class`` (a Pydantic model class); {} when it has no fields."""
    fields = getattr(data_class, "model_fields", None) if data_class else None
    if not isinstance(fields, dict):
        return {}
    example: Dict[str, Any] = {}
    for field_name, field_info in fields.items():
        default = getattr(field_info, "default", PydanticUndefined)
        factory = getattr(field_info, "default_factory", None)
        if default is not PydanticUndefined and default is not ...:
            example[field_name] = to_jsonable_python(default, fallback=str)
        elif factory:
            example[field_name] = _from_factory(field_name, factory)
        else:
            example[field_name] = _from_annotation(field_name, getattr(field_info, "annotation", None))
    return example


__all__ = ["example_command_data"]
