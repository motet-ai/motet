"""
Motet - CLI Config (default API URL etc.)

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Apache License, Version 2.0.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-11

Description:
    Reads/writes ~/.motet/config.json for default API URL and other CLI settings.
    Env MOTET_API_URL overrides the config file. `motet chat` keeps its
    conversation here between runs: the conversation's id and the agent it
    is with (no agent saved means the default agent).

Dependencies:
    - pathlib, json, os

Usage:
    from motet_sdk.cli._config import (
        get_default_api_url, get_cli_config, set_cli_config_value,
    )
    url = get_default_api_url()
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict

DEFAULT_API_URL = "http://localhost:8000"


def get_config_path() -> Path:
    """Path to ~/.motet/config.json."""
    return Path.home() / ".motet" / "config.json"


def get_cli_config() -> Dict[str, Any]:
    """Read config from ~/.motet/config.json. Returns dict, never None."""
    path = get_config_path()
    if not path.exists():
        return {}
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def set_cli_config_value(key: str, value: Any) -> None:
    """Set one key in config and write ~/.motet/config.json."""
    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    config = get_cli_config()
    config[key] = value
    with open(path, "w") as f:
        json.dump(config, f, indent=2)
    path.chmod(0o600)


def get_chat_conversation_id() -> str | None:
    """Current chat conversation ID for CLI session continuity (None if none set)."""
    return get_cli_config().get("chat_conversation_id")


def get_chat_agent_id() -> str | None:
    """The agent the saved chat conversation is with (None: the default agent)."""
    return get_cli_config().get("chat_agent_id") or None


def set_chat_conversation(conversation_id: str | None, agent_id: str | None) -> None:
    """Save the chat conversation and the agent it is with in one write; None clears a value."""
    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    config = get_cli_config()
    for key, value in (("chat_conversation_id", conversation_id), ("chat_agent_id", agent_id)):
        if value:
            config[key] = value
        else:
            config.pop(key, None)
    with open(path, "w") as f:
        json.dump(config, f, indent=2)
    path.chmod(0o600)


def get_default_api_url() -> str:
    """
    Default API URL for CLI: env MOTET_API_URL, then config api_url, then DEFAULT_API_URL.
    """
    url = os.getenv("MOTET_API_URL")
    if url:
        return url.rstrip("/")
    config = get_cli_config()
    url = config.get("api_url")
    if url:
        return str(url).rstrip("/")
    return DEFAULT_API_URL


