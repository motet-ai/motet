"""
Motet - Tool Result Formatting Helpers

Copyright (c) 2024-2025 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    Shared helpers for formatting tool results into small, human-readable previews
    and for unwrapping MCP CallToolResult envelopes to text.

    Formats safe, capped previews for:
    - ToolInvocation.preview_observation (UI/debugging)
    - Provider-specific tool transcript rendering fallbacks (optional future use)

    ``TOOL_OUTCOME_KEY`` names the outcome ``core.tool_execution`` decides
    for one call (``{"status": ..., "code"?: ...}``): on its result, and on
    its error details when it raises. The agent loop records that outcome
    on its tool result entry; ``FAILED_TOOL_STATUSES`` are the statuses of
    a failed call, whose history row shows a fixed failure message, never
    the result's text.

    ``extract_text_from_mcp_result`` is the shared MCP unwrap used by:
    - Agentic-loop observation formatting
    - ``core.artifact_read`` of a stored tool result
    - ``core.transform`` ``mcp_text`` (workflow authoring)

    A result with ``main_content`` (a fetched page) is rendered as its title,
    its description, what the call asked for besides the text (``links``,
    ``images``, ``javascript_result``) and then the text. They come first
    because a long result keeps its start.

    ``result_view`` builds the bounded stand-in ``core.tool_execution``
    carries for a result too large to cross the queue, and the view's
    record (``total_chars``, ``head_chars``, ``tail_chars``,
    ``artifact_id``). The command puts the record beside the result under
    ``RESULT_VIEW_KEY``; ``view_record`` reads it back from a response and
    ``tool_result_payload`` gives a response's tool payload.

    Key safety goals:
    - Never echo large base64/binary payloads in previews
    - Prefer readable, structured summaries for common tool families (web search, HTTP, downloads)
    - Always cap output deterministically

Dependencies:
    - json: Safe serialization for dict/list results
    - structlog: a warning when a view leaves out part of a kept field
    - typing: Type hints

Usage:
    from motet.core.tools.result_formatting import (
        format_tool_result_preview,
        extract_text_from_mcp_result,
    )

    preview = format_tool_result_preview(
        tool_name="mcp.files.download_file",
        result={"status": 200, "content_type": "text/vtt", "bytes": 1234, "text": "..."},
        max_chars=200,
    )
    text = extract_text_from_mcp_result({"content": [{"type": "text", "text": "..."}]})

Notes:
    - This module must remain lightweight and avoid importing orchestration code to prevent
      circular imports during worker startup.
    - This is intentionally conservative: if a payload looks binary (e.g., base64 field),
      we emit metadata only.
    - MCP unwrap does not parse Playwright markdown reports; that is ``playwright_result``
      on ``core.transform``.
    - Image content parts are never dumped as base64. After offload they
      appear as ``[image artifact_id=…]``; in-band pixels are redacted.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Dict, Optional, Tuple

import structlog

logger = structlog.get_logger(__name__)


def _cap_chars(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if not text:
        return ""
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "..."


def _extract_text_from_mcp_content(result: Dict[str, Any]) -> Optional[str]:
    """
    Extract text from MCP-style responses:
      {"content": [{"type": "text", "text": "..."}]}
    An embedded resource gives its text; image parts become an artifact
    pointer, never the pixel payload. Resource links are shown by the loop's
    ``Sources:`` block (``citations.source_lines``).
    """
    content_items = result.get("content")
    if not isinstance(content_items, list):
        return None
    parts: list[str] = []
    for item in content_items:
        if isinstance(item, dict):
            if str(item.get("type") or "").lower() == "image":
                artifact_id = str(item.get("artifact_id") or "").strip()
                mime = str(item.get("mimeType") or item.get("mime_type") or "image").strip()
                if artifact_id:
                    parts.append(f"[image artifact_id={artifact_id} mime={mime}]")
                else:
                    parts.append("[image omitted]")
            elif item.get("type") == "text" and "text" in item:
                parts.append(str(item.get("text") or ""))
            elif item.get("type") == "resource" and isinstance(item.get("resource"), dict):
                # An embedded resource's text is content the server returned; a blob is not shown.
                text = item["resource"].get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
            elif "text" in item:
                parts.append(str(item.get("text") or ""))
        elif isinstance(item, str):
            parts.append(item)
    joined = "\n".join([p for p in parts if p])
    return joined or None


def _page_references(label: str, items: Any) -> Optional[str]:
    """A page's ``links`` or ``images`` as a Markdown list, or None when the result carries no such list."""
    if not isinstance(items, list):
        return None
    lines = []
    for item in items:
        if isinstance(item, dict) and item.get("url"):
            text = " ".join(str(item.get("text") or item.get("alt") or "").split())
            lines.append(f"- [{text}]({item['url']})")
    return "\n".join([f"\n{label} ({len(lines)}):", *lines]) if lines else f"\n{label}: none found"


def _page_text(result: Dict[str, Any], main_content: str) -> str:
    """A fetched page as the model reads it: what the call asked for besides the text, then the text."""
    parts: list[str] = []
    if "title" in result:
        parts.append(f"Title: {result['title']}")
    if result.get("description"):
        parts.append(f"Description: {result['description']}")
    for label, key in (("Links", "links"), ("Images", "images")):
        listed = _page_references(label, result.get(key))
        if listed is not None:
            parts.append(listed)
    if "javascript_result" in result:
        from motet.core.tools.observation_media import redact_inband_image_payloads

        value = result["javascript_result"]
        shown = value if isinstance(value, str) else json.dumps(
            redact_inband_image_payloads(value), default=str, ensure_ascii=False)
        parts.append(f"\nScript result:\n{shown}")
    parts.append(f"\nContent:\n{main_content}")
    return "\n".join(parts)


def extract_text_from_mcp_result(result: Any) -> str:
    """
    Extract readable text from an MCP CallToolResult (or similar dict).

    Resolution order:
      1. ``structuredContent.result`` (string, or dict with ``text``)
      2. ``content[]`` text parts (MCP standard)
      3. Common tool fields (``main_content`` with the page's links, images
         and script result, ``text``, string ``result``)
      4. JSON stringification for other dicts; ``str()`` otherwise

    Does not parse Playwright ``### Result`` markdown — that is a separate
    transform op. Pass-through for values that are already strings.
    """
    if not result:
        return ""

    if isinstance(result, dict):
        structured = result.get("structuredContent")
        if isinstance(structured, dict) and "result" in structured:
            text = structured["result"]
            if isinstance(text, str):
                return text
            if isinstance(text, dict) and "text" in text:
                return str(text["text"])

        mcp_text = _extract_text_from_mcp_content(result)
        if mcp_text:
            return mcp_text

        if "main_content" in result:
            main_content = result["main_content"]
            if isinstance(main_content, str):
                return _page_text(result, main_content)
        if isinstance(result.get("text"), str):
            return str(result["text"])
        result_value = result.get("result")
        if isinstance(result_value, str):
            return result_value

        from motet.core.tools.observation_media import redact_inband_image_payloads

        return json.dumps(redact_inband_image_payloads(result), indent=2)

    if isinstance(result, str):
        return result

    return str(result)


def tool_result_payload(response: Any) -> Any:
    """The tool's own payload from a ``core.tool_execution`` response: its ``result``.

    The response also carries ``tool_name``, ``executed``, ``duration_ms``,
    ``tool_outcome`` and sometimes ``artifact_id`` and ``result_view``; a
    caller that runs a tool for its output reads only this. Storage, the
    view and ``motet.tools.execute`` all read the payload here, so the
    stored copy is the payload a caller gets.
    """
    return response["result"] if isinstance(response, dict) and "result" in response else response


#: Key of a result view: the text's full length, the head and tail it keeps and the artifact with all of it.
RESULT_VIEW_KEY = "result_view"  # on the tool_execution response, beside ``result``

#: Keys ``extract_text_from_mcp_result`` reads before ``text``; a view drops them so its ``text`` is what is read.
_TEXT_SOURCE_KEYS = ("structuredContent", "content", "main_content", "result", "text")

#: A field of the result a view keeps beside its text: at most this many characters of JSON.
_VIEW_FIELD_MAX_CHARS = 2000

#: Fields a view keeps even when long, up to a quarter of the view: ``meta`` (a fan-out's child cards and
#: fetched-page keys) and the media references the loop attaches to the reply or the next step.
_VIEW_KEPT_KEYS = ("meta", "media", "staged_media")
_VIEW_KEPT_SHARE = 4


def result_view(
    result: Dict[str, Any], *, max_chars: int, artifact_id: Optional[str]
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """A bounded stand-in for a tool result too large to carry whole, and what it stands in for.

    The view's ``text`` is the head (three quarters of what the kept fields
    leave of ``max_chars``) and the tail (the rest) of the result's text as
    ``extract_text_from_mcp_result`` renders it, cut on line boundaries,
    with a line between them in the loop's own marker form: the
    characters left out and the ``core.artifact_read`` call that reads them. Small fields of the result (its status, its
    ``cache_control``, a short ``sources`` list) are kept, and so are its
    ``meta`` (a fan-out's child cards and fetched-page keys) and its media
    references, up to a quarter of ``max_chars``; the text fields it was
    rendered from are not.

    The second value is the view's record: ``total_chars`` (the full
    text's length), ``head_chars`` and ``tail_chars`` (how much of each end
    the view's text holds) and ``artifact_id``. ``core.tool_execution``
    puts it on its response under ``RESULT_VIEW_KEY``, beside the result
    and never inside it, so nothing a tool returns can pass for one. An
    offset into the view's head or tail is the same offset in the artifact
    as ``core.artifact_read`` renders it.
    """
    view: Dict[str, Any] = {}
    for key, value in result.items():
        if key in _TEXT_SOURCE_KEYS:
            continue
        if key in _VIEW_KEPT_KEYS:
            field = _view_kept(key, value, max_chars=max(max_chars // _VIEW_KEPT_SHARE, _VIEW_FIELD_MAX_CHARS))
            if field is not None:
                view[key] = field
        elif _json_chars(value) <= _VIEW_FIELD_MAX_CHARS:
            view[key] = value
    # The text gets what the kept fields leave, so the whole view stays near ``max_chars``.
    budget = max(max_chars - _json_chars(view), max_chars // 2, 1)
    text = extract_text_from_mcp_result(result)
    head_end = cut_back_to_line(text, max(budget * 3 // 4, 1))
    tail_start = cut_forward_to_line(text, max(len(text) - max(budget // 4, 1), head_end))
    left_out = f"characters {head_end:,}-{tail_start:,} of {len(text):,} not shown"
    if artifact_id:
        from motet.core.tools.name_hints import model_tool_name

        stored = f"read on with {model_tool_name('core.artifact_read')} artifact_id={artifact_id} offset_chars={head_end}"
    else:
        stored = "they were not stored"
    if len(text) <= budget:  # the bulk was in fields the text leaves out (an image's bytes)
        head_end = tail_start = len(text)
        view["text"] = text
    else:
        head = text[:head_end]
        joint = "" if head.endswith("\n") else "\n"
        view["text"] = f"{head}{joint}...[{left_out}; {stored}]...\n{text[tail_start:]}"
    return view, {"total_chars": len(text), "head_chars": head_end, "tail_chars": len(text) - tail_start,
                  "artifact_id": artifact_id}


def view_record(response: Any) -> Optional[Dict[str, Any]]:
    """The view record on a ``core.tool_execution`` response, or None when its result crossed whole.

    Only the response's own ``RESULT_VIEW_KEY`` counts, and only with whole
    numbers for its three lengths: the command sets it, a tool cannot.
    """
    record = response.get(RESULT_VIEW_KEY) if isinstance(response, dict) else None
    if not isinstance(record, dict):
        return None
    lengths = [record.get(key) for key in ("total_chars", "head_chars", "tail_chars")]
    if not all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in lengths):
        return None
    return record


def _json_chars(value: Any) -> int:
    """Characters of ``value`` as JSON; past any limit when it does not serialize."""
    try:
        return len(json.dumps(value, default=str))
    except (TypeError, ValueError):
        return sys.maxsize


def _view_kept(key: str, value: Any, *, max_chars: int) -> Any:
    """A kept field for a view: whole when it fits ``max_chars``; a dict keeps each field that does.

    The loop reads a fan-out's child cards and fetched-page keys from
    ``meta`` and the media it attaches from ``media`` / ``staged_media``.
    What does not fit (a long fetched-page list) is left out and logged.
    """
    if _json_chars(value) <= max_chars:
        return value
    if isinstance(value, dict):
        kept = {name: field for name, field in value.items() if _json_chars(field) <= max_chars}
        logger.warning("result_view_field_cut", field=key, left_out=sorted(set(value) - set(kept)),
                       max_chars=max_chars)
        return kept
    logger.warning("result_view_field_cut", field=key, left_out=[key], max_chars=max_chars)
    return None


def cut_back_to_line(text: str, end: int) -> int:
    """``end``, moved back to just after a newline in the last tenth before it when there is one."""
    if end >= len(text):
        return len(text)
    newline = text.rfind("\n", end - end // 10, end)
    return newline + 1 if newline >= 0 else end


def cut_forward_to_line(text: str, start: int) -> int:
    """``start``, moved forward to the start of a line in the next tenth of what follows when there is one."""
    if start <= 0:
        return 0
    newline = text.find("\n", start - 1, start + (len(text) - start) // 10)
    return newline + 1 if newline >= 0 else start


def _looks_like_binary_payload(result: Dict[str, Any]) -> bool:
    """
    Heuristic: if the tool returned base64 or bytes-ish payload, avoid emitting it.
    """
    # Common fields used by tools that return raw/binary content.
    if "base64" in result:
        return True
    # Some tools may return large byte blobs under generic keys.
    for k in ("bytes", "content_bytes", "blob", "payload_bytes"):
        v = result.get(k)
        if isinstance(v, (bytes, bytearray)):
            return True
    return False


def _format_download_preview(tool_name: str, result: Dict[str, Any], max_chars: int) -> str:
    """
    Special-case for download-style tools (a tool whose name says "download").
    Never echo base64 content; only show text preview when present.
    """
    url = str(result.get("url") or "")
    content_type = str(result.get("content_type") or result.get("mime_type") or "")
    filename = result.get("filename")
    size_bytes = result.get("bytes")
    status = result.get("status")

    meta_parts: list[str] = []
    if url:
        meta_parts.append(f"url={url}")
    if content_type:
        meta_parts.append(f"content_type={content_type}")
    if isinstance(status, int):
        meta_parts.append(f"status={status}")
    if isinstance(size_bytes, int):
        meta_parts.append(f"bytes={size_bytes}")
    if filename:
        meta_parts.append(f"filename={filename}")
    meta = ", ".join(meta_parts) if meta_parts else "download"

    # Prefer text preview if present.
    text = result.get("text")
    if isinstance(text, str) and text:
        return _cap_chars(f"{tool_name}({meta})\n{text}", max_chars=max_chars)

    # Otherwise, explicitly avoid base64/binary.
    if "base64" in result:
        return _cap_chars(f"{tool_name}({meta}) [base64 omitted]", max_chars=max_chars)

    return _cap_chars(f"{tool_name}({meta})", max_chars=max_chars)


def _format_web_search_preview(result: Dict[str, Any], max_chars: int) -> str:
    query = str(result.get("query") or "")
    main_content = result.get("main_content")
    results = result.get("results")

    parts: list[str] = []
    if query:
        parts.append(f"Search Query: {query}")

    if isinstance(main_content, str) and main_content.strip():
        parts.append(main_content.strip())

    # Add a tiny top-N summary when results are structured.
    if isinstance(results, list) and results:
        summaries: list[str] = []
        for r in results[:3]:
            if not isinstance(r, dict):
                continue
            title = str(r.get("title") or "").strip()
            url = str(r.get("url") or "").strip()
            if title and url:
                summaries.append(f"- {title} ({url})")
            elif title:
                summaries.append(f"- {title}")
        if summaries:
            parts.append("Top Results:\n" + "\n".join(summaries))

    preview = "\n\n".join([p for p in parts if p])
    return _cap_chars(preview or "Web search completed.", max_chars=max_chars)


def _format_http_preview(tool_name: str, result: Dict[str, Any], max_chars: int) -> str:
    status = result.get("status")
    url = str(result.get("url") or "")
    title = str(result.get("title") or "")

    # Prefer main_content/text snippet
    body = ""
    if isinstance(result.get("main_content"), str):
        body = str(result.get("main_content") or "")
    elif isinstance(result.get("text"), str):
        body = str(result.get("text") or "")

    head = f"{tool_name}"
    meta: list[str] = []
    if isinstance(status, int):
        meta.append(f"status={status}")
    if url:
        meta.append(f"url={url}")
    if title:
        meta.append(f"title={title}")
    if meta:
        head += "(" + ", ".join(meta) + ")"

    if body:
        return _cap_chars(f"{head}\n{body}", max_chars=max_chars)
    return _cap_chars(head, max_chars=max_chars)


# Tool-call statuses that mean the call failed (a tool summary row, a loop tool result).
FAILED_TOOL_STATUSES = frozenset({"error", "failed"})

# Where core.tool_execution puts the outcome it decided for one call:
# {"status": "success" | "error" | "auth_required", "code": <public error code, on error>}.
# It is a key of the command's result, and an attribute of the exception it
# raises (so it lands in the error envelope's details).
TOOL_OUTCOME_KEY = "tool_outcome"


def format_tool_result_preview(tool_name: str, result: Any, *, max_chars: int = 200) -> str:
    """
    Format a tool result into a small, readable preview suitable for ToolInvocation.preview_observation.
    """
    if result is None:
        return ""

    if isinstance(result, str):
        return _cap_chars(result, max_chars=max_chars)

    if isinstance(result, dict):
        # Prefer MCP content array extraction.
        mcp_text = _extract_text_from_mcp_content(result)
        if mcp_text:
            return _cap_chars(mcp_text, max_chars=max_chars)

        # Download tool special-casing (never show base64).
        tl = tool_name.lower().strip()
        if "download" in tl:
            return _format_download_preview(tool_name, result, max_chars=max_chars)

        # Web search summary
        if tl in {"web_search", "core.web_search"}:
            return _format_web_search_preview(result, max_chars=max_chars)

        # HTTP-ish summary
        if tl.startswith("http_") or tl.startswith("core.http_") or tl in {"http_get", "http_post", "core.http_get", "core.http_post"}:
            return _format_http_preview(tool_name, result, max_chars=max_chars)

        # If it looks binary, hide it.
        if _looks_like_binary_payload(result):
            # Try to emit metadata only.
            meta = {k: result.get(k) for k in ("status", "content_type", "bytes", "filename", "url") if k in result}
            if meta:
                return _cap_chars(f"{tool_name}({json.dumps(meta, ensure_ascii=False)}) [payload omitted]", max_chars=max_chars)
            return _cap_chars(f"{tool_name} [payload omitted]", max_chars=max_chars)

        # Common text/result fields
        if isinstance(result.get("text"), str):
            return _cap_chars(str(result.get("text") or ""), max_chars=max_chars)
        if isinstance(result.get("result"), str):
            return _cap_chars(str(result.get("result") or ""), max_chars=max_chars)

        # Compact JSON fallback
        try:
            return _cap_chars(json.dumps(result, ensure_ascii=False), max_chars=max_chars)
        except Exception:
            return _cap_chars(str(result), max_chars=max_chars)

    # Fallback for lists/other objects
    try:
        return _cap_chars(json.dumps(result, ensure_ascii=False), max_chars=max_chars)
    except Exception:
        return _cap_chars(str(result), max_chars=max_chars)


#: The most characters of a tool result, and of an error result, that later turns' history keeps.
HISTORY_RESULT_CHARS = 200
HISTORY_ERROR_CHARS = 500


def whole_result_text(result: Any, *, max_chars: int) -> Optional[str]:
    """``result`` as text with nothing left out, when that fits ``max_chars``; else None.

    A string is itself, an MCP result that holds only text is that text, and
    anything else is its JSON. A result with binary content has no such text.
    """
    if result is None:
        return ""
    text = result if isinstance(result, str) else _only_mcp_text(result)
    if text is None:
        if isinstance(result, dict) and _looks_like_binary_payload(result):
            return None
        try:
            text = json.dumps(result, ensure_ascii=False)
        except (TypeError, ValueError):
            return None
    return text if len(text) <= max_chars else None


def _only_mcp_text(result: Any) -> Optional[str]:
    """The text of an MCP result whose content is all text and says nothing else, or None."""
    items = result.get("content") if isinstance(result, dict) else None
    if not isinstance(items, list) or not items:
        return None
    if not all(isinstance(i, dict) and i.get("type") == "text" and isinstance(i.get("text"), str) for i in items):
        return None
    text = "\n".join(i["text"] for i in items)
    rest = {k: v for k, v in result.items() if k != "content" and v not in (None, False, {})}
    return text if rest in ({}, {"structuredContent": {"result": text}}) else None


def rest_of_result_hint(artifact_id: Optional[str]) -> str:
    """How the model gets the part of a tool result that is no longer in front of it."""
    if artifact_id:
        from motet.core.tools.name_hints import model_tool_name

        return (f"All of it is saved: call {model_tool_name('core.artifact_read')} with "
                f"artifact_id \"{artifact_id}\" to read it.")
    return ("The rest was not saved. Only running the tool again would give it: do that only if you need it "
            "and running it again changes nothing.")


def cut_result_note(artifact_id: Optional[str]) -> str:
    """What a later turn is told beside a result its history holds only a preview of."""
    return f"Cut: only a preview of this result is kept here. {rest_of_result_hint(artifact_id)}"


__all__ = [
    "HISTORY_ERROR_CHARS",
    "HISTORY_RESULT_CHARS",
    "cut_result_note",
    "rest_of_result_hint",
    "whole_result_text",
    "FAILED_TOOL_STATUSES",
    "RESULT_VIEW_KEY",
    "TOOL_OUTCOME_KEY",
    "extract_text_from_mcp_result",
    "format_tool_result_preview",
    "result_view",
    "tool_result_payload",
    "view_record",
]


