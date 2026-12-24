"""
Motet - Environment for Outside Programs

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-16

Description:
    The environment the platform gives a program that is not Motet's: git,
    docker and cosign, which fetch, build and check what other people wrote.
    A platform process holds the vault master key, database logins, provider
    keys and the identity provider's secrets in its environment, and a child
    process inherits all of it unless it is given another. These programs use
    none of them.

Dependencies:
    - os: the process's environment

Usage:
    from motet.core.utils.tool_environment import tool_environment

    subprocess.run(["git", "fetch"], env=tool_environment({"GIT_TERMINAL_PROMPT": "0"}))

Notes:
    - What is left out is named by prefix, so a setting added later is left
      out too: everything of Motet's (``MOTET_``), Keycloak's (``KC_``,
      ``KEYCLOAK_``), and the sign-in clients' and token variables.
    - The rest stays: ``PATH``, ``HOME``, proxies, ``DOCKER_*``, ``GIT_*`` and
      ``AWS_*`` (docker's registry credential helper signs in with it).
"""

from __future__ import annotations

import os
from typing import Dict, Mapping, Optional

WITHHELD_PREFIXES = ("MOTET_", "KC_", "KEYCLOAK_", "GITHUB_", "GOOGLE_OAUTH_")
WITHHELD_NAMES = frozenset({"POSTGRES_URL", "DATABASE_URL", "REDIS_URL", "HF_TOKEN", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"})


def tool_environment(extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """This process's environment without the platform's own settings and secrets, plus ``extra``."""
    kept = {name: value for name, value in os.environ.items()
            if not name.startswith(WITHHELD_PREFIXES) and name not in WITHHELD_NAMES}
    kept.update(extra or {})
    return kept
