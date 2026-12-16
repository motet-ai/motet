/**
 * Motet - Ops Dashboard - A package's declared reach, in the admin's terms
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     ``ReachSections`` draws "What it reaches" on the install screen and
 *     in the Details drawer as labeled lines: Network (the hosts as chips,
 *     or "No network" / "The internet"), People's accounts (each Lockbox
 *     service with its level pill and the publisher's reason quoted, then
 *     once "Each person allows it once; its scripts never see the token",
 *     or that a tools bundle's code receives it), Workspace (its size and
 *     that it counts in the seat budget while it runs), then every other
 *     line below under Also. ``ReachRow`` and ``AccountsLine`` are the same
 *     layout for an MCP server's drawer.
 *
 *     Turns a package version's ``permissions`` block and ``depends_on``
 *     list (from the deploy API's catalog) into one line per area the
 *     package reaches beyond its own commands and tools, worded for the
 *     organization admin who consents to it at install: "Reads and writes your
 *     organization's memory", "Calls these tools: core.web_search, mcp.github.*",
 *     "Calls bundle sales". A ``*`` entry is flagged as "any tool" (or any
 *     agent, credential, ...). A credentials line says the bundle's code
 *     receives the secret itself and carries its own flag, whatever its
 *     scope; each read is an audit row (``credential_read:<name>``). The
 *     events area says what it publishes (only its own ``<bundle>.*``
 *     kinds) and what it watches: by default only its own commands and
 *     the conversation it runs in; ``observe_scope: tenant`` reads "Watches
 *     every event in your organization" and is flagged wide; the events it
 *     declares (``publishes``) are listed as what it emits. A skills bundle's
 *     ``network`` (what its skill scripts may reach) is its own line: "Its skills
 *     reach no network", "... only api.deepl.com", or "... the internet", flagged
 *     wide. ``entries`` (the Lockbox entries of the calling person a tools
 *     bundle's code may use) is one flagged line: "Acts as each person at
 *     github, with their Lockbox entry, once that person allows it; its code
 *     receives the secret", then a line for each entry it names scopes for
 *     ("Needs each person's google_workspace sign-in to grant ...; a person
 *     whose sign-in lacks one is asked to reconnect"). A tools bundle that declares the hosts its code reaches has the
 *     same line for its code: "Its code reaches only api.example.com". Each
 *     credentialed upstream a skills bundle declares is a line of its own:
 *     "Its skills call api.deepl.com with your secret deepl (in
 *     Authorization); the scripts never see it". A credential that names
 *     each person's own Lockbox entry reads "Its skills call api.github.com,
 *     uploads.github.com and github.com as each person, with their own
 *     GitHub entry, to read; each person allows it once; the scripts never
 *     see it", with "to read and change" (flagged) for one that may write,
 *     then the hosts it adds to the skill's network and the publisher's
 *     note (``credentialLine`` in ``api/bundleRules.ts``). A bundle secret
 *     delivered inside the sandbox reads "Its skills' scripts receive your
 *     secret gcp_sa, as a file whose path is in
 *     $GOOGLE_APPLICATION_CREDENTIALS, for each command they run" and carries
 *     the "sees the secret" flag, as a tools bundle's credentials do. Its workspace size class is its own line too: "Its skills run in
 *     medium workspaces: 1 GiB memory, 2 vCPUs, 5 GiB disk", flagged when it
 *     is larger than small. An empty block reads "Reaches nothing beyond
 *     its own commands and tools". ``reachDiff`` says what a version asks
 *     for that the version installed did not, and what it drops, for the
 *     upgrade confirmation.
 *
 * Notes:
 *     Named areas (tools, commands, agents, workflows, credentials) take
 *     fnmatch globs. Level areas: memory (none | read | read_write |
 *     project_write; project_write adds its own line, flagged, for project
 *     facts every member's agent sees), artifacts and conversations (none | own | read | read_write), models
 *     (none | infer), schedules (none | manage). Events: publish (true |
 *     false), observe (kind globs), observe_scope (own | tenant).
 */
import type { ReactNode } from "react";
import { Empty, Space, Tag, Tooltip, Typography } from "antd";
import {
  ACCOUNTS_CODE_RECEIVES, ACCOUNTS_SCRIPTS_NEVER_SEE, credentialLine, entryScopesLines, entryTitle, isEntryReach,
  levelPill, networkLine, peopleAccounts, workspaceLine, type PersonAccount,
} from "../../api/bundleRules";
import type { EventPermissionBlock, NetworkReach, PermissionBlock, WorkspaceReach } from "../../api/deploy";

const { Text } = Typography;

export interface ReachLine {
  /** The area the line is about; `bundle:<id>` for a dependency. */
  area: string;
  text: string;
  /** A `*` entry, or the top of a level ladder: worth the admin's eye. */
  wide: boolean;
  /** Its code holds the value itself (credentials): flagged whatever the scope. */
  holdsSecret?: boolean;
}

const NAMED_AREAS: Array<{ area: keyof PermissionBlock; label: string; any: string }> = [
  { area: "tools", label: "Calls these tools", any: "any tool" },
  { area: "commands", label: "Runs these core commands", any: "any core command" },
  { area: "agents", label: "Runs agents", any: "any agent" },
  { area: "workflows", label: "Runs workflows", any: "any workflow" },
  { area: "credentials", label: "Reads these credentials, and its code receives the secret", any: "any of your credentials" },
];

const LEVEL_TEXT: Record<string, Record<string, string>> = {
  memory: {
    read: "Reads your organization's memory",
    read_write: "Reads and writes your organization's memory",
    project_write: "Reads and writes your organization's memory",
  },
  artifacts: {
    own: "Reads and writes only the files it stores",
    read: "Reads your organization's files",
    read_write: "Reads and writes your organization's files",
  },
  conversations: {
    own: "Reads and writes only the conversation it runs in",
    read: "Reads your organization's conversations",
    read_write: "Reads and writes your organization's conversations",
  },
  models: { infer: "Runs model inference" },
  schedules: { manage: "Creates and manages schedules" },
};

/** Shown on its own line for `memory: project_write`, so the admin approves it knowingly. */
export const PROJECT_FACTS_LINE =
  "Writes project facts that every member's agent sees, labelled with the bundle (held for your review unless your memory policy says otherwise; never instructions)";

/** The events area's lines: what it publishes and what it watches. */
function eventLines(events: EventPermissionBlock | undefined): ReachLine[] {
  const lines: ReachLine[] = [];
  if (!events) return lines;
  if (events.publish) lines.push({ area: "events", text: "Publishes its own events", wide: false });
  const declared = (events.publishes ?? []).map((d) => String(d.kind).trim()).filter(Boolean);
  if (declared.length) {
    lines.push({ area: "events", text: `Emits events other bundles can react to: ${declared.join(", ")}`, wide: false });
  }
  const kinds = (events.observe ?? []).map((k) => String(k).trim()).filter(Boolean);
  if (kinds.length) {
    const what = kinds.includes("*") ? "any kind" : kinds.join(", ");
    if (events.observe_scope === "tenant") {
      lines.push({ area: "events", text: `Watches every event in your organization: ${what}`, wide: true });
    } else {
      lines.push({ area: "events", text: `Watches events of its own commands and the conversation it runs in: ${what}`, wide: false });
    }
  }
  return lines;
}

const LEVEL_AREAS = Object.keys(LEVEL_TEXT);

function names(block: PermissionBlock, area: keyof PermissionBlock): string[] {
  const raw = block[area];
  return Array.isArray(raw) ? raw.map((n) => String(n).trim()).filter(Boolean) : [];
}

/** One line per area the block reaches, then the bundle's network and a skills bundle's workspace size, then one per bundle it depends on. */
export function describeReach(
  block: PermissionBlock | null | undefined,
  dependsOn: string[] | null | undefined,
  network?: NetworkReach | null,
  workspace?: WorkspaceReach | null,
): ReachLine[] {
  const lines: ReachLine[] = [];
  const b = block ?? {};
  for (const { area, label, any } of NAMED_AREAS) {
    const listed = names(b, area);
    if (!listed.length) continue;
    const wide = listed.includes("*");
    const rest = listed.filter((n) => n !== "*");
    const text = wide ? `${label}: ${any}${rest.length ? ` (also named: ${rest.join(", ")})` : ""}` : `${label}: ${rest.join(", ")}`;
    lines.push({ area, text, wide, holdsSecret: area === "credentials" });
  }
  const entries = names(b, "entries");
  if (entries.length) {
    // Each person's own credential: the bundle acts as them, and its code holds the value, once they allow it.
    lines.push({
      area: "entries",
      text: `Acts as each person at ${entries.map((e) => entryTitle(e, b.entry_titles)).join(", ")}, with their Lockbox entry, once that person allows it; its code receives the secret`,
      wide: false, holdsSecret: true,
    });
    for (const text of entryScopesLines(b.entry_scopes, b.entry_titles)) lines.push({ area: "entries", text, wide: false });
  }
  for (const area of LEVEL_AREAS) {
    const level = String((b as Record<string, unknown>)[area] ?? "none").trim().toLowerCase();
    if (!level || level === "none") continue;
    const text = LEVEL_TEXT[area][level] ?? `${area}: ${level}`;
    lines.push({ area, text, wide: level === "read_write" || level === "project_write" });
    if (area === "memory" && level === "project_write") {
      lines.push({ area: "memory:project", text: PROJECT_FACTS_LINE, wide: true });
    }
  }
  lines.push(...eventLines(b.events));
  if (network) {
    const reaches = network.subject === "code" ? "Its code reaches" : "Its skills reach";
    lines.push({ area: "network", text: `${reaches} ${network.text}`, wide: network.mode === "open" });
    for (const c of network.credentials ?? []) {
      lines.push({ area: "upstream", ...credentialLine(c) });
    }
  }
  if (workspace) {
    lines.push({
      area: "workspace",
      text: `Its skills run in ${workspace.size_class} workspaces: ${workspace.text}`,
      wide: workspace.size_class !== "small",
    });
  }
  for (const dep of dependsOn ?? []) {
    const name = String(dep).trim();
    if (name) lines.push({ area: `bundle:${name}`, text: `Calls bundle ${name}`, wide: false });
  }
  return lines;
}

/** What `after` asks for that `before` did not, and what it no longer asks for. Lines compare by text. */
export function reachDiff(before: ReachLine[], after: ReachLine[]): { added: ReachLine[]; removed: ReachLine[] } {
  const was = new Set(before.map((l) => l.text));
  const is = new Set(after.map((l) => l.text));
  return { added: after.filter((l) => !was.has(l.text)), removed: before.filter((l) => !is.has(l.text)) };
}

export const NOTHING_BEYOND = "Reaches nothing beyond its own commands and tools";

/** A labeled line of "What it reaches": the label in a column of its own, what it says beside it. */
export function ReachRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="reach-row" style={{ display: "flex", gap: 12, alignItems: "baseline", marginBottom: 6 }}>
      <Text type="secondary" style={{ flex: "0 0 128px", fontSize: 12 }}>{label}</Text>
      <div style={{ flex: 1, minWidth: 0 }}>{children}</div>
    </div>
  );
}

/** People's accounts: each service with its level, the publisher's reason quoted, and who sees the token once. */
export function AccountsLine({ accounts, scopes = [] }: { accounts: PersonAccount[]; scopes?: string[] }) {
  const codeSees = accounts.some((a) => a.codeSeesToken);
  const scriptsOnly = accounts.some((a) => !a.codeSeesToken);
  return (
    <>
      {accounts.map((account) => (
        <div key={account.entry}>
          <Space size={6} wrap>
            <Text>{account.title}</Text>
            {account.access ? (
              <Tag color={account.access === "write" ? "orange" : undefined} style={{ marginInlineEnd: 0 }}>
                {levelPill(account.access)}
              </Tag>
            ) : null}
            {account.codeSeesToken ? (
              <Tooltip title="The bundle's code gets the token and could send it anywhere it can reach. Every read is recorded in the audit log.">
                <Tag color="red" style={{ fontSize: 10, marginInlineEnd: 0 }}>sees the token</Tag>
              </Tooltip>
            ) : null}
          </Space>
          {account.reason ? (
            <div><Text type="secondary" italic style={{ fontSize: 12 }}>“{account.reason}”</Text></div>
          ) : null}
        </div>
      ))}
      {scriptsOnly ? <div><Text type="secondary" style={{ fontSize: 12 }}>{ACCOUNTS_SCRIPTS_NEVER_SEE}</Text></div> : null}
      {codeSees ? <div><Text type="secondary" style={{ fontSize: 12 }}>{ACCOUNTS_CODE_RECEIVES}</Text></div> : null}
      {scopes.map((line) => <div key={line}><Text type="secondary" style={{ fontSize: 12 }}>{line}</Text></div>)}
    </>
  );
}

interface ReachSectionsProps {
  permissions?: PermissionBlock | null;
  dependsOn?: string[] | null;
  network?: NetworkReach | null;
  workspace?: WorkspaceReach | null;
}

/**
 * "What it reaches" as labeled lines: Network (its hosts as chips), People's accounts (each service, its level and
 * the publisher's reason), Workspace (size, and that it counts in the seat budget), then everything else the
 * package reaches under Also.
 */
export function ReachSections({ permissions, dependsOn, network, workspace }: ReachSectionsProps) {
  const net = networkLine(network);
  const accounts = peopleAccounts(permissions, network);
  const scopes = entryScopesLines(permissions?.entry_scopes, permissions?.entry_titles);
  const room = workspaceLine(workspace);
  // The three lines say network, accounts and workspace; everything else stays a line of its own.
  const shown = new Set((network?.credentials ?? []).filter(isEntryReach).map((c) => credentialLine(c).text));
  const rest = describeReach(permissions, dependsOn, network, workspace)
    .filter((line) => !["network", "workspace", "entries"].includes(line.area) && !shown.has(line.text));
  if (!net && !accounts.length && !room && !rest.length) return <ReachList lines={[]} compact />;
  return (
    <div className="reach-sections">
      {net ? (
        <ReachRow label="Network">
          {net.hosts.length ? (
            <Space size={[4, 4]} wrap>
              {net.hosts.map((host) => <Tag key={host} style={{ fontFamily: "monospace", marginInlineEnd: 0 }}>{host}</Tag>)}
            </Space>
          ) : net.open ? (
            <Space size={6}><Text type="warning">{net.words}</Text><Tag color="orange" style={{ fontSize: 10 }}>wide</Tag></Space>
          ) : (
            <Text type="secondary">{net.words}</Text>
          )}
        </ReachRow>
      ) : null}
      {accounts.length ? (
        <ReachRow label="People's accounts"><AccountsLine accounts={accounts} scopes={scopes} /></ReachRow>
      ) : null}
      {room ? (
        <ReachRow label="Workspace">
          <Text type={workspace && workspace.size_class !== "small" ? "warning" : undefined}>{room}</Text>
        </ReachRow>
      ) : null}
      {rest.length ? <ReachRow label="Also"><ReachList lines={rest} compact /></ReachRow> : null}
    </div>
  );
}

interface ReachListProps {
  lines: ReachLine[];
  /** Shown when there are no lines. */
  emptyText?: string;
  compact?: boolean;
}

export function ReachList({ lines, emptyText = NOTHING_BEYOND, compact = false }: ReachListProps) {
  if (lines.length === 0) {
    return compact ? (
      <Text type="secondary">{emptyText}</Text>
    ) : (
      <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={emptyText} style={{ margin: "4px 0" }} />
    );
  }
  return (
    <ul style={{ margin: 0, paddingLeft: 18 }}>
      {lines.map((line) => (
        <li key={`${line.area}:${line.text}`} style={{ marginBottom: 2 }}>
          <Space size={6} wrap>
            <Text type={line.wide || line.holdsSecret ? "warning" : undefined}>{line.text}</Text>
            {line.holdsSecret ? (
              <Tooltip title="The bundle's code gets the secret value and could send it anywhere it can reach. Every read is recorded in the audit log as credential_read:<name>.">
                <Tag color="red" style={{ fontSize: 10, marginInlineEnd: 0 }}>
                  sees the secret
                </Tag>
              </Tooltip>
            ) : null}
            {line.wide ? (
              <Tooltip title="A * entry or the widest level of this area">
                <Tag color="orange" style={{ fontSize: 10, marginInlineEnd: 0 }}>
                  wide
                </Tag>
              </Tooltip>
            ) : null}
          </Space>
        </li>
      ))}
    </ul>
  );
}
