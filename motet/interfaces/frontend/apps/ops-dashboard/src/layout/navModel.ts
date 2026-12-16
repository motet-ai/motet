/**
 * Motet - Ops Dashboard - Navigation Model
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     Manage's navigation as data, kept apart from React so it is
 *     unit-tested. Entries are grouped by what an admin does: Home,
 *     Activity, Oversight, Privacy, Agents, Automations, Tools and skills,
 *     Data, Credentials, Cost and Organization; a Platform operator group
 *     (Infrastructure, Organizations) shows to the platform role only. Each
 *     entry is one menu item; an entry with several pages shows them as
 *     tabs (``/activity/runs``, ``/activity/logs``), each with who may open it.
 *
 *     - ``manageReader``: who is reading Manage, from the identity's
 *       authority and the person's own approver and reviewer grants.
 *     - ``entersManage``: whether Manage opens for them at all.
 *     - ``visibleNav``: the groups, entries and pages (tabs) the reader sees.
 *     - ``landingPath``: where ``/`` takes them (Home for an
 *       organization's admin, Seats for the platform role, Approvals for an
 *       approver, Agent actions for a reviewer).
 *     - ``movedRoute``: where a route from before the tabs went
 *       (``/tasks`` is ``/activity/runs``), so old links keep working.
 *     - ``entryKeyOf``: the entry a location belongs to (a run's Task Flow
 *       and a project's detail belong to their entry).
 *     - ``opensPage``: whether a route is part of what the reader may use;
 *       an approver or reviewer who is not an admin gets only their pages.
 *
 * Dependencies:
 *     - none (pure TypeScript)
 *
 * Usage:
 *     const reader = manageReader(authority, grants);
 *     const groups = visibleNav(reader);
 *     navigate(landingPath(reader) ?? "/home");
 *
 * Notes:
 *     - The server decides what each reader may do; these rules only shape
 *       what Manage offers. Every route from before the tabs redirects.
 *     - core.page_context maps routes listed here to the assistant's reads;
 *       its unit test checks every mapped route is a ``path`` here.
 */

/** Who may open a page: the platform role, the organization's admin, or an approver / reviewer grant. */
export type NavNeed = "platform" | "tenant" | "approver" | "reviewer";

export type NavIcon =
  | "home"
  | "activity"
  | "oversight"
  | "privacy"
  | "agents"
  | "automations"
  | "tools"
  | "data"
  | "credentials"
  | "cost"
  | "organization"
  | "infrastructure"
  | "organizations";

export interface NavPage {
  /** The page's route; a tab of its entry when the entry has several pages. */
  path: string;
  label: string;
  need: NavNeed;
}

export interface NavEntry {
  key: string;
  label: string;
  icon: NavIcon;
  /** Where a menu click goes: the first page, or a route that picks one (``/activity``). */
  path: string;
  pages: NavPage[];
}

export interface NavGroup {
  key: "organization" | "operator";
  /** Shown above the group; null for the organization's own entries. */
  label: string | null;
  entries: NavEntry[];
}

export interface ManageReader {
  platformAdmin: boolean;
  tenantAdmin: boolean;
  approver: boolean;
  reviewer: boolean;
}

export const NO_READER: ManageReader = { platformAdmin: false, tenantAdmin: false, approver: false, reviewer: false };

export const NAV_GROUPS: NavGroup[] = [
  {
    key: "organization",
    label: null,
    entries: [
      { key: "home", label: "Home", icon: "home", path: "/home", pages: [{ path: "/home", label: "Home", need: "tenant" }] },
      {
        key: "activity",
        label: "Activity",
        icon: "activity",
        path: "/activity",
        pages: [
          { path: "/activity/runs", label: "Runs", need: "tenant" },
          { path: "/activity/logs", label: "Logs", need: "tenant" },
          { path: "/activity/audit", label: "Audit", need: "tenant" },
          { path: "/activity/agent-actions", label: "Agent actions", need: "reviewer" },
        ],
      },
      {
        key: "oversight",
        label: "Oversight",
        icon: "oversight",
        path: "/oversight",
        pages: [
          { path: "/oversight/approvals", label: "Approvals", need: "approver" },
          { path: "/oversight/tool-policy", label: "Tool policy", need: "tenant" },
          { path: "/oversight/checks", label: "Checks", need: "tenant" },
          { path: "/oversight/action-record", label: "Action record", need: "tenant" },
        ],
      },
      {
        key: "privacy",
        label: "Privacy",
        icon: "privacy",
        path: "/privacy",
        pages: [
          { path: "/privacy", label: "Settings", need: "tenant" },
          { path: "/privacy/cases", label: "Cases", need: "tenant" },
          { path: "/privacy/support", label: "Support requests", need: "tenant" },
        ],
      },
      {
        key: "agents",
        label: "Agents",
        icon: "agents",
        path: "/agents",
        pages: [
          { path: "/agents", label: "Agents", need: "tenant" },
          { path: "/agents/surfaces", label: "Surfaces", need: "tenant" },
          { path: "/agents/models", label: "Models", need: "tenant" },
        ],
      },
      {
        key: "automations",
        label: "Automations",
        icon: "automations",
        path: "/automations",
        pages: [
          { path: "/automations/schedules", label: "Schedules", need: "tenant" },
          { path: "/automations/handlers", label: "Event handlers", need: "tenant" },
          { path: "/automations/workflows", label: "Workflows", need: "tenant" },
        ],
      },
      {
        key: "tools",
        label: "Tools and skills",
        icon: "tools",
        path: "/tools",
        pages: [
          { path: "/tools", label: "Tools", need: "tenant" },
          { path: "/tools/skills", label: "Skills", need: "tenant" },
          { path: "/tools/bundles", label: "Bundles", need: "tenant" },
          { path: "/tools/mcp-servers", label: "MCP servers", need: "tenant" },
          { path: "/tools/devices", label: "Devices", need: "tenant" },
          { path: "/tools/commands", label: "Commands", need: "tenant" },
        ],
      },
      {
        key: "data",
        label: "Data",
        icon: "data",
        path: "/data",
        pages: [
          { path: "/data/memory", label: "Memory", need: "tenant" },
          { path: "/data/files", label: "Files", need: "tenant" },
          { path: "/data/conversations", label: "Conversations", need: "tenant" },
        ],
      },
      {
        key: "credentials",
        label: "Credentials",
        icon: "credentials",
        path: "/credentials",
        pages: [
          { path: "/credentials", label: "Credentials", need: "tenant" },
          { path: "/credentials/services", label: "Services", need: "tenant" },
          { path: "/credentials/model-keys", label: "Model keys", need: "tenant" },
        ],
      },
      {
        key: "cost",
        label: "Cost",
        icon: "cost",
        path: "/cost",
        pages: [
          { path: "/cost", label: "Spend", need: "tenant" },
          { path: "/cost/compute", label: "Compute time", need: "tenant" },
          { path: "/cost/calls", label: "Model calls", need: "tenant" },
          { path: "/cost/budgets", label: "Budgets", need: "tenant" },
        ],
      },
      {
        key: "organization",
        label: "Organization",
        icon: "organization",
        path: "/organization",
        pages: [
          { path: "/organization", label: "Projects", need: "tenant" },
          { path: "/organization/people", label: "People", need: "tenant" },
          { path: "/organization/settings", label: "Settings", need: "tenant" },
        ],
      },
    ],
  },
  {
    key: "operator",
    label: "Platform operator",
    entries: [
      {
        key: "infrastructure",
        label: "Infrastructure",
        icon: "infrastructure",
        path: "/infrastructure",
        pages: [
          { path: "/infrastructure/seats", label: "Seats", need: "platform" },
          { path: "/infrastructure/hosts", label: "Hosts", need: "platform" },
          { path: "/infrastructure/snapshots", label: "Snapshots", need: "platform" },
          { path: "/infrastructure/instance-managers", label: "Local inference", need: "platform" },
          { path: "/infrastructure/workspaces", label: "Workspaces", need: "platform" },
          { path: "/infrastructure/model-profile", label: "Model profile", need: "platform" },
        ],
      },
      {
        key: "organizations",
        label: "Organizations",
        icon: "organizations",
        path: "/organizations",
        pages: [{ path: "/organizations", label: "Organizations", need: "platform" }],
      },
    ],
  },
];

/** Routes with no tab of their own, and the page they belong to. */
export const DETAIL_ROUTES: Record<string, string> = {
  "/task-flow": "/activity/runs",
};

/** Routes from before the tabs, and where each went. */
export const MOVED_ROUTES: Record<string, string> = {
  "/tasks": "/activity/runs",
  "/logs": "/activity/logs",
  "/audit": "/activity/audit",
  "/agent-actions": "/activity/agent-actions",
  "/approvals": "/oversight/approvals",
  "/tool-policy": "/oversight/tool-policy",
  "/checks": "/oversight/checks",
  "/cases": "/privacy/cases",
  "/support": "/privacy/support",
  "/surfaces": "/agents/surfaces",
  "/workflows": "/automations/workflows",
  "/schedules": "/automations/schedules",
  "/handlers": "/automations/handlers",
  "/skills": "/tools/skills",
  "/bundles": "/tools/bundles",
  "/mcp-servers": "/tools/mcp-servers",
  "/commands": "/tools/commands",
  "/memory": "/data/memory",
  "/artifacts": "/data/files",
  "/conversations": "/data/conversations",
  "/vault": "/credentials",
  "/seats": "/infrastructure/seats",
  "/workers": "/infrastructure/seats",
  "/instance-managers": "/infrastructure/instance-managers",
  "/workspaces": "/infrastructure/workspaces",
  "/models": "/agents/models",
};

/** ``/models``' tabs moved to their own entries. */
const MOVED_MODEL_TABS: Record<string, string> = {
  specs: "/agents/models",
  providers: "/credentials/model-keys",
  profile: "/infrastructure/model-profile",
};

/** Routes every reader may open: the header's help menu. */
const HELP_ROUTES = ["/api-docs", "/developer-docs"];

const ALL_ENTRIES = NAV_GROUPS.flatMap((g) => g.entries);
const ALL_PAGES = ALL_ENTRIES.flatMap((e) => e.pages);
const PAGE_COUNTS: Record<string, number> = Object.fromEntries(ALL_ENTRIES.map((e) => [e.key, e.pages.length]));

/** ``authority`` as authorityFromIdentity gives it (a platform admin is also a tenant admin), with the person's grants. */
export function manageReader(
  authority: { platformAdmin: boolean; tenantAdmin: boolean },
  grants: ReadonlyArray<{ kind: string }> = [],
): ManageReader {
  return {
    platformAdmin: authority.platformAdmin,
    tenantAdmin: authority.tenantAdmin,
    approver: grants.some((g) => g.kind === "approver"),
    reviewer: grants.some((g) => g.kind === "reviewer"),
  };
}

export function entersManage(reader: ManageReader): boolean {
  return reader.platformAdmin || reader.tenantAdmin || reader.approver || reader.reviewer;
}

export function mayOpen(reader: ManageReader, need: NavNeed): boolean {
  switch (need) {
    case "platform":
      return reader.platformAdmin;
    case "tenant":
      return reader.tenantAdmin;
    case "approver":
      return reader.tenantAdmin || reader.approver;
    case "reviewer":
      return reader.tenantAdmin || reader.reviewer;
  }
}

/** The groups, entries and pages ``reader`` sees, in order; empty entries and groups are dropped. */
export function visibleNav(reader: ManageReader): NavGroup[] {
  return NAV_GROUPS.map((group) => ({
    ...group,
    entries: group.entries
      .map((entry) => ({ ...entry, pages: entry.pages.filter((page) => mayOpen(reader, page.need)) }))
      .filter((entry) => entry.pages.length > 0),
  })).filter((group) => group.entries.length > 0);
}

/** One entry's menu label: a lone visible page of a several-page entry is named for itself ("Approvals"). */
export function entryItemLabel(entry: NavEntry): string {
  return entry.pages.length === 1 && PAGE_COUNTS[entry.key] > 1 ? entry.pages[0].label : entry.label;
}

/** The entry with ``key`` as ``reader`` sees it (its visible tabs), or undefined. */
export function visibleEntry(reader: ManageReader, key: string): NavEntry | undefined {
  return visibleNav(reader).flatMap((g) => g.entries).find((e) => e.key === key);
}

/** Where a route from before the tabs went, with its query (``tab`` dropped from ``/models``); null when it did not move. */
export function movedRoute(pathname: string, search: string = ""): { pathname: string; search: string } | null {
  if (!(pathname in MOVED_ROUTES)) return null;
  const params = new URLSearchParams(search);
  let target = MOVED_ROUTES[pathname];
  if (pathname === "/models") {
    target = MOVED_MODEL_TABS[params.get("tab") ?? ""] ?? target;
    params.delete("tab");
  }
  const query = params.toString();
  return { pathname: target, search: query ? `?${query}` : "" };
}

/** The page a route shows: itself, the page a detail route belongs to, or the page under which it sits. */
function pageOf(pathname: string): NavPage | undefined {
  const route = DETAIL_ROUTES[pathname] ?? movedRoute(pathname)?.pathname ?? pathname;
  return ALL_PAGES.filter((page) => route === page.path || route.startsWith(`${page.path}/`)).sort(
    (a, b) => b.path.length - a.path.length,
  )[0];
}

/** The entry a location belongs to ("activity" for a run's Task Flow), or null for the help pages. */
export function entryKeyOf(pathname: string): string | null {
  const entry = ALL_ENTRIES.find((e) => e.path === pathname);
  if (entry) return entry.key;
  const page = pageOf(pathname);
  return page ? (ALL_ENTRIES.find((e) => e.pages.includes(page))?.key ?? null) : null;
}

/** The tab a location shows within its entry (``/activity/runs`` for a run's Task Flow), or null. */
export function tabPathOf(pathname: string): string | null {
  return pageOf(pathname)?.path ?? null;
}

/** Where ``/`` takes the reader; null when Manage is not theirs to open. */
export function landingPath(reader: ManageReader): string | null {
  if (reader.platformAdmin) return "/infrastructure/seats";
  if (reader.tenantAdmin) return "/home";
  if (reader.approver) return "/oversight/approvals";
  if (reader.reviewer) return "/activity/agent-actions";
  return null;
}

/**
 * Whether ``pathname`` is part of what ``reader`` uses. An admin keeps every
 * route (each page gates itself as its API does); an approver or reviewer who
 * is not an admin gets their own pages, their entries' routes and the help pages.
 */
export function opensPage(reader: ManageReader, pathname: string): boolean {
  if (reader.platformAdmin || reader.tenantAdmin) return true;
  if (pathname === "/" || HELP_ROUTES.some((route) => pathname === route || pathname.startsWith(`${route}/`))) {
    return true;
  }
  const visible = visibleNav(reader).flatMap((g) => g.entries);
  if (visible.some((entry) => entry.path === pathname)) return true;
  const page = pageOf(pathname);
  return Boolean(page && visible.some((entry) => entry.pages.some((p) => p.path === page.path)));
}
