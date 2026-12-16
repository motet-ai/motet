"""
Motet - Shared API Models

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-29

Description:
    Shared Pydantic models used across multiple API endpoints. Models that are
    used by more than one API live here to avoid duplication.

    - ``PrincipalLabel``: who a principal id is (display name and email from
      the tenant's principal directory). The audit and cost APIs return a
      map of these beside rows that name principals by id.
    - ``TurnCitation``: a source the turn's tools showed the model, a place
      in the person's files (``kind: file``) or a link from web search, a
      bundle tool or an MCP tool (``kind: link``); the chat response and
      conversation history return a turn's list.

Dependencies:
    - pydantic: Data validation and serialization

Usage:
    from motet.interfaces.api.shared.models import PrincipalLabel, TurnCitation

    class MyList(BaseModel):
        principals: Dict[str, PrincipalLabel] = Field(default_factory=dict, description="...")

    citations: List[TurnCitation] = Field(default_factory=list, description="...")

Notes:
    - Models used by only one API stay in that API's file.
"""

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


class TurnCitation(BaseModel):
    """A source the turn's tools showed the model: a place in the person's files, or a link."""
    citation_id: str = Field(..., description="Citation number within the turn, in the order the model first saw it",
                             json_schema_extra={"example": "S1"})
    kind: Literal["file", "link"] = Field(..., description=(
        "``file``: a place in the person's files (artifact_id, file, api_path). ``link``: a web page or a record "
        "a web search, bundle tool or MCP tool returned (title, url or record_id, source)"),
                                          json_schema_extra={"example": "file"})
    artifact_id: Optional[str] = Field(default=None, description="The file's artifact id (file citations)",
                                       json_schema_extra={"example": "a1b2c3"})
    file: Optional[str] = Field(default=None, description="The file's name (file citations)",
                                json_schema_extra={"example": "master-services-agreement.pdf"})
    title: Optional[str] = Field(default=None, description="The link's title, plain text (link citations)",
                                 json_schema_extra={"example": "What's New In Python 3.13"})
    url: Optional[str] = Field(default=None, description="The link's http or https URL, when it has one",
                               json_schema_extra={"example": "https://docs.python.org/3/whatsnew/3.13.html"})
    record_id: Optional[str] = Field(default=None, description=(
        "The record the link names in the tool's own system, when it has no web URL"),
                                     json_schema_extra={"example": "KB-7"})
    source: Optional[str] = Field(default=None, description=(
        "Who returned the link: core.web_search, the bundle, or the MCP server"),
                                  json_schema_extra={"example": "core.web_search"})
    page: Optional[int] = Field(default=None, description="Page the passage, read or link starts on",
                                json_schema_extra={"example": 81})
    section: Optional[str] = Field(default=None, description="Section (heading path) of the passage or read",
                                   json_schema_extra={"example": "Limitation of Liability"})
    snippet: Optional[str] = Field(default=None, description=(
        "The sentences of a passage or link snippet that best match the query and the reply, up to 240 characters"),
                                   json_schema_extra={"example": "Each party's total liability under this Agreement..."})
    label: str = Field(..., description="Display label: file, page and section, or the link's title and page",
                       json_schema_extra={"example": "master-services-agreement.pdf, page 81"})
    tool_name: Optional[str] = Field(default=None, description="The tool that showed it",
                                     json_schema_extra={"example": "core.search_artifacts"})
    api_path: Optional[str] = Field(default=None, description="Where to download the file's bytes (file citations)",
                                    json_schema_extra={"example": "/api/v1/artifacts/a1b2c3/download"})
    cited: bool = Field(default=False, description=(
        "Whether the reply names it: a file's page, section or name; a link's URL, record id, title or host"),
                        json_schema_extra={"example": True})
    project_file: bool = Field(default=False, description="Another person's file shared with the project",
                               json_schema_extra={"example": False})


class PrincipalLabel(BaseModel):
    """Who a principal id is: the name and email its identity provider last sent."""

    principal_id: str = Field(..., description="Principal id (the identity provider's subject)",
                              json_schema_extra={"example": "2e42ed13-8328-4b1e-9d6f-0c1a2b3c4d5e"})
    display_name: Optional[str] = Field(None, description="Display name, when the identity provider sent one",
                                        json_schema_extra={"example": "Acme Admin"})
    email: Optional[str] = Field(None, description="Email address, when the identity provider sent one",
                                 json_schema_extra={"example": "admin@acme.localhost"})
    last_seen_at: Optional[datetime] = Field(None, description="When the API last authenticated this principal")
