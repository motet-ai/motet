/**
 * Motet - Chat Explorer - Workspace Panel
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The Workspace view in the right rail, for the open conversation.
 *
 *     - Workspaces: the conversation's workspace for the agent's own code
 *       and one per skill it used, each Running or Parked, with the disk it
 *       used at its last call out of its limit, "Parks when idle" or the day
 *       it is deleted if unused, its running programs, Keep running
 *       (``KeepRunningControl``: while a program runs, keep that workspace
 *       running for a chosen time while the rest of the organization sleeps;
 *       "Kept running until 4:30 PM" with Stop while it is), and Reset. A reset
 *       asks first, then discards that workspace's files, installed packages
 *       and running processes, so the next call starts empty; files saved to
 *       the chat (artifacts) are kept.
 *     - Accounts in this chat's workspace (``WorkspaceCredentials``):
 *       which of the person's Lockbox accounts the agent's code in this
 *       chat's workspace may use, and at which level, with Give access, a
 *       Read / Read and write choice and Remove; the default for all chats
 *       is set in the Lockbox. Shown for a chat the server knows, to a
 *       person whose lockbox can be listed.
 *     - Previews: servers the agent runs in the chat's workspace, each on
 *       its own address only the person can open, shown open, asleep or
 *       ended (and why), with Open and Close on an open one. Open asks for a
 *       one-time link and loads it in a new tab, where the preview sets a
 *       cookie of its own.
 *     - Your workspaces (``OwnWorkspaceSection``): the person's own
 *       workspace attached to this chat, or Attach; and their workspaces,
 *       kept beyond any one chat, with New, Default, Keep unused and
 *       Delete.
 *     - With no conversation, or none that has run code yet, it says a
 *       workspace is made when the agent first runs code.
 *
 * Dependencies:
 *     - Ant Design: Button, Empty, Popconfirm, Space, Spin, Tag, Tooltip, Typography
 *     - @motet/ui-common: error normalization
 *     - @motet/client: the workspaces and previews calls, previewStatus
 *     - ../api/workspaces: workspaceLabel, usageText and lifeText
 *     - ./TurnErrorNotice: error notices with Retry
 *     - ./PanelNotice: the result line for the last action
 *     - ./RailView: the rail view frame
 *     - ./OwnWorkspaceSection: the person's own workspaces and this chat's attachment
 *     - ./WorkspaceCredentials: the entries this chat's workspace may use
 *     - ./KeepRunningControl: a row's keep-awake line and buttons
 *     - @motet/client: listLockbox and onLockboxChange, for that section
 *     - ../hooks/usePanel: loading while showing, and one action at a time
 *
 * Usage:
 *     <WorkspacePanel
 *       open={railOpen && railView === "workspace"}
 *       conversationId={conversationId}
 *       headers={buildRequestHeaders(requestAuth)}
 *     />
 *
 * Notes:
 *     - The lists (and the person's own workspaces) load when the view starts showing or the conversation
 *       changes, and refresh every few seconds while it shows, so programs
 *       and previews appear as the agent starts them. A refresh keeps the
 *       rows on screen; only the first load shows a spinner.
 *     - The lockbox is listed when the view opens, after an action here or
 *       a change elsewhere on the page (the thread's card), and at most
 *       every 30 seconds otherwise; a list that fails keeps what is shown.
 *     - A load that answers after the conversation changed is dropped. A
 *       404 (a new chat the server has not seen before its first message)
 *       shows the empty state, not an error.
 *     - Results and failures of each action are announced in a polite live
 *       region at the top; the rows use the panel list styles (``panel-*``).
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { Button, Empty, Popconfirm, Space, Spin, Tag, Tooltip, Typography } from "antd";
import { ExportOutlined, ReloadOutlined } from "@ant-design/icons";
import {
  chatTurnErrorFromUnknown, type ChatTurnError, listLockbox, onLockboxChange, type LockboxEntry,
  conversationWorkspaces, keepRunning, ownWorkspaces, resetWorkspace, stopKeepingRunning, type ConversationWorkspace,
  type KeepAwakeSetting, type OwnWorkspaces, closePreview, conversationPreviews, openPreview, previewStatus,
  type Preview,
} from "@motet/client";
import { lifeText, usageText, workspaceLabel } from "../api/workspaces";
import { TurnErrorNotice } from "./TurnErrorNotice";
import { PanelNotice } from "./PanelNotice";
import { RailView } from "./RailView";
import { OwnWorkspaceSection } from "./OwnWorkspaceSection";
import { WorkspaceCredentials } from "./WorkspaceCredentials";
import { KeepRunningControl } from "./KeepRunningControl";
import { usePanelAction, usePolling } from "../hooks/usePanel";

const { Paragraph, Text } = Typography;
const REFRESH_MS = 5000;
// The lockbox is a credential lookup per server: it is listed when the view opens, after a change on this page,
// and at most this often while the view shows.
const LOCKBOX_REFRESH_MS = 30_000;

export interface WorkspacePanelProps {
  /** True while the view is showing in the rail; the lists load and refresh then. */
  open: boolean;
  /** The open conversation; null before one exists. */
  conversationId: string | null;
  /** Request headers (auth and X-Project-Id) the rest of Chat Explorer sends. */
  headers: Record<string, string>;
}


function keyOf(w: ConversationWorkspace): string {
  return `${w.bundle_id}/${w.skill_name}`;
}

export function WorkspacePanel({ open, conversationId, headers }: WorkspacePanelProps) {
  const [workspaces, setWorkspaces] = useState<ConversationWorkspace[] | null>(null);
  const [previews, setPreviews] = useState<Preview[] | null>(null);
  const [own, setOwn] = useState<OwnWorkspaces | null>(null);
  const [attachedId, setAttachedId] = useState<string | null>(null);
  // Whether and for how long the organization lets a workspace be kept running; null while unknown.
  const [keepAwake, setKeepAwake] = useState<KeepAwakeSetting | null>(null);
  // The person's lockbox, for the Accounts section; null while unknown and when it cannot be listed.
  const [lockbox, setLockbox] = useState<{ project_id: string; entries: LockboxEntry[]; agent_accounts: boolean } | null>(null);
  // Whether the server knows this conversation: a use can be given only for a chat it does.
  const [known, setKnown] = useState(false);
  const [loadError, setLoadError] = useState<ChatTurnError | null>(null);
  const headersRef = useRef(headers);
  headersRef.current = headers;
  const loadSeq = useRef(0);
  // When the lockbox was last listed for what is shown; 0 has the next load list it.
  const lockboxAt = useRef(0);

  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    try {
      const mine = await ownWorkspaces({ headers: headersRef.current });
      if (seq !== loadSeq.current) return;
      setOwn(mine);
      if (!conversationId) return;
      const listLockboxNow = Date.now() - lockboxAt.current >= LOCKBOX_REFRESH_MS;
      const [ws, pv, box] = await Promise.all([
        conversationWorkspaces({ headers: headersRef.current }, conversationId),
        conversationPreviews({ headers: headersRef.current }, conversationId),
        // A session that cannot list a lockbox (not a person's own sign-in) has no Accounts section.
        listLockboxNow ? listLockbox({ headers: headersRef.current }).catch(() => null) : null,
      ]);
      if (seq !== loadSeq.current) return;
      setWorkspaces(ws.workspaces);
      setAttachedId(ws.attached_workspace_id);
      setKeepAwake(ws.keep_awake ?? null);
      setPreviews(pv.previews);
      if (listLockboxNow) {
        lockboxAt.current = Date.now();
        // A list that failed keeps what was shown: the section does not vanish over one failed request.
        if (box) setLockbox(box);
      }
      setKnown(true);
      setLoadError(null);
    } catch (e) {
      if (seq !== loadSeq.current) return;
      const error = chatTurnErrorFromUnknown(e);
      // A chat the server has not seen yet (no first message) has no workspace.
      if (error.status === 404) {
        setWorkspaces([]);
        setAttachedId(null);
        setPreviews([]);
        setKnown(false);
        setLoadError(null);
        return;
      }
      setLoadError(error);
    }
  }, [conversationId]);
  // After an action of this view the lockbox is listed again with the rest.
  const reload = useCallback(() => {
    lockboxAt.current = 0;
    return load();
  }, [load]);
  const { busy, notice, setNotice, act } = usePanelAction(reload);
  const busyRef = useRef(busy);
  busyRef.current = busy;

  // Another part of the page changed the lockbox (the thread's card gave access): list it again now. An action
  // of this view reloads when it ends.
  useEffect(() => onLockboxChange(() => {
    lockboxAt.current = 0;
    if (open && busyRef.current === null) void load();
  }), [open, load]);

  // Another conversation has other workspaces: drop what was shown.
  useEffect(() => {
    loadSeq.current += 1;
    setWorkspaces(null);
    setAttachedId(null);
    setKeepAwake(null);
    setPreviews(null);
    setLockbox(null);
    lockboxAt.current = 0;
    setKnown(false);
    setLoadError(null);
    setNotice(null);
  }, [conversationId]);

  // The person's own workspaces load without a conversation too.
  usePolling(open, load, REFRESH_MS);

  const reset = (w: ConversationWorkspace) =>
    conversationId
      ? act(keyOf(w), () => resetWorkspace({ headers: headersRef.current }, conversationId, w),
            `${workspaceLabel(w)}: reset. The next call starts with an empty workspace.`, "Could not reset the workspace")
      : undefined;

  const keep = (w: ConversationWorkspace, choice: string) =>
    conversationId
      ? act(`keep:${keyOf(w)}`, () => keepRunning({ headers: headersRef.current }, conversationId, w, choice),
            `${workspaceLabel(w)}: kept running${choice === "until_finished" ? " until its programs finish" :
              ""}. The rest of the organization sleeps as usual.`, "Could not keep the workspace running")
      : undefined;

  const stopKeeping = (w: ConversationWorkspace) =>
    conversationId
      ? act(`keep:${keyOf(w)}`, () => stopKeepingRunning({ headers: headersRef.current }, conversationId, w),
            `${workspaceLabel(w)}: no longer kept running. It pauses with its programs when the chat is idle.`,
            "Could not stop keeping the workspace running")
      : undefined;

  const close = (p: Preview) =>
    act(p.id, () => closePreview({ headers: headersRef.current }, p.id),
        `Closed the preview of ${p.process} on port ${p.port}.`, "Could not close the preview");

  const openInTab = async (p: Preview) => {
    // Opened now, while the click still counts, and pointed at the link once the API answers.
    const tab = window.open("", "_blank");
    setNotice(null);
    try {
      const { url } = await openPreview({ headers: headersRef.current }, p.id);
      if (tab) {
        tab.opener = null;
        tab.location.href = url;
      } else {
        window.location.assign(url);
      }
    } catch (e) {
      tab?.close();
      setNotice({ kind: "error", text: "Could not open the preview", error: chatTurnErrorFromUnknown(e) });
    }
  };

  const loadingFirst = !!conversationId && workspaces === null && !loadError;
  const nothingYet = !conversationId || (workspaces?.length === 0 && previews?.length === 0);

  return (
    <RailView
      title="Workspace"
      extra={
        <Tooltip title="Reload">
          <Button
            size="small"
            type="text"
            icon={<ReloadOutlined />}
            onClick={() => void load()}
            aria-label="Reload workspace"
          />
        </Tooltip>
      }
    >
      <Paragraph type="secondary">
        The agent keeps files, installed packages and running programs for this chat in a workspace, and can show you
        a server it runs there as a preview only you can open.
      </Paragraph>

      <PanelNotice notice={notice} />

      {!loadError && (
        <OwnWorkspaceSection
          conversationId={workspaces === null ? null : conversationId}
          headers={headers}
          own={own}
          attachedId={attachedId}
          act={act}
          busy={busy}
        />
      )}

      {!loadError && conversationId && known && lockbox && (
        <WorkspaceCredentials
          conversationId={conversationId}
          attachedId={attachedId}
          lockbox={lockbox}
          getHeaders={() => headersRef.current}
          act={act}
          busy={busy}
        />
      )}

      {loadError ? (
        <TurnErrorNotice error={loadError} title="Could not load the workspace" onRetry={() => void load()} />
      ) : loadingFirst ? (
        <div style={{ textAlign: "center", padding: 24 }}>
          <Spin />
        </div>
      ) : nothingYet ? (
        <Empty description="No workspace of this chat's yet. One is made when the agent first runs code in it." />
      ) : (
        <>
          <section aria-label="Workspaces" className="panel-section">
            <Text strong className="panel-section-title">This chat's workspaces</Text>
            {workspaces && workspaces.length > 0 ? (
              <ul className="panel-list">
                {workspaces.map((w) => (
                  <li key={keyOf(w)} className="panel-row">
                    <div className="panel-row-text">
                      <span>{workspaceLabel(w)}</span>
                      <Tag className="panel-tag" color={w.state === "running" ? "processing" : "default"}>
                        {w.state === "running" ? "Running" : "Parked"}
                      </Tag>
                    </div>
                    <div className="panel-row-meta">
                      <Text type="secondary">{[usageText(w), lifeText(w)].filter(Boolean).join(" · ")}</Text>
                    </div>
                    {w.running.length > 0 && (
                      <div className="panel-row-meta">
                        <Text type="secondary">Programs: {w.running.join(", ")}</Text>
                      </div>
                    )}
                    <KeepRunningControl
                      workspace={w}
                      setting={keepAwake}
                      busy={busy === `keep:${keyOf(w)}`}
                      disabled={busy !== null}
                      onKeep={(choice) => void keep(w, choice)}
                      onStop={() => void stopKeeping(w)}
                    />
                    <div className="panel-row-actions">
                      <Popconfirm
                        title={`Reset ${workspaceLabel(w).toLowerCase()}?`}
                        description="Its files, packages and programs are deleted. Files saved to the chat stay."
                        okText="Reset"
                        okButtonProps={{ danger: true }}
                        onConfirm={() => reset(w)}
                      >
                        <Button danger size="small" type="text" loading={busy === keyOf(w)} disabled={busy !== null}>
                          Reset
                        </Button>
                      </Popconfirm>
                    </div>
                  </li>
                ))}
              </ul>
            ) : (
              <Text type="secondary">No workspace yet.</Text>
            )}
          </section>

          <section aria-label="Previews" className="panel-section">
            <Text strong className="panel-section-title">Previews</Text>
            {previews && previews.length > 0 ? (
              <ul className="panel-list">
                {previews.map((p) => (
                  <li key={p.id} className="panel-row">
                    <div className="panel-row-text">
                      <span>
                        {p.process} on port {p.port}
                      </span>
                    </div>
                    <div className="panel-row-meta">
                      <Text type="secondary">{previewStatus(p)}</Text>
                    </div>
                    {p.state === "open" && (
                      <Space size={4} className="panel-row-actions">
                        <Button size="small" type="text" icon={<ExportOutlined />} onClick={() => void openInTab(p)}>
                          Open
                        </Button>
                        <Popconfirm
                          title="Close this preview?"
                          description="Its address stops working. The server keeps running in the workspace."
                          okText="Close preview"
                          onConfirm={() => close(p)}
                        >
                          <Button size="small" type="text" loading={busy === p.id} disabled={busy !== null}>
                            Close
                          </Button>
                        </Popconfirm>
                      </Space>
                    )}
                  </li>
                ))}
              </ul>
            ) : (
              <Text type="secondary">No previews in this chat.</Text>
            )}
          </section>
        </>
      )}
    </RailView>
  );
}
