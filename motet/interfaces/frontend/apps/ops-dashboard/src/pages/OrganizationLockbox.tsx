/**
 * Motet - Ops Dashboard - Organization lockbox
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     Credentials › Organization accounts, for the organization's admin:
 *     the tokens of accounts the organization owns (a bot or team account)
 *     (GET /api/v1/lockbox/organization). One sentence says what they are;
 *     the rest is behind its info icon. "Needs you" comes first: a token
 *     to replace, and each run of a service principal refused for want of
 *     a share, with a button that shares the entry with it. Each account is
 *     a card: the service and its status, then who it acts as and the
 *     token's last four ("As acme-bot · token ending 4f2a"; where it
 *     serves, its expiry and who saved it behind an info icon), and Check,
 *     Replace and Remove (asked first, saying what stops). "Used by" lists
 *     each installed server that can use it, with a pill for whose name it
 *     acts in ("As acme-bot", or "Shared names only"), what it does with
 *     the account behind an info icon, and a switch for this project (a
 *     share switches none on). "Shared with" lists the service principals
 *     it is used as, each with the bundle that declares it, Stop sharing
 *     (and Share again for a share made for an earlier version of the
 *     organization's own service, which gives nothing until then), and a
 *     picker of the names installed bundles declare. "Servers with a key of
 *     their own" lists the servers whose key is their own row, used by that
 *     server alone. "Add an account" picks a service, then the token field.
 *
 * Dependencies:
 *     - ../api/organizationLockbox: the reads, the changes and every word
 *     - @motet/ui-common/components: TokenField
 *
 * Notes:
 *     - No value reaches the page: the API returns none and the token field
 *       is cleared when Save is pressed.
 *     - Uses and shares are for the page's project (the header's, or the
 *       admin's own); the page names it when it is not the default
 *       project.
 *     - A declared name with a ``*`` is never offered as a share; the hint
 *       names it, and the field takes a name it covers.
 */
import { useState } from "react";
import { Alert, AutoComplete, Button, Card, Empty, Popconfirm, Radio, Select, Space, Switch, Tag, Tooltip, Typography } from "antd";
import { InfoCircleOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { TokenField } from "@motet/ui-common/components";
import { message } from "../antdApp";
import { errorText } from "../api/http";
import {
  ORG_LOCKBOX_INTRO, ORG_LOCKBOX_MORE, STATE_COLOR, STATE_WORDS, accountLine, accountMore, checkOrganizationEntry,
  fetchOrganizationLockbox, needsYouLine, organizationLockboxKeys, patternHint, projectNote, reconnectWords,
  removeOrganizationEntry, removeWarning, saveOrganizationToken, setOrganizationUse, shareLine, shareOrganizationEntry,
  shareable, sharingNote, useLine, usePill, ALLOW_USE_AGAIN, SHARE_AGAIN, shareChangedLine, useChangedLine,
  type AddableService, type OrgEntryRow, type OrganizationLockbox as Lockbox,
} from "../api/organizationLockbox";
import type { Scope } from "../hooks/useScope";

const { Paragraph, Text } = Typography;

/** An info icon whose hover holds what a line leaves out. */
function More({ text, label }: { text: string; label: string }) {
  return (
    <Tooltip title={text}>
      <InfoCircleOutlined aria-label={label} style={{ marginLeft: 6, fontSize: 12 }} />
    </Tooltip>
  );
}

interface Props {
  scope: Scope;
}

function TokenForm({ title, help, busy, onSave, onCancel, chooseScope }: {
  title: string; help?: string; busy: boolean; onSave: (token: string, everyProject: boolean) => void;
  onCancel: () => void; chooseScope: boolean;
}) {
  const [everyProject, setEveryProject] = useState(true);
  return (
    <TokenField title={title} help={help} busy={busy} placeholder={`Paste the organization's ${title} token`}
                onCancel={onCancel} onSave={(token) => onSave(token, everyProject)}>
      {chooseScope ? (
        <Radio.Group size="small" value={everyProject ? "all" : "project"}
                     onChange={(e) => setEveryProject(e.target.value === "all")}
                     options={[{ value: "all", label: "All projects" }, { value: "project", label: "Only this project" }]} />
      ) : null}
    </TokenField>
  );
}

function EntryCard({ row, body, scope, run, busy }: {
  row: OrgEntryRow; body: Lockbox; scope: Scope; busy: string | null;
  run: (key: string, done: string, action: () => Promise<unknown>) => void;
}) {
  const [replacing, setReplacing] = useState(false);
  const [principal, setPrincipal] = useState("");
  const offered = shareable(body, row);
  const hint = patternHint(body);
  const connected = row.state === "connected";
  return (
    <Card size="small" style={{ marginBottom: 12 }}
          title={<Space wrap><Text strong>{row.title}</Text><Tag color={STATE_COLOR[row.state]}>{STATE_WORDS[row.state]}</Tag></Space>}
          extra={row.kind ? (
            <Space size={4} wrap>
              <Button size="small" loading={busy === `check:${row.entry}`}
                      onClick={() => run(`check:${row.entry}`, `Checked ${row.title}.`,
                                         () => checkOrganizationEntry(scope, row.entry))}>Check</Button>
              <Button size="small" onClick={() => setReplacing(!replacing)}>
                {row.state === "needs_reconnect" ? "Paste a new token" : "Replace"}
              </Button>
              <Popconfirm title={`Remove the organization's ${row.title} token?`} description={removeWarning(row)}
                          okText="Remove" okButtonProps={{ danger: true }}
                          onConfirm={() => run(`remove:${row.entry}`, `Removed the organization's ${row.title} token.`,
                                               () => removeOrganizationEntry(scope, row.entry))}>
                <Button size="small" danger loading={busy === `remove:${row.entry}`}>Remove</Button>
              </Popconfirm>
            </Space>
          ) : (
            <Button size="small" type="primary" onClick={() => setReplacing(true)}>Add a token</Button>
          )}>
      {row.kind ? (
        <div className="org-account-line">
          <Text>{accountLine(row)}</Text>
          {accountMore(row).length || row.replaces ? (
            <More label={`More about the organization's ${row.title} token`}
                  text={[...accountMore(row), ...(row.replaces ? [
                    `This project uses its own token in place of the one for all projects${
                      row.replaces.account ? ` (as ${row.replaces.account})` : ""}.`,
                  ] : [])].join(" · ")} />
          ) : null}
        </div>
      ) : (
        <Text type="secondary">A server you installed acts as the organization at {row.title} and has no token to use yet.</Text>
      )}
      {row.state === "needs_reconnect" ? (
        <div style={{ marginTop: 8 }}>
          <Text type="warning">Nothing uses this token now: {reconnectWords(row.reconnect_reason)}.</Text>
        </div>
      ) : null}
      {replacing ? (
        <div style={{ marginTop: 12 }}>
          <TokenForm title={row.title} busy={busy === `save:${row.entry}`} chooseScope={!row.kind}
                     onCancel={() => setReplacing(false)}
                     onSave={(token, everyProject) => run(`save:${row.entry}`, `Saved the organization's ${row.title} token.`,
                       async () => {
                         // Replace keeps the token where it is; a first one is for the projects the admin chose.
                         await saveOrganizationToken(scope, row.entry, token, row.kind ? row.scope !== "project" : everyProject);
                         setReplacing(false);
                       })} />
          {row.kind && row.used_by.some((u) => u.on && u.acts_as === "organization") ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              Servers that act as the organization with it start again with the new token.
            </Text>
          ) : null}
        </div>
      ) : null}

      <div style={{ marginTop: 16 }}>
        <Text strong>Used by</Text>
        <More label="About Used by" text="The tools you installed that can use this account in this project, and whose name each acts in." />
        {row.used_by.length === 0 ? (
          <div><Text type="secondary" style={{ fontSize: 12 }}>No installed server uses a {row.title} token.</Text></div>
        ) : row.used_by.map((use) => (
          <div key={use.consumer} className="org-use"
               style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, marginTop: 6 }}>
            <div>
              <Space size={6} wrap>
                <Text>{use.title}</Text>
                <Tag style={{ marginInlineEnd: 0 }}>{usePill(use, row.account)}</Tag>
                {use.service_changed ? null : <More label={`What ${use.title} does with it`} text={useLine(use, row.account)} />}
              </Space>
              {use.service_changed ? (
                <div><Text type="warning" style={{ fontSize: 12 }}>{useChangedLine(row.title)}</Text></div>
              ) : null}
            </div>
            {use.service_changed ? (
              <Button size="small" disabled={!row.kind} loading={busy === `use:${row.entry}:${use.consumer}`}
                      aria-label={`Allow ${use.title} again to use the organization's ${row.title} token`}
                      onClick={() => run(`use:${row.entry}:${use.consumer}`, `${use.title} may use it in this project.`,
                                         () => setOrganizationUse(scope, row.entry, use.consumer, true, true))}>
                {ALLOW_USE_AGAIN}
              </Button>
            ) : (
              <Switch size="small" checked={use.on} disabled={!row.kind}
                      aria-label={`${use.title} uses the organization's ${row.title} token in this project`}
                      loading={busy === `use:${row.entry}:${use.consumer}`}
                      onChange={(on) => run(`use:${row.entry}:${use.consumer}`,
                                            `${use.title} ${on ? "may use" : "no longer uses"} it in this project.`,
                                            () => setOrganizationUse(scope, row.entry, use.consumer, on))} />
            )}
          </div>
        ))}
      </div>

      <div style={{ marginTop: 16 }}>
        <Text strong>Shared with</Text>
        <More label="About sharing" text={sharingNote(row.account)} />
        {row.shared_with.length === 0 ? (
          <div><Text type="secondary" style={{ fontSize: 12 }}>No work that runs without a person uses it.</Text></div>
        ) : null}
        {row.shared_with.map((share) => (
          <div key={share.principal} className="org-share"
               style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, marginTop: 6 }}>
            <div>
              <Space size={6} wrap>
                <Text code>{share.principal}</Text>
                {share.bundle ? <Tag style={{ marginInlineEnd: 0 }}>from {share.bundle}</Tag> : null}
              </Space>
              {share.service_changed || !share.bundle ? (
                <div>
                  <Text type="warning" style={{ fontSize: 12 }}>
                    {share.service_changed ? shareChangedLine(share, row.title) : shareLine(share)}
                  </Text>
                </div>
              ) : null}
            </div>
            <Space size={8}>
              {share.service_changed ? (
                <Button size="small" disabled={!connected} loading={busy === `reshare:${row.entry}:${share.principal}`}
                        aria-label={`Share the organization's ${row.title} token with ${share.principal} again`}
                        onClick={() => run(`reshare:${row.entry}:${share.principal}`,
                                           `Shared ${row.title} with ${share.principal} again.`,
                                           () => shareOrganizationEntry(scope, row.entry, share.principal, true))}>
                  {SHARE_AGAIN}
                </Button>
              ) : null}
              <Button size="small" loading={busy === `unshare:${row.entry}:${share.principal}`}
                      onClick={() => run(`unshare:${row.entry}:${share.principal}`, `Stopped sharing with ${share.principal}.`,
                                         () => shareOrganizationEntry(scope, row.entry, share.principal, false))}>
                Stop sharing
              </Button>
            </Space>
          </div>
        ))}
        {connected ? (
          <Space.Compact style={{ marginTop: 8, width: "100%", maxWidth: 420 }}>
            <AutoComplete style={{ flex: 1 }} value={principal} onChange={setPrincipal}
                          aria-label={`A name to share the ${row.title} token with`}
                          placeholder="A name an installed bundle runs as"
                          options={offered.map((p) => ({ value: p.principal, label: `${p.principal} (${p.bundle})` }))} />
            <Button disabled={!principal.trim()} loading={busy === `share:${row.entry}`}
                    onClick={() => run(`share:${row.entry}`, `Shared ${row.title} with ${principal.trim()}.`, async () => {
                      await shareOrganizationEntry(scope, row.entry, principal.trim(), true);
                      setPrincipal("");
                    })}>Share</Button>
          </Space.Compact>
        ) : null}
        {connected && hint ? <div><Text type="secondary" style={{ fontSize: 12 }}>{hint}</Text></div> : null}
      </div>
    </Card>
  );
}

export function OrganizationLockbox({ scope }: Props) {
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState<string | null>(null);
  const [adding, setAdding] = useState<AddableService | null>(null);
  const found = useQuery({
    queryKey: organizationLockboxKeys.list(scope),
    queryFn: () => fetchOrganizationLockbox(scope),
    refetchInterval: 60_000,
  });
  const change = useMutation({
    mutationFn: async ({ action }: { key: string; done: string; action: () => Promise<unknown> }) => action(),
    onMutate: ({ key }) => setBusy(key),
    onSuccess: (_r, { done }) => message.success(done),
    onError: (err: unknown) => message.error(errorText(err)),
    onSettled: () => {
      setBusy(null);
      void queryClient.invalidateQueries({ queryKey: ["organization-lockbox"] });
    },
  });
  const run = (key: string, done: string, action: () => Promise<unknown>) => change.mutate({ key, done, action });
  const body = found.data;

  return (
    <>
      <Paragraph type="secondary" style={{ marginBottom: 16 }}>
        {ORG_LOCKBOX_INTRO}
        <More label="About organization accounts" text={ORG_LOCKBOX_MORE} />
      </Paragraph>
      {found.isError ? (
        <Alert type="error" showIcon title="Could not load the organization's accounts"
               description={errorText(found.error)} />
      ) : !body ? (
        <Text type="secondary">Loading…</Text>
      ) : (
        <>
          {body.needs_you.length ? (
            <Alert type="warning" showIcon style={{ marginBottom: 16 }} title="Needs you"
                   description={(
                     <Space orientation="vertical" size={6} style={{ width: "100%" }}>
                       {body.needs_you.map((need) => {
                         const row = body.entries.find((r) => r.entry === need.entry);
                         const canShare = need.what === "share" && row?.state === "connected"
                           && need.project_id === body.project_id;
                         return (
                           <div key={`${need.what}:${need.entry}:${need.principal}:${need.consumer}:${need.project_id}`}>
                             <Text>{needsYouLine(need, body.project_id)}</Text>
                             {canShare ? (
                               <Button size="small" type="link" loading={busy === `share:${need.entry}`}
                                       onClick={() => run(`share:${need.entry}`, `Shared ${need.title} with ${need.principal}.`,
                                         () => shareOrganizationEntry(scope, need.entry, need.principal, true))}>
                                 Share {need.title} with {need.principal}
                               </Button>
                             ) : need.what === "share" && !row?.kind ? (
                               <Text type="secondary"> Add a {need.title} token below first.</Text>
                             ) : null}
                           </div>
                         );
                       })}
                     </Space>
                   )} />
          ) : null}
          {projectNote(body.project_id) ? (
            <Text type="secondary" style={{ display: "block", marginBottom: 12 }}>{projectNote(body.project_id)}</Text>
          ) : null}
          {body.entries.length === 0 ? (
            <Empty style={{ marginBottom: 16 }} description="The organization has no accounts of its own yet." />
          ) : body.entries.map((row) => (
            <EntryCard key={row.entry} row={row} body={body} scope={scope} run={run} busy={busy} />
          ))}
          {body.services.length ? (
            <Card size="small" title="Add an account" style={{ marginBottom: 12 }}>
              <Select<string> size="small" style={{ minWidth: 240 }} placeholder="Pick a service"
                              aria-label="Pick a service to add the organization's token for"
                              value={adding?.entry ?? null}
                              onChange={(entry) => setAdding(body.services.find((s) => s.entry === entry) ?? null)}
                              options={body.services.map((s) => ({ value: s.entry, label: s.title }))} />
              {adding ? (
                <div style={{ marginTop: 12 }}>
                  <TokenForm key={adding.entry} title={adding.title} help={adding.help} chooseScope
                             busy={busy === `save:${adding.entry}`} onCancel={() => setAdding(null)}
                             onSave={(token, everyProject) => run(`save:${adding.entry}`,
                               `Saved the organization's ${adding.title} token.`, async () => {
                                 await saveOrganizationToken(scope, adding.entry, token, everyProject);
                                 setAdding(null);
                               })} />
                </div>
              ) : null}
            </Card>
          ) : null}
          {body.server_keys.length ? (
            <Card size="small" title="Servers with a key of their own">
              <Text type="secondary" style={{ fontSize: 12 }}>
                Each key was set when its server was added and is used by that server alone. Change it on the
                server, under Tools › MCP servers.
              </Text>
              {body.server_keys.map((key) => (
                <div key={key.entry} style={{ marginTop: 6 }}>
                  <Text>{key.title}</Text> <Tag>Used by {key.server_id} only</Tag>
                </div>
              ))}
            </Card>
          ) : null}
        </>
      )}
    </>
  );
}
