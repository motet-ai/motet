"""
Motet - Turn Citations

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    The sources a turn's tools showed the model, as citations a client can
    open. ``tool_sources`` reads one successful tool result and returns its
    sources; the agent loop keeps them on that tool's summary row and shows
    the model each link source (``source_lines``) beside the result.

    - File sources come from ``core.search_artifacts`` and
      ``core.artifact_read``: artifact id, file, page, section, and for a
      search passage its text and the search's query.
    - Link sources come from ``core.web_search`` (its results), a bundle
      tool's ``sources`` result field (title, ``url`` or ``record_id``,
      snippet, page) and an MCP tool's resource links and embedded
      resources. Each has a title, an ``http``/``https`` URL or a record id,
      and ``source``: the bundle, the MCP server or ``core.web_search``.

    ``turn_citations`` turns a turn's summary rows into its citations: one
    per file place (artifact, page, section) or link (URL or record id,
    page), in the order the model first saw them, numbered ``S1``, ``S2``...
    with ``kind`` (``file`` or ``link``), a display label, a snippet (the
    sentences that share the most terms with the query and the reply), a
    file's API path and ``project_file`` for another person's file shared
    with the project, and ``cited`` when the reply names it.

Dependencies:
    - motet.core.retrieval.terms.tokenize: the query, reply and sentence terms a snippet is chosen by

Usage:
    from motet.core.tools.citations import source_lines, tool_sources, turn_citations

    sources = tool_sources("core.web_search", result)
    observation = source_lines(sources, observation) + observation
    row["sources"] = sources
    citations = turn_citations(tool_summaries, reply)

Notes:
    - A citation is a source the model was shown. File tools show their
      places in their own result; a link source is shown by
      ``source_lines`` unless the observation already names its URL or
      record id, so a link the model never read is never cited.
    - ``cited`` for a file place: its page in one of the forms models write
      (``page 81``, ``p. 81``, ``pp. 80-82``, ``pages 80 and 81``,
      ``página 81``, ``Seite 81``), with its file named too when another
      shown file has a citation on that page; without a page, its section,
      or its file when it has no section. For a link: its URL, its record id,
      its title (8 characters or more), or its host when no other link
      citation shares that host.
    - Link fields are plain text: control and format characters are
      dropped and whitespace collapsed. A URL is at most ``URL_CHARS``
      characters, ``http`` or ``https`` with a host and no user info;
      anything else is dropped (an MCP resource URI that is not a web URL
      is its record id). A title is at most ``TITLE_CHARS``, a record id
      ``RECORD_ID_CHARS``; a result gives at most ``SOURCES_PER_RESULT``.
    - Sources sit on the loop's tool summary rows, so they survive the loop's
      iterations, suspend and resume. A source holds its passage text
      (``passage``, at most ``PASSAGE_CHARS``) and query until the turn's
      citations are built; a citation carries neither.
    - A snippet's sentences are split at sentence punctuation with line
      breaks read as spaces (extracted PDF text wraps mid-sentence); a query
      term counts twice a reply term, and with no shared term the snippet is
      the passage's opening.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

#: Tools whose results name places in the person's files.
FILE_SOURCE_TOOLS = ("core.search_artifacts", "core.artifact_read")
#: The core tool whose results are web pages.
WEB_SEARCH_TOOL = "core.web_search"
#: Characters of a passage kept as a citation's snippet.
SNIPPET_CHARS = 240
#: Characters of a passage a source keeps until the turn's citations are built.
PASSAGE_CHARS = 4000
#: Longest URL a link source keeps.
URL_CHARS = 2048
#: Longest title a link source keeps.
TITLE_CHARS = 200
#: Longest record id a link source keeps.
RECORD_ID_CHARS = 200
#: Most link sources one tool result gives.
SOURCES_PER_RESULT = 20
#: A title shorter than this does not mark a link cited on its own.
_TITLE_MATCH_CHARS = 8
#: A sentence shorter than this is joined with the next one in a snippet.
_SHORT_SENTENCE = 120
_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+")
_PAGE_REF = re.compile(
    r"\b(?:pages?|pp?\.|pg\.?|p[áa]ginas?|seiten?)\s*"
    r"(\d+(?:\s*(?:[-–,]|and|to|e|y|und|bis)\s*\d+)*)",
    re.IGNORECASE,
)
_RANGE_SEP = re.compile(r"\s*(?:[-–]|to|bis)\s*", re.IGNORECASE)
_LIST_SEP = re.compile(r"\s*(?:,|and|e|y|und)\s*", re.IGNORECASE)


def _page(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _snippet(text: str, query: str, reply: str) -> str:
    """The passage's sentences sharing the most terms with the query and the reply; its opening when none do."""
    from motet.core.retrieval.terms import tokenize

    sentences = [s for s in _SENTENCE_END.split(" ".join(text.split())) if s]
    asked, answered = set(tokenize(query or "")), set(tokenize(reply or ""))
    best, best_score = 0, 0
    for index, sentence in enumerate(sentences):
        terms = set(tokenize(sentence))
        score = 2 * len(asked & terms) + len(answered & terms)
        if score > best_score:
            best, best_score = index, score
    chosen = sentences[best:] if best_score else sentences
    snippet = chosen[0] if chosen else ""
    for sentence in chosen[1:]:
        if len(snippet) >= _SHORT_SENTENCE:
            break
        snippet += " " + sentence
    snippet = " ".join(snippet.split())
    return snippet if len(snippet) <= SNIPPET_CHARS else snippet[: SNIPPET_CHARS - 1].rstrip() + "…"


def _with_passage(source: Dict[str, Any], passage: Any, query: str) -> Dict[str, Any]:
    if isinstance(passage, str) and passage.strip():
        source["passage"] = passage[:PASSAGE_CHARS]
        source["query"] = query
    return source


def _file_source(artifact_id: Any, file: Any, page: Any, section: Any, passage: Any = "",
                 query: str = "", project_file: bool = False) -> Optional[Dict[str, Any]]:
    if not isinstance(artifact_id, str) or not artifact_id:
        return None
    source: Dict[str, Any] = {"kind": "file", "artifact_id": artifact_id, "file": str(file or artifact_id)}
    if _page(page) is not None:
        source["page"] = page
    if isinstance(section, str) and section.strip():
        source["section"] = section.strip()
    if project_file:
        source["project_file"] = True
    return _with_passage(source, passage, query)


def _file_sources(tool_name: str, result: Dict[str, Any]) -> List[Optional[Dict[str, Any]]]:
    if result.get("status") != "ok":
        return []
    if tool_name == "core.search_artifacts":
        query = str(result.get("query") or "")
        return [
            _file_source(p.get("artifact_id"), p.get("file"), p.get("page"), p.get("section"), p.get("text"),
                         query, project_file=p.get("project_file") is True)
            for p in result.get("passages") or [] if isinstance(p, dict)
        ]
    return [_file_source(result.get("source_artifact_id") or result.get("artifact_id"), result.get("filename"),
                         result.get("page"), result.get("section"), project_file=result.get("project_file") is True)]


def _plain(value: Any, limit: int) -> str:
    """Plain text: no control or format characters, whitespace collapsed, at most ``limit`` characters."""
    if not isinstance(value, str):
        return ""
    text = "".join(ch if unicodedata.category(ch)[0] != "C" else " " for ch in value)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _web_url(value: Any) -> str:
    """The value when it is an ``http``/``https`` URL with a host, no user info and no spaces; else empty."""
    if not isinstance(value, str):
        return ""
    url = value.strip()
    if not url or len(url) > URL_CHARS or any(ch.isspace() or unicodedata.category(ch)[0] == "C" for ch in url):
        return ""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return ""
    if parts.scheme.lower() not in ("http", "https") or not host or "@" in parts.netloc:
        return ""
    return url


def _origin(tool_name: str) -> str:
    """Who gave a link source: the MCP server (``mcp.github``), the bundle, or the core tool."""
    if tool_name.startswith("mcp."):
        return ".".join(tool_name.split(".")[:2])
    if tool_name.startswith("core."):
        return tool_name
    return tool_name.rsplit(".", 1)[0]


def _link_source(item: Any, origin: str, query: str = "") -> Optional[Dict[str, Any]]:
    """A link source from ``{title, url | record_id, snippet, page}``; None without a URL or record id."""
    if not isinstance(item, dict):
        return None
    url = _web_url(item.get("url"))
    record_id = _plain(item.get("record_id"), RECORD_ID_CHARS)
    if not url and not record_id:
        return None
    source: Dict[str, Any] = {"kind": "link", "title": _plain(item.get("title"), TITLE_CHARS) or url or record_id}
    if url:
        source["url"] = url
    if record_id:
        source["record_id"] = record_id
    if _page(item.get("page")) is not None:
        source["page"] = item["page"]
    source["source"] = origin
    return _with_passage(source, _plain(item.get("snippet"), PASSAGE_CHARS), query)


def _mcp_items(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """An MCP result's resource links and embedded resources as ``{title, url | record_id, snippet}``."""
    items: List[Dict[str, Any]] = []
    for part in result.get("content") or []:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        resource = part if kind == "resource_link" else part.get("resource") if kind == "resource" else None
        if not isinstance(resource, dict):
            continue
        uri = resource.get("uri")
        url = _web_url(uri)
        items.append({
            "title": resource.get("title") or resource.get("name"),
            "url": url,
            "record_id": "" if url else uri,
            "snippet": resource.get("description") if kind == "resource_link" else resource.get("text"),
        })
    return items


def _link_items(tool_name: str, result: Dict[str, Any]) -> List[Any]:
    if tool_name == WEB_SEARCH_TOOL:
        if result.get("status") != "success":
            return []
        return [
            {"title": r.get("title"), "url": r.get("url"), "snippet": r.get("content")}
            for r in result.get("results") or [] if isinstance(r, dict)
        ]
    if tool_name.startswith("mcp."):
        return _mcp_items(result)
    if tool_name.startswith("core."):
        return []
    sources = result.get("sources")
    return sources if isinstance(sources, list) else []


def tool_sources(tool_name: str, result: Any) -> List[Dict[str, Any]]:
    """The sources one successful tool result showed the model: file places, or links with ``kind: link``."""
    if not isinstance(result, dict):
        return []
    if tool_name in FILE_SOURCE_TOOLS:
        return [source for source in _file_sources(tool_name, result) if source is not None]
    origin = _origin(tool_name)
    query = str(result.get("query") or "") if tool_name == WEB_SEARCH_TOOL else ""
    out: List[Dict[str, Any]] = []
    for item in _link_items(tool_name, result):
        source = _link_source(item, origin, query)
        if source is not None:
            out.append(source)
            if len(out) == SOURCES_PER_RESULT:
                break
    return out


def source_lines(sources: List[Dict[str, Any]], observation: str) -> str:
    """A ``Sources:`` block naming each link source the observation does not already name; empty when none."""
    lines = []
    for source in sources:
        if source.get("kind") != "link":
            continue
        ref = source.get("url") or source.get("record_id") or ""
        if not ref or ref in observation:
            continue
        lines.append(f"- {source['title']} <{ref}>" if source["title"] != ref else f"- <{ref}>")
    return "Sources:\n" + "\n".join(lines) + "\n\n" if lines else ""


def _label(source: Dict[str, Any]) -> str:
    label = str(source["title"] if source.get("kind") == "link" else source["file"])
    if "page" in source:
        label += f", page {source['page']}"
    if "section" in source:
        label += f", section {source['section']}"
    return label


def _pages_named(reply: str) -> Set[int]:
    pages: Set[int] = set()
    for match in _PAGE_REF.finditer(reply):
        for part in _LIST_SEP.split(match.group(1)):
            ends = [int(n) for n in _RANGE_SEP.split(part) if n.isdigit()]
            if len(ends) == 2 and 0 < ends[1] - ends[0] <= 50:
                pages.update(range(ends[0], ends[1] + 1))
            else:
                pages.update(ends)
    return pages


def _file_named(file: str, reply: str) -> bool:
    """Whether the reply names the file: its name, or its name without the extension, separators as spaces."""
    name = file.lower()
    stem = name.rsplit(".", 1)[0]
    spaced = re.sub(r"[-_]+", " ", stem)
    return any(form and form in reply for form in (name, stem, spaced))


def _host(url: str) -> str:
    """The URL's host without a leading ``www.``; empty without a URL."""
    host = (urlsplit(url).hostname or "") if url else ""
    return host[4:] if host.startswith("www.") else host


def _link_cited(citation: Dict[str, Any], reply: str, shared_hosts: Set[str]) -> bool:
    url, record_id, title = citation.get("url", ""), citation.get("record_id", ""), citation["title"].lower()
    host = _host(url)
    return bool(
        (url and url.lower() in reply)
        or (record_id and record_id.lower() in reply)
        or (len(title) >= _TITLE_MATCH_CHARS and title in reply)
        or (host and host not in shared_hosts and host in reply)
    )


def _mark_cited(citations: List[Dict[str, Any]], reply: str) -> None:
    text = (reply or "").lower()
    pages = _pages_named(text)
    files_on_page: Dict[int, Set[str]] = {}
    hosts: Dict[str, int] = {}
    for citation in citations:
        if citation["kind"] == "link":
            host = _host(citation.get("url", ""))
            hosts[host] = hosts.get(host, 0) + 1
        elif citation.get("page") in pages:
            files_on_page.setdefault(citation["page"], set()).add(citation["file"])
    shared_hosts = {host for host, count in hosts.items() if count > 1}
    for citation in citations:
        page = citation.get("page")
        if citation["kind"] == "link":
            cited = _link_cited(citation, text, shared_hosts)
        elif page is not None:
            cited = page in pages and (len(files_on_page[page]) == 1 or _file_named(citation["file"], text))
        elif "section" in citation:
            cited = citation["section"].lower() in text
        else:
            cited = _file_named(citation["file"], text)
        citation["cited"] = cited


def _source_key(source: Dict[str, Any]) -> Optional[Tuple[Any, ...]]:
    """What makes two sources the same citation; None for anything that is not a source."""
    if source.get("kind") == "link":
        return ("link", source.get("url") or f"{source.get('source')}:{source.get('record_id')}", source.get("page"))
    if source.get("kind") == "file":
        return ("file", source.get("artifact_id"), source.get("page"), source.get("section"))
    return None


def turn_citations(tool_summaries: Any, reply: str = "") -> List[Dict[str, Any]]:
    """A turn's citations from its tool summary rows: one per place or link, first seen first, marked when cited."""
    citations: List[Dict[str, Any]] = []
    seen: set[Tuple[Any, ...]] = set()
    for row in tool_summaries if isinstance(tool_summaries, list) else []:
        if not isinstance(row, dict):
            continue
        for source in row.get("sources") or []:
            key = _source_key(source) if isinstance(source, dict) else None
            if key is None or key in seen:
                continue
            seen.add(key)
            place = {k: v for k, v in source.items() if k not in ("passage", "query")}
            passage = source.get("passage")
            if isinstance(passage, str) and passage.strip():
                place["snippet"] = _snippet(passage, str(source.get("query") or ""), reply)
            citation = {"citation_id": f"S{len(citations) + 1}", **place, "label": _label(place),
                        "tool_name": row.get("tool_name")}
            if key[0] == "file":
                citation["api_path"] = f"/api/v1/artifacts/{source['artifact_id']}/download"
            citations.append(citation)
    _mark_cited(citations, reply)
    return citations


__all__ = [
    "FILE_SOURCE_TOOLS",
    "PASSAGE_CHARS",
    "RECORD_ID_CHARS",
    "SNIPPET_CHARS",
    "SOURCES_PER_RESULT",
    "TITLE_CHARS",
    "URL_CHARS",
    "WEB_SEARCH_TOOL",
    "source_lines",
    "tool_sources",
    "turn_citations",
]
