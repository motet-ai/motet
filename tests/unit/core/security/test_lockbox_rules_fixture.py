"""
Motet - Tests holding the Lockbox rules the screens repeat equal to the server's

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    Manage and the Lockbox check a form and say a refusal before the
    server is asked: the headers a token never goes in, the service id's
    pattern, the host rules and the most hosts, the narrowing's refusals
    and words, and the words for a changed service and for the use of all
    a person's chats. ``lockboxRules.json`` in the client web package holds
    the server's answers; this test holds the file equal to the server, and
    the web packages' tests (``servicesRules.test.ts``,
    ``lockboxRules.test.ts``) hold their copies equal to the file.

Dependencies:
    - motet.core.security.lockbox_services: the rules (``REFUSED_HEADERS``, ``SERVICE_SLUG_RE``,
      ``host_refusal``, ``MAX_TOKEN_HOSTS``, ``Narrowing``, ``NARROWING_WORDS``, ``SERVICE_CHANGED_WORDS``)
    - motet.core.security.lockbox_uses: ``ALL_CHATS_ONE_CHAT_WORDS``

Usage:
    pytest tests/unit/core/security/test_lockbox_rules_fixture.py -q
    MOTET_WRITE_LOCKBOX_RULES=1 pytest tests/unit/core/security/test_lockbox_rules_fixture.py -q   # write it

Notes:
    - A change to a rule fails here until the file is written again; the web tests then fail until their copy
      agrees, so the screens never say something the server does not do.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict

import pytest

from motet.core.security import lockbox_services as services
from motet.core.security import lockbox_uses as uses

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[4]
RULES_FILE = (ROOT / "motet" / "interfaces" / "frontend" / "packages" / "motet-client" / "src" / "api"
              / "fixtures" / "lockboxRules.json")

#: Hosts each screen and the server judge alike: an exact name, or a refusal.
HOSTS = ["api.crm.example", "a-b.crm.example", "*.crm.example", "api.crm.example?", "API.crm.example", "crm",
         "10.0.0.1", "https://api.crm.example", "api.crm.example:443", "api.crm.example.", "a_b.crm.example",
         "x.123", "user@crm.example", "api.crm.example/path", "-x.crm.example", f"{'a' * 63}.{'b' * 63}.{'c' * 63}."
         f"{'d' * 61}.ex", ""]
#: Each narrowing a case holds; the screens' refusal for the agent's own code and for skills, and the server's.
NARROWINGS = [{}, {"not_offered": True}, {"not_for_agent_code": True}, {"not_for_skills_bundles": True},
              {"read_only": True}, {"not_for_agent_code": True, "not_for_skills_bundles": True}]


def expected() -> Dict[str, Any]:
    """The rules as the server holds them, in the file's shape."""
    return {
        "max_hosts": services.MAX_TOKEN_HOSTS,
        "slug_pattern": services.SERVICE_SLUG_RE.pattern,
        "refused_headers": sorted(services.REFUSED_HEADERS),
        "hosts": {host: services.host_refusal(host) == "" for host in HOSTS},
        "narrowing_words": dict(services.NARROWING_WORDS),
        "narrowing_refusals": [
            {"narrowing": switches, "level_cap": services.Narrowing(**switches).level_cap,
             "code": services.Narrowing(**switches).refusal(uses.conversation_consumer("c1"), skills=False),
             "skills": services.Narrowing(**switches).refusal(uses.bundle_consumer("gh-skills"), skills=True),
             "server": services.Narrowing(**switches).refusal(uses.mcp_consumer("github"), skills=False)}
            for switches in NARROWINGS],
        "service_changed_words": services.SERVICE_CHANGED_WORDS,
        "service_changed_reason": services.REASON_SERVICE_CHANGED,
        "all_chats_one_chat_words": uses.ALL_CHATS_ONE_CHAT_WORDS,
    }


def test_the_screens_rules_file_is_the_servers() -> None:
    want = expected()
    if os.environ.get("MOTET_WRITE_LOCKBOX_RULES") == "1":
        RULES_FILE.write_text(json.dumps(want, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    found = json.loads(RULES_FILE.read_text(encoding="utf-8"))
    assert found == want, ("lockboxRules.json is not what the server holds: run this test with "
                           "MOTET_WRITE_LOCKBOX_RULES=1, then make the web packages' copies agree")
