/**
 * Motet - Chat Explorer - Workspace Credentials
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The Workspace view's "Accounts in this chat's workspace" section:
 *     which of the person's Lockbox accounts the code the agent runs in
 *     this chat's workspace may use, and at which level. The heading's
 *     info icon says what that means (the code never sees the token).
 *
 *     - Each service a workspace can use is one line: its name, a Read /
 *       Read and write choice and Remove once it is given, Give access
 *       when it is not, and an info icon with the row in full ("`gh` and
 *       `git` to github.com act as you, read only"). Give access asks
 *       first and starts read only; Read and write asks first.
 *     - A chat with no use of its own that the person's default for all
 *       chats covers says "from your default for all chats". That default
 *       is read only: Read and write gives this chat its own use at read
 *       and write (your other chats stay read only), and Remove takes the
 *       account out of this chat only. One line points at the Lockbox,
 *       where the default for all chats is set.
 *     - When the chat works in one of the person's own workspaces, the
 *       heading says "this workspace" and a grant holds in every chat the
 *       workspace is attached to.
 *     - With the project's setting off, the section says so and offers
 *       nothing. An account that is missing or needs reconnecting says to
 *       deal with it in the Lockbox; one the organization does not allow
 *       here says so.
 *
 * Dependencies:
 *     - Ant Design: Button, Popconfirm, Space, Tooltip, Typography
 *     - @motet/client: setUse and the list's types
 *     - @motet/client: credentialsLine and its wording
 *     - @motet/ui-common/components/lockbox: InfoTip
 *     - ../hooks/usePanel: the panel's ``act`` (one action at a time, a notice for each)
 *
 * Usage:
 *     <WorkspaceCredentials
 *       conversationId={conversationId}
 *       attachedId={attachedId}
 *       lockbox={{ project_id, entries, agent_accounts }}
 *       getHeaders={() => headersRef.current}
 *       act={act}
 *       busy={busy}
 *     />
 *
 * Notes:
 *     - What each row says, its state and where a grant holds are decided
 *       by ``credentialsLine`` (``@motet/ui-common``); this file draws the
 *       row, picks the controls its state takes and sends the person's
 *       choice.
 *     - Every grant the person makes from here starts read only, a chat
 *       given access again after Remove included. Read and write is its
 *       own choice, with its own question.
 *     - No value is shown or held: the Lockbox list has none.
 */
import { Button, Popconfirm, Space, Tooltip, Typography } from "antd";
import {
  CREDENTIALS_DEFAULT_POINTER, GIVE_ACCESS, GRANT_WARNING, WRITE_WARNING, credentialsLine, grantQuestion,
  raiseQuestion, type CredentialRow, setUse, type AccessLevel, type LockboxEntry,
} from "@motet/client";
import { InfoTip } from "@motet/ui-common/components/lockbox";
import type { PanelAct } from "../hooks/usePanel";

const { Text } = Typography;

export interface WorkspaceCredentialsProps {
  /** The open conversation. */
  conversationId: string;
  /** The person's own workspace this chat works in; null for the chat's own workspace. */
  attachedId: string | null;
  /** The person's lockbox as the API lists it for the request's project. */
  lockbox: { project_id: string; entries: LockboxEntry[]; agent_accounts: boolean };
  /** The page's request headers, read at each call. */
  getHeaders: () => Record<string, string>;
  act: PanelAct;
  busy: string | null;
}

export function WorkspaceCredentials({ conversationId, attachedId, lockbox, getHeaders, act, busy }: WorkspaceCredentialsProps) {
  const line = credentialsLine(lockbox.entries, {
    projectId: lockbox.project_id, conversationId, attachedWorkspaceId: attachedId ?? "",
    agentAccounts: lockbox.agent_accounts,
  });
  const where = line.place;

  const give = (row: CredentialRow) =>
    act(`cred:${row.entry}`, () => setUse({ headers: getHeaders() }, row.entry, row.consumer, true, "read"),
        `${row.title}: the agent's code in ${where} can now use it as you, read only.`, `Could not give ${where} ${row.title}`);
  const remove = (row: CredentialRow) =>
    act(`cred:${row.entry}`, () => setUse({ headers: getHeaders() }, row.entry, row.consumer, false),
        `${row.title}: no longer used in ${where}. It stops at the agent's next command.`, `Could not remove ${row.title}`);
  const level = (row: CredentialRow, access: AccessLevel) =>
    act(`cred:${row.entry}`, () => setUse({ headers: getHeaders() }, row.entry, row.consumer, true, access),
        access === "write"
          ? `${row.title}: the agent's code in ${where} can now read and change things as you.${
            row.status === "by_default" ? " Your other chats stay read only." : ""}`
          : `${row.title}: read only in ${where} again.`,
        `Could not change what ${where} may do with ${row.title}`);

  /** The Read / Read and write choice of a given account: the level in force is selected; write asks first. */
  const levels = (row: CredentialRow) => {
    const write = row.access === "write";
    const raise = (
      <Button size="small" type={write ? "primary" : "default"} disabled={busy !== null || row.heldToRead}
        aria-pressed={write}>
        Read and write
      </Button>
    );
    return (
      <Space.Compact size="small" className="credential-level">
        <Button size="small" type={write ? "default" : "primary"} aria-pressed={!write} disabled={busy !== null}
          onClick={() => { if (write) void level(row, "read"); }}>
          Read
        </Button>
        {row.heldToRead ? (
          <Tooltip title={`Your organization holds ${row.title} to read only.`}>{raise}</Tooltip>
        ) : write ? raise : (
          <Popconfirm
            title={`${raiseQuestion(row.title, where)}?`}
            description={
              <div style={{ maxWidth: 320 }}>
                {WRITE_WARNING}
                {row.status === "by_default" ? " Only this chat changes: your other chats stay read only." : ""}
              </div>
            }
            okText="Allow read and write"
            okButtonProps={{ danger: true }}
            onConfirm={() => level(row, "write")}
          >
            {raise}
          </Popconfirm>
        )}
      </Space.Compact>
    );
  };

  return (
    <section aria-label="Accounts" className="panel-section">
      <Space size={6} className="panel-section-title">
        <Text strong>{line.title}</Text>
        <InfoTip text={line.note} />
      </Space>
      {!line.offered && <div className="panel-row-meta"><Text type="secondary">{line.note}</Text></div>}
      {line.offered && line.rows.length === 0 && (
        <Text type="secondary">Nothing in your lockbox can be used from a workspace yet.</Text>
      )}
      {line.rows.length > 0 && (
        <ul className="panel-list">
          {line.rows.map((row) => {
            const working = busy === `cred:${row.entry}`;
            const given = row.status === "granted" || row.status === "by_default";
            const givable = row.status === "available" || row.status === "off_here";
            return (
              <li key={row.entry} className="panel-row" data-entry={row.entry} data-status={row.status}>
                <div className="panel-row-text">
                  <Space size={6} wrap>
                    <span>{row.title}</span>
                    {row.short ? <Text type="secondary" style={{ fontSize: 12 }}>{row.short}</Text> : null}
                    <InfoTip text={withCodeText(row.line)} />
                  </Space>
                </div>
                {(given || givable) && (
                  <Space size={4} wrap className="panel-row-actions">
                    {given && levels(row)}
                    {given && (
                      <Button danger size="small" type="text" loading={working} disabled={busy !== null}
                        onClick={() => remove(row)}>
                        Remove
                      </Button>
                    )}
                    {givable && (
                      <Popconfirm
                        title={`${grantQuestion(row.title, where)}?`}
                        description={<div style={{ maxWidth: 320 }}>{GRANT_WARNING} It starts read only.</div>}
                        okText={GIVE_ACCESS}
                        onConfirm={() => give(row)}
                      >
                        <Button size="small" type="primary" loading={working} disabled={busy !== null}>{GIVE_ACCESS}</Button>
                      </Popconfirm>
                    )}
                  </Space>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {line.offered && line.scope === "chat" && line.rows.length > 0 && (
        <div className="panel-row-meta"><Text type="secondary" style={{ fontSize: 12 }}>{CREDENTIALS_DEFAULT_POINTER}</Text></div>
      )}
    </section>
  );
}

/** A row's words for its info icon: a program's name written as code (`gh`) reads as plain text there. */
function withCodeText(text: string): string {
  return text.replace(/`([^`]+)`/g, "$1");
}
