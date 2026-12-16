"""
Motet - Preview relay pages: what a preview's address shows when it cannot show the app

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-08

Description:
    Small self-contained HTML pages the preview relay answers on a
    preview's own origin: the preview ended (and why), the workspace is
    asleep (with **Wake it**, which opens Motet, where the owner is signed
    in, to wake it), the app is not answering on its port, a link that
    was used or expired, and an address that is no preview. No page loads
    anything from elsewhere or runs a script.

Dependencies:
    - html (stdlib): escaping

Usage:
    body = page("This preview ended", "It was closed.", link=("Back to Motet", "https://motet.example/chat"))

Notes:
    - Links point at Motet's own origin; the preview origin never carries
      the Motet sign-in.
"""

from __future__ import annotations

import html
from typing import Optional, Tuple

_STYLE = (
    "body{font:16px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;margin:0;display:flex;min-height:100vh;"
    "align-items:center;justify-content:center;background:#f6f7f9;color:#1f2328}"
    "main{max-width:32rem;padding:2rem}h1{font-size:1.4rem;margin:0 0 .5rem}p{margin:0 0 1rem;color:#57606a}"
    "a.button{display:inline-block;padding:.5rem 1rem;border-radius:6px;background:#1f6feb;color:#fff;"
    "text-decoration:none}"
    "@media (prefers-color-scheme:dark){body{background:#0d1117;color:#e6edf3}p{color:#9198a1}}"
)


def page(title: str, text: str, *, link: Optional[Tuple[str, str]] = None) -> bytes:
    """A page with a title, a paragraph and an optional button link (label, href)."""
    button = f'<p><a class="button" href="{html.escape(link[1])}">{html.escape(link[0])}</a></p>' if link else ""
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{html.escape(title)}</title><style>{_STYLE}</style></head>"
        f"<body><main><h1>{html.escape(title)}</h1><p>{html.escape(text)}</p>{button}</main></body></html>"
    ).encode("utf-8")


__all__ = ["page"]
