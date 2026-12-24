"""
Motet - Outside Program Environment Tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    git, docker and cosign run on the platform worker, which holds the vault
    master key, database logins and provider keys. None of these reach them.

Dependencies:
    - pytest
    - motet.core.utils.tool_environment

Usage:
    pytest tests/unit/core/test_tool_environment.py -q
"""

from __future__ import annotations

import sys

import pytest

from motet.core.bundles import bundle_git, image_signatures
from motet.core.bundles.bundle_image_build import _DockerCliBackend
from motet.core.utils.tool_environment import tool_environment

PLATFORM = {
    "MOTET_VAULT_MASTER_KEY": "secret-master", "MOTET_VAULT_DATABASE_URL": "secret-vault-db", "MOTET_OPENAI_API_KEY": "secret-openai",
    "MOTET_A_SETTING_ADDED_LATER": "secret-new", "POSTGRES_URL": "secret-pg", "REDIS_URL": "secret-redis", "KC_DB_PASSWORD": "secret-kc",
    "KEYCLOAK_ADMIN_PASSWORD": "secret-admin", "GITHUB_TOKEN": "secret-gh", "GOOGLE_OAUTH_CLIENT_SECRET": "secret-google", "HF_TOKEN": "secret-hf",
}


@pytest.fixture(autouse=True)
def platform_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in PLATFORM.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")


def test_the_platforms_settings_are_left_out_and_the_rest_stays() -> None:
    env = tool_environment({"DOCKER_BUILDKIT": "1"})
    assert not set(PLATFORM) & set(env) and not [value for value in env.values() if value.startswith("secret-")]
    assert env["DOCKER_BUILDKIT"] == "1" and env["AWS_REGION"] == "us-east-1" and env["DOCKER_HOST"] and env["PATH"]


def test_git_carries_the_repos_token_and_nothing_of_the_platforms() -> None:
    env = bundle_git._git_env("repo-token", "https://github.com/acme/bundle.git")
    assert env["GIT_TERMINAL_PROMPT"] == "0" and "GIT_CONFIG_COUNT" in env
    assert not set(PLATFORM) & set(env)


def test_docker_and_cosign_start_without_the_platforms_secrets() -> None:
    show = [sys.executable, "-c", "import os; print(sorted(os.environ))"]
    docker = _DockerCliBackend(build_timeout_s=30, push_timeout_s=30)._run(show, timeout_s=30)
    cosign = image_signatures._cosign(show)
    for done in (docker, cosign):
        assert done.returncode == 0 and "PATH" in done.stdout
        assert not [name for name in PLATFORM if name in done.stdout]
