"""local-probe tool: upper-cases text."""
from __future__ import annotations

from typing import Any, Dict

from motet_sdk import motet


@motet.tool(description="Upper-case the text", name="shout")
def shout(params: Dict[str, Any]) -> Dict[str, Any]:
    """Return the text in upper case."""
    return {"status": "success", "text": str(params.get("text") or "").upper()}
