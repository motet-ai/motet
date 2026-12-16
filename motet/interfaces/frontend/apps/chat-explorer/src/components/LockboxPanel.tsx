/**
 * Motet - Chat Explorer - Lockbox Panel
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The Lockbox view in the right rail: the accounts and tokens agents
 *     use for the signed-in person. One line says what it is, and its info
 *     icon the rest (nobody gets a value back, an entry serves every
 *     project unless it was made for one). Each account is one summary
 *     line (who it acts as, how it was made, what uses it and what waits
 *     for the person's OK) that opens to its actions and its uses, grouped
 *     as Tools, Skills, Workspaces and Schedules (``LockboxEntries``).
 *     Where the project lets members give the agent's own code their
 *     accounts, an account that code can use offers "All my chats in this
 *     project": the default for every chat is set here. A sign-in reloads
 *     the list when its popup reports it finished; the view also reloads
 *     every half minute while it shows, for a change made elsewhere (an
 *     entry that stopped working, a token that expired). Under the
 *     accounts it names the tools that act as the organization, whoever
 *     uses them, by the organization's account ("as acme-bot").
 *
 * Dependencies:
 *     - @motet/client: the lockbox list and what it says of itself; the person's own workspaces and
 *       schedules, for their names
 *     - @motet/ui-common/components: LockboxEntries, the list and its actions
 *     - ./TurnErrorNotice: a failed load in the app's words
 *     - ./RailView: the rail view frame
 *     - ../hooks/usePanel: loading while showing
 *     - ../api/automations: scheduleTitle
 *
 * Usage:
 *     <LockboxPanel open={railOpen && railView === "lockbox"} headers={buildRequestHeaders(requestAuth)}
 *       chatTitles={{ c1: "Fix the build" }} />
 *
 * Notes:
 *     - An entry is the person's own; the list is for the project the
 *       headers name.
 *     - No value reaches the page: the API returns none.
 *     - A chat or a workspace whose code the person lets use an entry is
 *       listed under "Used by" by its name: a chat's from ``chatTitles``,
 *       one of the person's own workspaces' from their list, loaded here.
 *       A schedule the person allowed to use an entry is listed the same
 *       way, by the name its row has under Automations.
 *     - A failed action's message is LockboxEntries' own and stays until
 *       the next action; a reload clears only its own load error.
 */
import { useCallback, useRef, useState } from "react";
import { Button, Empty, Spin, Tooltip, Typography } from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import {
  chatTurnErrorFromUnknown, type ChatTurnError, listLockbox, type LockboxEntry, type OrganizationServer,
  LOCKBOX_ABOUT, LOCKBOX_INTRO, consumerSchedule, consumerWorkspace, mySchedules, ownWorkspaces,
} from "@motet/client";
import { scheduleTitle } from "../api/automations";
import { InfoTip, LockboxEntries } from "@motet/ui-common/components";
import { TurnErrorNotice } from "./TurnErrorNotice";
import { RailView } from "./RailView";
import { usePolling } from "../hooks/usePanel";

const { Text } = Typography;
const REFRESH_MS = 30_000;

export interface LockboxPanelProps {
  /** True while the view is showing in the rail; the list loads and refreshes then. */
  open: boolean;
  /** Request headers (auth and X-Project-Id) the rest of Chat Explorer sends. */
  headers: Record<string, string>;
  /** The person's chats by id, to name one whose code uses an entry. */
  chatTitles?: Record<string, string>;
}

export function LockboxPanel({ open, headers, chatTitles }: LockboxPanelProps) {
  const [found, setFound] = useState<{
    projectId: string; rows: LockboxEntry[]; organizationServers: OrganizationServer[]; agentAccounts: boolean;
  } | null>(null);
  const [workspaceNames, setWorkspaceNames] = useState<Record<string, string>>({});
  const [scheduleNames, setScheduleNames] = useState<Record<string, string>>({});
  const [loadError, setLoadError] = useState<ChatTurnError | null>(null);
  const headersRef = useRef(headers);
  headersRef.current = headers;

  const load = useCallback(async () => {
    try {
      const listed = await listLockbox({ headers: headersRef.current });
      setFound({ projectId: listed.project_id, rows: listed.entries, organizationServers: listed.organization_servers,
                 agentAccounts: listed.agent_accounts });
      setLoadError(null);
      const usesWorkspace = listed.entries.some((row) => row.uses.some((use) => consumerWorkspace(use.consumer)));
      if (usesWorkspace) {
        // Names only: a list that cannot be read, or a workspace with no name, leaves "One of your workspaces".
        const mine = await ownWorkspaces({ headers: headersRef.current }).catch(() => null);
        if (mine) setWorkspaceNames(Object.fromEntries(mine.workspaces.flatMap((w) => (w.name ? [[w.id, w.name]] : []))));
      }
      if (listed.entries.some((row) => row.uses.some((use) => consumerSchedule(use.consumer)))) {
        // Names only: a list that cannot be read leaves "One of your schedules".
        const mine = await mySchedules({ headers: headersRef.current }).catch(() => null);
        if (mine) setScheduleNames(Object.fromEntries(mine.schedules.map((s) => [s.schedule_id, scheduleTitle(s)])));
      }
    } catch (e) {
      setLoadError(chatTurnErrorFromUnknown(e));
    }
  }, []);

  usePolling(open, load, REFRESH_MS);

  return (
    <RailView
      title="Lockbox"
      extra={
        <Tooltip title="Reload">
          <Button size="small" type="text" icon={<ReloadOutlined />} onClick={() => void load()} aria-label="Reload your lockbox" />
        </Tooltip>
      }
    >
      <Text type="secondary">{LOCKBOX_INTRO} <InfoTip text={LOCKBOX_ABOUT} /></Text>
      {loadError && (
        <div style={{ marginTop: 12 }}><TurnErrorNotice error={loadError} title="Could not load your lockbox" /></div>
      )}
      {found === null && !loadError ? (
        <div style={{ textAlign: "center", padding: 24 }}><Spin /></div>
      ) : found && found.rows.length === 0 ? (
        <Empty style={{ marginTop: 16 }} description="Nothing in this organization takes an account or a token of yours." />
      ) : (
        <div style={{ marginTop: 4 }}>
          <LockboxEntries entries={found?.rows ?? []} projectId={found?.projectId ?? ""}
            getHeaders={() => headersRef.current} onChanged={load}
            useNames={{ chats: chatTitles, workspaces: workspaceNames, schedules: scheduleNames }}
            organizationServers={found?.organizationServers ?? []} offerAllChats={found?.agentAccounts ?? false} />
        </div>
      )}
    </RailView>
  );
}
