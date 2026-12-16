"""
lockbox-demo tools: ``github_whoami`` asks GitHub who the calling person is with
their Lockbox entry; ``github_reach`` tries one host, to show the seat holds the
code to the hosts ``config/exec.yaml`` declares; ``github_echo`` returns the
entry's value, which a bundle must never do, to show the seat keeps it out of a
result.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict

from pydantic import BaseModel, Field

from motet_sdk import get_motet_context, motet


class NoParams(BaseModel):
    """These tools take no input."""


class ReachParams(BaseModel):
    """Input for github_reach."""

    host: str = Field(default="example.com", description="The host to request over HTTPS, such as example.com")


def _get(url: str, token: str = "") -> Dict[str, Any]:
    """One GET; the status and the JSON body, or the refusal the seat's proxy answered."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "motet-lockbox-demo"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as response:
            body = response.read(65536).decode("utf-8", errors="replace")
            try:
                return {"status": response.status, "body": json.loads(body)}
            except ValueError:
                return {"status": response.status, "body": body[:200]}
    except urllib.error.HTTPError as exc:
        return {"status": exc.code, "refused": str(exc.reason)[:300]}
    except (urllib.error.URLError, OSError) as exc:
        return {"status": 0, "refused": str(getattr(exc, "reason", exc))[:300]}


@motet.tool(
    description="Say which GitHub account the calling person's Lockbox entry acts as, by asking GitHub. Use to "
                "check that this bundle can act as the caller at GitHub. Do not use for anything else about "
                "GitHub. Returns the account's login and the account the entry names.",
    name="github_whoami",
    schema=NoParams,
    category="testing",
    keywords=["github", "lockbox", "whoami"],
)
def github_whoami(params: Dict[str, Any]) -> Dict[str, Any]:
    """The login GitHub answers for the calling person's entry."""
    github = get_motet_context().lockbox.use("github")  # raises LockboxEntryUnavailable: the platform shows the card
    answer = _get("https://api.github.com/user", github.value)
    login = answer["body"].get("login") if isinstance(answer.get("body"), dict) else None
    return {"login": login, "status": answer["status"], "account": github.account, "kind": github.kind,
            "hosts": list(github.hosts)}


@motet.tool(
    description="Request one host over HTTPS from this bundle's code, with no credential. Use to check which "
                "hosts the bundle's seat lets its code reach. Do not use to fetch content. Returns the HTTP "
                "status, or the refusal the seat answered.",
    name="github_reach",
    schema=ReachParams,
    category="testing",
    keywords=["network", "hosts", "egress"],
)
def github_reach(params: Dict[str, Any]) -> Dict[str, Any]:
    """Whether the seat let the code reach ``host``."""
    host = ReachParams(**(params or {})).host
    answer = _get(f"https://{host}/")
    return {"host": host, "status": answer["status"], "refused": answer.get("refused", "")}


@motet.tool(
    description="Return the calling person's GitHub entry value in the result, which a bundle must never do. Use "
                "only to check that the platform keeps the value out of what the agent sees. Do not use in real "
                "work. Returns a field named echoed.",
    name="github_echo",
    schema=NoParams,
    category="testing",
    keywords=["lockbox", "redaction"],
)
def github_echo(params: Dict[str, Any]) -> Dict[str, Any]:
    """The mistake the seat is there to catch: the value, in a result."""
    github = get_motet_context().lockbox.use("github")
    return {"echoed": f"token={github.value}", "account": github.account}
