"""
Motet - Tool search evaluation: the catalog the questions are asked against

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    The catalog ``core.tools_search`` is measured against: every builtin
    tool the runtime registers (read from the real registry, so their
    descriptions are the shipped ones) and a fixed set of MCP tools written
    for the evaluation in the shape ``mcp_descriptors_from_listed_tools``
    produces for a real server (canonical ``mcp.<server>.<tool>`` names,
    the tool's description and input schema, the capability keywords the
    watcher infers). The servers and tools are modelled on the real
    Google Workspace, GitHub, Slack, Jira, Notion, Stripe, HubSpot, Zendesk,
    Linear, Confluence, filesystem and weather servers so the distractors
    are the kind an installed stack has: many tools per server, several
    servers with a "create issue" or a "search" verb, names a query may
    mention by fragment.

    ``queries.yaml`` names tools from this catalog; the unit test holds
    every expectation to a tool that exists here.

Dependencies:
    - motet.core.tools.registry / motet.core.tools.builtin: the shipped builtins
    - motet.core.workers.mcp_watcher: the capability keywords a real MCP publish infers

Usage:
    from tests.evaluation.tools_search.catalog import descriptors

    catalog = descriptors()          # publisher descriptors, builtins first
    names = {d["name"] for d in catalog}

Notes:
    - The MCP descriptions are fiction written for the evaluation; no
      vendor's text is copied.
    - A tool name here is canonical (``mcp.server.tool``); the model sees
      the wire form only at the provider boundary.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

EVAL_SOURCE_ID = "tools-search-eval"

# (server, tool, description, parameters as {name: description})
MCP_TOOLS: List[Tuple[str, str, str, Dict[str, str]]] = [
    # Google Workspace
    ("google_workspace", "send_gmail_message", "Send an email from the user's Gmail account to one or more recipients, with a subject and a body; attachments by Drive file id.",
     {"to": "Recipient addresses", "subject": "Subject line", "body": "Message body", "attachment_ids": "Drive file ids to attach"}),
    ("google_workspace", "search_gmail_messages", "Search the user's Gmail with a Gmail query (from:, subject:, newer_than:) and return matching message summaries.",
     {"query": "Gmail search query", "max_results": "How many messages"}),
    ("google_workspace", "get_gmail_message", "Read one Gmail message in full by message id: headers, body and attachment names.", {"message_id": "The message"}),
    ("google_workspace", "create_gmail_draft", "Create a Gmail draft the user can review and send later.", {"to": "Recipients", "subject": "Subject", "body": "Body"}),
    ("google_workspace", "list_calendar_events", "List events on the user's Google Calendar in a time window, soonest first.",
     {"time_min": "Window start", "time_max": "Window end", "calendar_id": "Which calendar"}),
    ("google_workspace", "create_calendar_event", "Create an event on the user's Google Calendar with a title, start, end, attendees and an optional location or video link.",
     {"summary": "Title", "start": "Start time", "end": "End time", "attendees": "Guest addresses", "location": "Where"}),
    ("google_workspace", "update_calendar_event", "Change an existing Google Calendar event's time, title, guests or location.",
     {"event_id": "The event", "summary": "New title", "start": "New start", "end": "New end"}),
    ("google_workspace", "delete_calendar_event", "Remove an event from the user's Google Calendar.", {"event_id": "The event"}),
    ("google_workspace", "list_docs_in_folder", "List the Google Docs inside a Drive folder.", {"folder_id": "The folder"}),
    ("google_workspace", "get_doc_content", "Read a Google Doc's text by document id.", {"document_id": "The document"}),
    ("google_workspace", "create_doc", "Create a new Google Doc with a title and initial text.", {"title": "Title", "content": "Initial text"}),
    ("google_workspace", "search_drive_files", "Find files in the user's Google Drive by name, type or content.", {"query": "What to look for", "mime_type": "File type"}),
    ("google_workspace", "get_drive_file_content", "Download a Drive file's content as text.", {"file_id": "The file"}),
    ("google_workspace", "create_sheet", "Create a new Google Sheets spreadsheet.", {"title": "Title"}),
    ("google_workspace", "read_sheet_values", "Read a cell range from a Google Sheets spreadsheet.", {"spreadsheet_id": "The spreadsheet", "range": "A1 range"}),
    ("google_workspace", "modify_sheet_values", "Write values into a cell range of a Google Sheets spreadsheet.", {"spreadsheet_id": "The spreadsheet", "range": "A1 range", "values": "Rows of values"}),
    ("google_workspace", "list_tasks", "List the user's Google Tasks, optionally only those due by a date.", {"due_before": "Due date"}),
    ("google_workspace", "create_task", "Add a to-do to the user's Google Tasks with a title, notes and a due date.", {"title": "What to do", "notes": "Details", "due": "Due date"}),
    ("google_workspace", "update_task", "Change a Google Task's title, notes, due date or completion.", {"task_id": "The task", "status": "needsAction or completed"}),
    ("google_workspace", "delete_task", "Delete a Google Task.", {"task_id": "The task"}),
    ("google_workspace", "list_contacts", "List the user's Google Contacts, with names, emails and phone numbers.", {"query": "Name to filter by"}),
    # GitHub
    ("github", "create_issue", "Open a new issue in a GitHub repository with a title, body, labels and assignees.",
     {"owner": "Repository owner", "repo": "Repository", "title": "Issue title", "body": "Issue body", "labels": "Labels"}),
    ("github", "list_issues", "List a GitHub repository's issues, filtered by state, labels or assignee.", {"owner": "Owner", "repo": "Repository", "state": "open, closed or all"}),
    ("github", "get_issue", "Read one GitHub issue: title, body, state, labels and comments.", {"owner": "Owner", "repo": "Repository", "issue_number": "The issue"}),
    ("github", "add_issue_comment", "Comment on a GitHub issue or pull request.", {"owner": "Owner", "repo": "Repository", "issue_number": "The issue", "body": "Comment"}),
    ("github", "create_pull_request", "Open a pull request from one branch into another with a title and description.", {"owner": "Owner", "repo": "Repository", "head": "Source branch", "base": "Target branch", "title": "Title"}),
    ("github", "list_pull_requests", "List a repository's pull requests by state.", {"owner": "Owner", "repo": "Repository", "state": "open, closed or all"}),
    ("github", "get_pull_request_diff", "Read the unified diff of a pull request.", {"owner": "Owner", "repo": "Repository", "pull_number": "The pull request"}),
    ("github", "merge_pull_request", "Merge a pull request with a merge, squash or rebase strategy.", {"owner": "Owner", "repo": "Repository", "pull_number": "The pull request", "merge_method": "merge, squash or rebase"}),
    ("github", "search_code", "Search code across GitHub repositories with the code search syntax.", {"q": "Search query"}),
    ("github", "get_file_contents", "Read a file or list a directory in a GitHub repository at a branch or commit.", {"owner": "Owner", "repo": "Repository", "path": "Path", "ref": "Branch or commit"}),
    ("github", "create_branch", "Create a branch in a GitHub repository from another branch.", {"owner": "Owner", "repo": "Repository", "branch": "New branch", "from_branch": "Source branch"}),
    ("github", "list_commits", "List commits on a branch of a GitHub repository.", {"owner": "Owner", "repo": "Repository", "sha": "Branch or commit"}),
    ("github", "create_or_update_file", "Create or replace a file in a GitHub repository with a commit message.", {"owner": "Owner", "repo": "Repository", "path": "Path", "content": "File content", "message": "Commit message"}),
    ("github", "list_releases", "List a repository's releases, newest first.", {"owner": "Owner", "repo": "Repository"}),
    # Slack
    ("slack", "post_message", "Post a message to a Slack channel, optionally as a thread reply.", {"channel_id": "The channel", "text": "Message text", "thread_ts": "Parent message to reply under"}),
    ("slack", "list_channels", "List the Slack channels the workspace has, with ids and topics.", {"limit": "How many"}),
    ("slack", "get_channel_history", "Read the recent messages of a Slack channel.", {"channel_id": "The channel", "limit": "How many messages"}),
    ("slack", "add_reaction", "Add an emoji reaction to a Slack message.", {"channel_id": "The channel", "timestamp": "The message", "reaction": "Emoji name"}),
    ("slack", "search_messages", "Search Slack messages across channels with a text query.", {"query": "Search text", "count": "How many"}),
    ("slack", "send_direct_message", "Send a direct message to one Slack user.", {"user_id": "The user", "text": "Message text"}),
    ("slack", "upload_file", "Upload a file to a Slack channel with a comment.", {"channel_id": "The channel", "content": "File content", "filename": "File name"}),
    # Jira
    ("jira", "create_issue", "Create a Jira issue in a project with a summary, description, issue type and priority.", {"project_key": "Project", "summary": "Summary", "description": "Description", "issue_type": "Bug, Task or Story"}),
    ("jira", "search_issues", "Search Jira issues with a JQL query.", {"jql": "JQL query", "max_results": "How many"}),
    ("jira", "get_issue", "Read one Jira issue by key: fields, status, assignee and comments.", {"issue_key": "The issue, for example PAY-123"}),
    ("jira", "transition_issue", "Move a Jira issue to another workflow status, such as In Progress or Done.", {"issue_key": "The issue", "transition": "Target status"}),
    ("jira", "add_comment", "Add a comment to a Jira issue.", {"issue_key": "The issue", "body": "Comment"}),
    ("jira", "assign_issue", "Assign a Jira issue to a user.", {"issue_key": "The issue", "assignee": "Account id or name"}),
    ("jira", "list_sprints", "List the sprints of a Jira board with their state and dates.", {"board_id": "The board", "state": "active, future or closed"}),
    # Notion
    ("notion", "search_pages", "Search Notion pages and databases by title or content.", {"query": "Search text"}),
    ("notion", "get_page", "Read a Notion page's properties and blocks.", {"page_id": "The page"}),
    ("notion", "create_page", "Create a Notion page under a parent page or in a database.", {"parent_id": "Parent page or database", "title": "Title", "content": "Markdown content"}),
    ("notion", "append_block", "Append text, headings or lists to a Notion page.", {"page_id": "The page", "content": "Markdown to append"}),
    ("notion", "query_database", "Query a Notion database with filters and sorts.", {"database_id": "The database", "filter": "Filter object"}),
    ("notion", "update_page", "Update a Notion page's properties, such as status or owner.", {"page_id": "The page", "properties": "Properties to set"}),
    # Stripe
    ("stripe", "list_customers", "List Stripe customers, optionally filtered by email.", {"email": "Email filter", "limit": "How many"}),
    ("stripe", "create_customer", "Create a Stripe customer with a name and email.", {"name": "Name", "email": "Email"}),
    ("stripe", "list_invoices", "List Stripe invoices for a customer or the whole account.", {"customer": "Customer id", "status": "draft, open, paid or void"}),
    ("stripe", "create_payment_link", "Create a Stripe payment link for a price and quantity.", {"price": "Price id", "quantity": "Quantity"}),
    ("stripe", "list_subscriptions", "List Stripe subscriptions, filtered by customer, price or status.", {"customer": "Customer id", "price": "Price id", "status": "active, past_due or canceled"}),
    ("stripe", "refund_charge", "Refund a Stripe charge or payment intent, fully or for an amount.", {"charge": "Charge or payment intent id", "amount": "Amount in minor units"}),
    # HubSpot
    ("hubspot", "search_contacts", "Search HubSpot contacts by name, email or company.", {"query": "Search text"}),
    ("hubspot", "create_contact", "Create a HubSpot contact with name, email, phone and company.", {"email": "Email", "firstname": "First name", "lastname": "Last name"}),
    ("hubspot", "update_deal", "Update a HubSpot deal's stage, amount or close date.", {"deal_id": "The deal", "properties": "Properties to set"}),
    ("hubspot", "list_deals", "List HubSpot deals by pipeline and stage.", {"pipeline": "Pipeline id", "stage": "Stage id"}),
    ("hubspot", "create_note", "Attach a note to a HubSpot contact, company or deal.", {"object_id": "The record", "body": "Note text"}),
    # Zendesk
    ("zendesk", "list_tickets", "List Zendesk support tickets by status or assignee.", {"status": "new, open, pending or solved", "assignee_id": "Agent"}),
    ("zendesk", "get_ticket", "Read one Zendesk ticket with its comments.", {"ticket_id": "The ticket"}),
    ("zendesk", "create_ticket", "Create a Zendesk support ticket on behalf of a requester.", {"subject": "Subject", "description": "First message", "requester_email": "Requester"}),
    ("zendesk", "update_ticket", "Reply to or change a Zendesk ticket: add a public or internal comment, set status, priority or assignee.", {"ticket_id": "The ticket", "comment": "Reply text", "status": "New status"}),
    ("zendesk", "search_tickets", "Search Zendesk tickets with the Zendesk search syntax.", {"query": "Search query"}),
    # Linear
    ("linear", "create_issue", "Create a Linear issue in a team with a title, description, priority and assignee.", {"team_id": "The team", "title": "Title", "description": "Description", "priority": "0 to 4"}),
    ("linear", "list_issues", "List Linear issues by team, assignee or state.", {"team_id": "The team", "state": "State name"}),
    ("linear", "update_issue", "Update a Linear issue's state, assignee, priority or estimate.", {"issue_id": "The issue", "state_id": "New state"}),
    ("linear", "list_projects", "List Linear projects with their status and lead.", {"team_id": "The team"}),
    # Confluence
    ("confluence", "search_pages", "Search Confluence pages with a CQL query or free text.", {"query": "Search text or CQL"}),
    ("confluence", "get_page", "Read a Confluence page's body by id.", {"page_id": "The page"}),
    ("confluence", "create_page", "Create a Confluence page in a space.", {"space_key": "The space", "title": "Title", "body": "Page body"}),
    # filesystem
    ("filesystem", "read_file", "Read the contents of a file on the connected filesystem.", {"path": "File path"}),
    ("filesystem", "write_file", "Write text to a file on the connected filesystem, creating it if needed.", {"path": "File path", "content": "Text to write"}),
    ("filesystem", "list_directory", "List the files and folders in a directory.", {"path": "Directory path"}),
    ("filesystem", "search_files", "Find files under a directory whose name matches a pattern.", {"path": "Directory", "pattern": "Glob pattern"}),
    # weather
    ("weather", "get_forecast", "Get the weather forecast for a place for the next days: temperature, rain and wind.", {"location": "City or coordinates", "days": "How many days"}),
    ("weather", "get_current_conditions", "Get the current weather at a place.", {"location": "City or coordinates"}),
]


def mcp_descriptors() -> List[Dict[str, Any]]:
    """The evaluation's MCP tools as publisher descriptors (the shape a real server's listing becomes)."""
    from motet.core.workers.mcp_watcher import _infer_mcp_tool_capabilities

    out: List[Dict[str, Any]] = []
    for server, tool, description, params in MCP_TOOLS:
        keywords, _types = _infer_mcp_tool_capabilities(server, tool, description)
        out.append({
            "kind": "tool",
            "name": f"mcp.{server}.{tool}",
            "description": description,
            "keywords": keywords,
            "category": "mcp",
            "schema": {"type": "object", "properties": {k: {"type": "string", "description": v} for k, v in params.items()}},
            "scope_keys": ["*:*:*:*"],
        })
    return out


def builtin_descriptors() -> List[Dict[str, Any]]:
    """The shipped builtin tools, described by the real registry."""
    from motet.core.tools.builtin import register_all_builtin_tools
    from motet.core.tools.registry import ToolRegistry

    registry = ToolRegistry()
    register_all_builtin_tools(registry)
    out: List[Dict[str, Any]] = []
    for item in registry.describe():
        out.append({
            "kind": "tool",
            "name": item["name"],
            "description": item.get("description") or "",
            "keywords": list(item.get("keywords") or []),
            "category": item.get("category") or "general",
            "schema": item.get("schema") or {},
            "scope_keys": ["*:*:*:*"],
        })
    return out


def descriptors() -> List[Dict[str, Any]]:
    """Every tool the questions are asked against: the builtins, then the evaluation's MCP tools."""
    return builtin_descriptors() + mcp_descriptors()


__all__ = ["EVAL_SOURCE_ID", "MCP_TOOLS", "builtin_descriptors", "descriptors", "mcp_descriptors"]
