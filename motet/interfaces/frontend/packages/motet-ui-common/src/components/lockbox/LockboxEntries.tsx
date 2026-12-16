/**
 * Motet UI Common - Lockbox Entries
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     The signed-in person's lockbox as a list of accounts: one for each
 *     service they have an entry for or that something their organization
 *     installed asks for. Every other service they can connect is under
 *     "Add a connection": picking one adds its account with the connect
 *     form open.
 *
 *     Each account is one summary line that answers "what is this and
 *     what uses it": the service, its state, "from acme" for a service
 *     the organization defined, who it acts as and how it was made
 *     ("as ada-lovelace · Token ending 4f2a"), and "Used by 2 tools, 1
 *     workspace", with how many ask for the person's OK. Pressing it
 *     opens the account: Connect, Replace (Reconnect when it stopped
 *     working) and Disconnect; an info icon with the rest (which projects
 *     it serves, where the organization's service is sent, its narrowing,
 *     where an app's sign-in reaches); and what uses it in this project,
 *     grouped as Tools (MCP servers and tools bundles), Skills,
 *     Workspaces (a chat's, one of the person's own, or all their chats)
 *     and Schedules. A use is one line: its name, who published it or the
 *     host it reaches, its level where it has one, an info icon for what
 *     allowing it means, and its switch, Allow, or the button that moves
 *     it to its other level. Uses of a server or a bundle that is no
 *     longer installed fold into "N no longer installed · Forget".
 *
 *     Connecting: one verb makes an entry, Connect, for a sign-in and a
 *     token alike, with a choice of "All my projects" (selected) or "Only
 *     this project". A service that takes both (GitHub with the
 *     platform's GitHub App) leads with its sign-in, says first what a
 *     sign-in reaches, and keeps "Paste a token instead" one click away.
 *     When the project has its own entry in place of the one for all
 *     projects, both are shown and each says so.
 *
 *     On a screen that sets the default for all the person's chats
 *     (``offerAllChats``), a connected account the agent's own code can
 *     use lists "All my chats in this project" under Workspaces with a
 *     switch that asks before it turns on. Under the accounts, "Tools
 *     that act as your organization" names each installed server that acts
 *     as the organization whoever calls it, with the organization's
 *     account. Chat Explorer's Lockbox view and Manage's Credentials
 *     render it.
 *
 * Dependencies:
 *     - @motet/client: saving, signing in, removing, allowing and forgetting, and every word and
 *       decision shown (its Lockbox rules)
 *     - ./TokenField: the token form
 *     - ./InfoTip: the info icon beside a row
 *
 * Usage:
 *     <LockboxEntries entries={rows} projectId={projectId} getHeaders={() => headers}
 *       onChanged={reload} offerAllChats />
 *
 * Notes:
 *     - No value is shown or kept: the API returns none, and the token
 *       field is cleared when Save is pressed.
 *     - A sign-in opens in a popup inside the click; the list reloads when
 *       the popup reports it finished (``oauth_complete``).
 *     - An account opens by itself when it needs the person: it needs
 *       reconnecting, something waits for their OK, or its form is open.
 *       ``expanded`` opens every account (a test draws them so).
 *     - "Used by" offers only the servers the API lists for the entry;
 *       there is no field to type a server's name into.
 *     - A failed action keeps its message on screen until the next action.
 */
import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { Alert, Button, Popconfirm, Radio, Select, Space, Switch, Tag, Typography } from "antd";
import { DownOutlined, RightOutlined } from "@ant-design/icons";
import {
  connectInPopup, entryState, forgetUse, refreshEntry, removeEntry, saveToken, setUse, type LockboxEntry,
  type OrganizationServer, ADD_A_CONNECTION, FORGET_WORDS, INSTALL_APP, NOTHING_LISTED, ORGANIZATION_SERVERS_HEADING,
  PASTE_A_TOKEN_INSTEAD, REPLACEMENT_NOTES, SCOPE_ALL_PROJECTS, SCOPE_THIS_PROJECT, SIGN_IN_INSTEAD, USE_GROUPS,
  accessWords, addOptionLabel, appReach, connectVerb, entryInfo, entrySummary, fromTag, goneWords, lockboxList,
  organizationServerLine, reconnectWords, replacedFacts, signInFirst, takesToken, usedBy, usedBySummary, usesIn,
  waitingWords, type UseNames, type UsedByRow,
} from "@motet/client";
import { InfoTip } from "./InfoTip";
import { TokenField } from "./TokenField";

const { Text } = Typography;

export interface LockboxEntriesProps {
  entries: LockboxEntry[];
  /** The project the list is for: "Used by" shows what is allowed there. */
  projectId: string;
  /** The page's request headers, read at each call. */
  getHeaders: () => Record<string, string>;
  /** Reload the list after a change. */
  onChanged: () => unknown;
  /** Offer Refresh on a sign-in. */
  showRefresh?: boolean;
  /** The chats and workspaces the page can name, by id, for a use by the agent's own code. */
  useNames?: UseNames;
  /** The installed servers that act as the organization, whoever calls them: shown under the person's entries. */
  organizationServers?: OrganizationServer[];
  /**
   * List "All my chats in this project" under an account the agent's own code can use, with a switch: the screen
   * where the person sets that default. True only where the project lets members give their accounts to that code.
   */
  offerAllChats?: boolean;
  /** Open every account, as a test draws them. */
  expanded?: boolean;
}

/** The servers that act as the organization, each with whose name its actions carry. Nothing to switch: they are
 * the organization's, and a person's own accounts are not used for them. */
export function OrganizationServers({ servers }: { servers: OrganizationServer[] }) {
  if (!servers.length) return null;
  return (
    <div className="lockbox-organization-servers" style={{ marginTop: 16 }}>
      <Text strong>{ORGANIZATION_SERVERS_HEADING}</Text>
      {servers.map((server) => (
        <div key={server.server_id} style={{ marginTop: 6, display: "flex", gap: 6, alignItems: "center" }}>
          <Text>{server.title}</Text>
          {server.account ? <Tag>as {server.account}</Tag> : null}
          <InfoTip text={organizationServerLine(server)} />
        </div>
      ))}
    </div>
  );
}

/** Which entry a form or an action is for: the one the project uses, or the one for all projects behind it. */
type Target = "used" | "replaced";
/** ``pasting``: a service that takes both kinds shows its token field in place of its sign-in. */
type OpenForm = { entry: string; target: Target; everyProject: boolean; pasting?: boolean };

const STATE_COLOR = { connected: "success", "needs reconnect": "warning", "not connected": "default" } as const;
const errorText = (error: unknown) => (error instanceof Error ? error.message : String(error));
const ROW: CSSProperties = { display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 };
const SMALL: CSSProperties = { fontSize: 12 };

export function LockboxEntries({
  entries, projectId, getHeaders, onChanged, showRefresh, useNames, organizationServers, offerAllChats, expanded,
}: LockboxEntriesProps) {
  const [form, setForm] = useState<OpenForm | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [failure, setFailure] = useState<{ title: string; text: string } | null>(null);
  // The services the person picked from "Add a connection" here: shown until they connect one or leave.
  const [added, setAdded] = useState<string[]>([]);
  // Accounts the person opened or closed; any other opens by itself when it needs them.
  const [toggled, setToggled] = useState<Record<string, boolean>>({});
  const changedRef = useRef(onChanged);
  changedRef.current = onChanged;

  // A sign-in finishes in its popup, which tells this window; the list then shows the new entry.
  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== window.location.origin || event.data?.type !== "oauth_complete") return;
      if (event.data.success) setForm(null);
      void changedRef.current();
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, []);

  const run = async (key: string, failed: string, action: () => Promise<unknown>, done?: () => void) => {
    setBusy(key);
    setFailure(null);
    try {
      await action();
      done?.();
      await onChanged();
    } catch (error) {
      setFailure({ title: failed, text: errorText(error) });
    } finally {
      setBusy(null);
    }
  };

  const open = (row: LockboxEntry, target: Target) => {
    setFailure(null);
    setToggled((held) => ({ ...held, [row.entry]: true }));
    // Replace keeps an entry where it is; a first entry is for all projects unless the person says otherwise.
    setForm({ entry: row.entry, target, everyProject: target === "replaced" || row.scope !== "project" });
  };

  const signIn = (row: LockboxEntry, everyProject: boolean) => {
    setFailure(null);
    connectInPopup({ headers: getHeaders() }, row.entry, (error) => setFailure({ title: `Could not connect ${row.title}`, text: errorText(error) }), { everyProject });
  };

  const connectForm = (row: LockboxEntry, target: Target) => {
    if (!form || form.entry !== row.entry || form.target !== target) return null;
    // With an entry of each kind in place, Replace acts on the one it was pressed for.
    const fixed = Boolean(row.replaces);
    const choice = fixed ? (
      <Text type="secondary" style={SMALL}>
        {target === "replaced" ? "Replaces your entry for all your projects." : "Replaces this project's own entry."}
      </Text>
    ) : (
      <Radio.Group
        size="small"
        value={form.everyProject ? "all" : "project"}
        onChange={(event) => setForm({ ...form, everyProject: event.target.value === "all" })}
        options={[{ value: "all", label: SCOPE_ALL_PROJECTS }, { value: "project", label: SCOPE_THIS_PROJECT }]}
      />
    );
    return (
      <div className="lockbox-connect-form" style={{ marginTop: 8 }}>
        {row.sign_in_reach && signInFirst(row) && !form.pasting ? (
          <div style={{ marginBottom: 8 }}><Text type="secondary">{row.sign_in_reach}</Text></div>
        ) : null}
        {takesToken(row) && (!signInFirst(row) || form.pasting) ? (
          <TokenField
            title={row.title}
            help={row.help}
            busy={busy === `save:${row.entry}`}
            onCancel={() => setForm(null)}
            onSave={(token) => void run(`save:${row.entry}`, `Could not save your ${row.title} token`,
              () => saveToken({ headers: getHeaders() }, row.entry, token, { everyProject: form.everyProject }),
              () => setForm(null))}
          >
            {choice}
            {signInFirst(row) ? (
              <div><Button size="small" type="link" style={{ padding: 0 }}
                onClick={() => setForm({ ...form, pasting: false })}>{SIGN_IN_INSTEAD}</Button></div>
            ) : null}
          </TokenField>
        ) : (
          <Space orientation="vertical" size={8} style={{ width: "100%" }}>
            {choice}
            <Space>
              <Button type="primary" size="small" onClick={() => signIn(row, form.everyProject)}>
                Sign in to {row.title}
              </Button>
              {signInFirst(row) ? (
                <Button size="small" type="link" onClick={() => setForm({ ...form, pasting: true })}>
                  {PASTE_A_TOKEN_INSTEAD}
                </Button>
              ) : null}
              <Button size="small" type="link" onClick={() => setForm(null)}>Cancel</Button>
            </Space>
          </Space>
        )}
      </div>
    );
  };

  const disconnect = (row: LockboxEntry, target: Target) => {
    const kind = target === "replaced" ? row.replaces?.kind : row.kind;
    const scope = target === "replaced" ? "organization" : row.scope || undefined;
    return (
      <Popconfirm
        title={`Disconnect ${row.title}?`}
        description={kind === "sign_in"
          ? "Your sign-in is deleted here and revoked at the provider when it can be."
          : "The token is deleted here. Revoke it at the provider too if you no longer use it."}
        okText="Disconnect"
        cancelText="Cancel"
        okButtonProps={{ danger: true }}
        onConfirm={() => void run(`remove:${row.entry}:${target}`, `Could not disconnect ${row.title}`,
          () => removeEntry({ headers: getHeaders() }, row.entry, scope))}
      >
        <Button size="small" danger type="text" loading={busy === `remove:${row.entry}:${target}`}>Disconnect</Button>
      </Popconfirm>
    );
  };

  /** What a use's line ends with: its switch, Allow, the other level, or that the organization refuses it. */
  const useControl = (row: LockboxEntry, use: UsedByRow): ReactNode => {
    const key = `use:${row.entry}:${use.consumer}`;
    if (use.summary) return null;
    if (use.status === "not_allowed") return <Tag>Not allowed</Tag>;
    if (use.status === "waiting") {
      return (
        <Button size="small" type="primary" loading={busy === key}
          onClick={() => void run(key, `Could not allow ${use.title}`,
            () => setUse({ headers: getHeaders() }, row.entry, use.consumer, true, use.allowAccess, { approveChanged: use.approveChanged }))}>
          {use.allowLabel ?? "Allow"}
        </Button>
      );
    }
    const flip = (on: boolean) => void run(key, `Could not switch ${use.title} ${on ? "on" : "off"}`,
      () => setUse({ headers: getHeaders() }, row.entry, use.consumer, on, on ? use.onAccess : undefined));
    const toggle = (
      <Switch size="small" checked={use.status === "on"} loading={busy === key}
        aria-label={`${use.title} uses your ${row.title} account in this project`}
        onChange={(on) => { if (!on || !use.confirmOn) flip(on); }} />
    );
    return (
      <Space size={8}>
        {use.levelChange ? (
          <Button size="small" type="link" style={{ padding: 0 }} disabled={busy === key}
            onClick={() => void run(key, `Could not change what ${use.title} may do`,
              () => setUse({ headers: getHeaders() }, row.entry, use.consumer, true, use.levelChange?.access))}>
            {use.levelChange.label}
          </Button>
        ) : null}
        {use.confirmOn && use.status !== "on" ? (
          <Popconfirm title={use.confirmOn.title} okText="Turn on" cancelText="Cancel"
            description={<div style={{ maxWidth: 320 }}>{use.confirmOn.text}</div>} onConfirm={() => flip(true)}>
            {toggle}
          </Popconfirm>
        ) : toggle}
      </Space>
    );
  };

  const useLine = (row: LockboxEntry, use: UsedByRow) => (
    <div key={use.consumer || "summary"} className="lockbox-use" data-consumer={use.consumer} data-status={use.status}
      style={{ ...ROW, marginTop: 4 }}>
      <Space size={6} wrap style={{ minWidth: 0 }}>
        <Text>{use.title}</Text>
        {use.tag ? <Tag style={{ marginInlineEnd: 0 }}>{use.tag}</Tag> : null}
        {use.level ? <Tag color={use.level === "write" ? "orange" : "blue"} style={{ marginInlineEnd: 0 }}>
          {accessWords(use.level)}</Tag> : null}
        {use.note ? <InfoTip text={use.note} /> : null}
      </Space>
      {useControl(row, use)}
    </div>
  );

  const usesOf = (row: LockboxEntry, uses: UsedByRow[]) => {
    const gone = usesIn(uses, "gone");
    const listed = USE_GROUPS.filter(({ group }) => usesIn(uses, group).length);
    if (!listed.length && !gone.length) {
      return <Text type="secondary" style={SMALL}>Nothing in this organization asks for it yet.</Text>;
    }
    return (
      <>
        {listed.map(({ group, title }) => (
          <div key={group} className={`lockbox-use-group lockbox-use-group-${group}`} style={{ marginTop: 6 }}>
            <Text type="secondary" style={SMALL}>{title}</Text>
            {usesIn(uses, group).map((use) => useLine(row, use))}
          </div>
        ))}
        {gone.length ? (
          <div className="lockbox-gone" style={{ marginTop: 6 }}>
            <Space size={6}>
              <Text type="secondary" style={SMALL}>{goneWords(gone.length)}</Text>
              <InfoTip text={gone.map((use) => use.title).join(", ")} />
              <Popconfirm title={`Forget ${gone.length === 1 ? "it" : "them"}?`} okText="Forget" cancelText="Cancel"
                description={<div style={{ maxWidth: 320 }}>{FORGET_WORDS}</div>}
                onConfirm={() => void run(`forget:${row.entry}`, "Could not forget them",
                  () => Promise.all(gone.map((use) => forgetUse({ headers: getHeaders() }, row.entry, use.consumer))))}>
                <Button size="small" type="link" style={{ padding: 0, ...SMALL }} loading={busy === `forget:${row.entry}`}>
                  Forget
                </Button>
              </Popconfirm>
            </Space>
          </div>
        ) : null}
      </>
    );
  };

  const { shown, addable } = lockboxList(entries, added);
  const add = (entry: string) => {
    const row = addable.find((candidate) => candidate.entry === entry);
    if (!row) return;
    setAdded((held) => [...held, entry]);
    open(row, "used");
  };

  const now = Date.now();
  return (
    <div className="lockbox-entries">
      {failure ? (
        <Alert type="error" showIcon closable style={{ marginBottom: 12 }} title={failure.title}
          description={failure.text} onClose={() => setFailure(null)} />
      ) : null}
      {shown.length === 0 && entries.length > 0 ? (
        <div style={{ padding: "12px 0" }}><Text type="secondary">{NOTHING_LISTED}</Text></div>
      ) : null}
      {shown.map((row) => {
        const state = entryState(row);
        const has = row.state !== "needs_connection";
        const uses = usedBy(row, projectId, useNames, { offerAllChats });
        const summary = usedBySummary(uses);
        const facts = has ? entrySummary(row, now) : "";
        // An app's sign-in that reaches nothing yet says so at a glance; where it reaches is behind the info icon.
        const reach = has && row.kind === "sign_in" ? appReach(row) : null;
        const formHere = form?.entry === row.entry;
        const needsYou = state === "needs reconnect" || summary.waiting > 0 || formHere;
        const isOpen = expanded || (toggled[row.entry] ?? needsYou);
        const from = fromTag(row);
        return (
          <div key={row.entry} className="lockbox-entry" data-entry={row.entry}
            style={{ padding: "10px 0", borderBottom: "1px solid rgba(128, 128, 128, 0.2)" }}>
            <div style={{ ...ROW, alignItems: "flex-start" }}>
              <div role="button" tabIndex={0} aria-expanded={isOpen} className="lockbox-entry-summary"
                style={{ cursor: "pointer", minWidth: 0, flex: 1 }}
                onClick={() => setToggled((held) => ({ ...held, [row.entry]: !isOpen }))}
                onKeyDown={(event) => {
                  if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    setToggled((held) => ({ ...held, [row.entry]: !isOpen }));
                  }
                }}>
                <Space size={6} wrap>
                  {isOpen ? <DownOutlined style={{ fontSize: 10 }} /> : <RightOutlined style={{ fontSize: 10 }} />}
                  <Text strong>{row.title}</Text>
                  {from ? <Tag style={{ marginInlineEnd: 0 }}>{from}</Tag> : null}
                  <Tag color={STATE_COLOR[state]} style={{ marginInlineEnd: 0 }}>{state}</Tag>
                  {/* Hovering explains; a click on the icon does not open or close the account. */}
                  <span onClick={(event) => event.stopPropagation()} onKeyDown={(event) => event.stopPropagation()}>
                    <InfoTip text={entryInfo(row)} />
                  </span>
                </Space>
                <div className="lockbox-entry-line" style={{ paddingLeft: 16 }}>
                  <Text type="secondary" style={SMALL}>
                    {[facts, has ? summary.line : ""].filter(Boolean).join(" · ")}
                  </Text>
                  {summary.waiting ? (
                    <Text type="warning" style={SMALL}>{facts || has ? " · " : ""}{waitingWords(summary.waiting)}</Text>
                  ) : null}
                </div>
              </div>
              {!has || state === "needs reconnect" ? (
                <Button size="small" type="primary" onClick={() => open(row, "used")}>{connectVerb(row)}</Button>
              ) : null}
            </div>
            {isOpen ? (
              <div className="lockbox-entry-body" style={{ paddingLeft: 16, marginTop: 6 }}>
                {state === "needs reconnect" ? (
                  <div><Text type="warning">Needs reconnecting: {reconnectWords(row.reconnect_reason, row.kind)}.</Text></div>
                ) : null}
                {reach?.warn ? <div><Text type="warning">{reach.line}</Text></div> : null}
                <div style={{ ...ROW, justifyContent: "flex-start", flexWrap: "wrap" }}>
                  {has ? (
                    <Space size={0} wrap>
                      {showRefresh && row.kind === "sign_in" && state === "connected" ? (
                        <Button size="small" type="text" loading={busy === `refresh:${row.entry}`}
                          onClick={() => void run(`refresh:${row.entry}`, `Could not refresh ${row.title}`,
                            () => refreshEntry({ headers: getHeaders() }, row.entry))}>
                          Refresh
                        </Button>
                      ) : null}
                      {state === "connected" ? (
                        <Button size="small" type="text" onClick={() => open(row, "used")}>{connectVerb(row)}</Button>
                      ) : null}
                      {disconnect(row, "used")}
                    </Space>
                  ) : null}
                  {reach?.install && row.install_url ? (
                    <a href={row.install_url} target="_blank" rel="noopener noreferrer" style={SMALL}>{INSTALL_APP}</a>
                  ) : null}
                </div>
                {connectForm(row, "used")}
                {row.replaces ? (
                  <div className="lockbox-replaced" style={{ marginTop: 8, paddingLeft: 12, borderLeft: "2px solid rgba(128, 128, 128, 0.3)" }}>
                    <div style={{ ...ROW, alignItems: "flex-start" }}>
                      <Space size={6} wrap>
                        <Text>Your {row.title} entry for all your projects</Text>
                        {row.replaces.state === "needs_reconnect" ? <Tag color="warning">needs reconnect</Tag> : null}
                        <InfoTip text={REPLACEMENT_NOTES.replaced} />
                      </Space>
                      <Space size={0}>
                        <Button size="small" type="text" onClick={() => open(row, "replaced")}>
                          {row.replaces.state === "needs_reconnect" ? "Reconnect" : "Replace"}
                        </Button>
                        {disconnect(row, "replaced")}
                      </Space>
                    </div>
                    <div><Text type="secondary" style={SMALL}>{replacedFacts(row.replaces, now).join(" · ")}</Text></div>
                    {connectForm(row, "replaced")}
                  </div>
                ) : null}
                {has ? <div className="lockbox-used-by" style={{ marginTop: 4 }}>{usesOf(row, uses)}</div> : null}
              </div>
            ) : null}
          </div>
        );
      })}
      {addable.length ? (
        <div className="lockbox-add" style={{ padding: "12px 0" }}>
          <Select<string>
            size="small"
            style={{ minWidth: 220 }}
            placeholder={ADD_A_CONNECTION}
            aria-label={ADD_A_CONNECTION}
            value={null}
            onChange={(entry) => { if (entry) add(entry); }}
            options={addable.map((row) => ({ value: row.entry, label: addOptionLabel(row) }))}
          />
        </div>
      ) : null}
      <OrganizationServers servers={organizationServers ?? []} />
    </div>
  );
}
