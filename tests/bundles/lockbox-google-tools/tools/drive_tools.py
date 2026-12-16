"""
lockbox-google-tools: ``drive_count`` asks Google Drive, as the calling person,
how many files a first page lists, with the person's Lockbox sign-in. The
manifest asks the sign-in to hold the Drive scope, so a sign-in without it is
answered with the Reconnect card instead of a value.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Dict

from pydantic import BaseModel

from motet_sdk import get_motet_context, motet

URL = "https://www.googleapis.com/drive/v3/files?pageSize=10&fields=files(id)"


class NoParams(BaseModel):
    """This tool takes no input."""


@motet.tool(
    description="Count the files on the first page of the calling person's Google Drive, read only. Use to check "
                "that this bundle can act as the caller at Google with the Drive scope. Do not use for anything "
                "else. Returns the HTTP status and the count, never a file's content.",
    name="drive_count",
    schema=NoParams,
    category="testing",
    keywords=["google", "drive", "lockbox", "scopes"],
)
def drive_count(params: Dict[str, Any]) -> Dict[str, Any]:
    """How many files Drive's first page lists for the caller."""
    google = get_motet_context().lockbox.use("google_workspace")  # needs_scopes raises: the platform shows Reconnect
    request = urllib.request.Request(URL, headers={"Authorization": f"Bearer {google.value}"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = json.loads(response.read(65536).decode("utf-8", errors="replace"))
            return {"status": response.status, "count": len(body.get("files", [])), "account": google.account}
    except urllib.error.HTTPError as exc:
        return {"status": exc.code, "refused": str(exc.reason)[:200]}
    except (urllib.error.URLError, OSError) as exc:
        return {"status": 0, "refused": str(getattr(exc, "reason", exc))[:200]}
