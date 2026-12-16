/**
 * Motet - Chat Explorer - Automations Panel
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The Automations view in the right rail: what the person has set
 *     agents to do without them, in their organization, as two tabs.
 *
 *     - Schedules (the tab it opens on): their own schedules, each named
 *       by its name or what it asks, On, Paused or how it ended, the
 *       workflow it runs when it runs one, how often it fires and when
 *       next, how many times it ran against its limit and end date, and
 *       its last error. Pause or Resume (Resume also starts a failed
 *       schedule again), and Delete (asks first).
 *       Schedules made in the open chat come first, tagged This chat, then
 *       those that can still fire.
 *     - A schedule's accounts (``ScheduleAccounts``): code in a scheduled
 *       run uses none of the person's accounts until they allow that
 *       schedule. The listing sends, for each of the person's own
 *       schedules that can still fire, the accounts its runs need and
 *       whether each is allowed; each is one line. Allowed: its level and
 *       "Make it read only" (or "Allow read and write") and Remove. Needs
 *       the person's OK, a refused run (with when it ran), or changed
 *       since they allowed it: Read only and Read and write.
 *     - Workflows: the workflows they saved, with their description, step
 *       count and who can run them, "Schedule it" (which puts a request for
 *       the agent in the message box, for the person to say when), "Share
 *       with project" or "Stop sharing", and Delete (asks first). A saved
 *       workflow is the person's own until they share it with the project
 *       it was saved in; the project's setting may refuse the share.
 *     - With neither, it says an agent can make both when asked.
 *
 * Dependencies:
 *     - Ant Design: Button, Empty, Popconfirm, Space, Spin, Tabs, Tag, Tooltip, Typography
 *     - @motet/client: error normalization, countText
 *     - @motet/client: the schedule and workflow calls, and scheduleAccounts (the listing's accounts in words)
 *     - ../api/automations: the schedule wording
 *     - @motet/client: setUse (a schedule's approval)
 *     - ./ScheduleAccounts: a schedule's accounts lines and their buttons
 *     - ./TurnErrorNotice: the load error with Retry
 *     - ./PanelNotice: the result line for the last action
 *     - ./RailView: the rail view frame
 *     - ../hooks/usePanel: loading while showing, and one action at a time
 *
 * Usage:
 *     <AutomationsPanel
 *       open={railOpen && railView === "automations"}
 *       conversationId={conversationId}
 *       headers={buildRequestHeaders(requestAuth)}
 *       onDraft={(text) => setInputValue(text)}
 *     />
 *
 * Notes:
 *     - Both lists load when the view starts showing and refresh every few
 *       seconds while it shows, so a schedule an agent just made, and a
 *       schedule's next run and run count, appear without a reload. A
 *       refresh keeps the rows on screen; only the first load shows a
 *       spinner.
 *     - The lists are the person's own even when they administer the
 *       organization (``mine=true``); Manage shows everyone's.
 *     - The accounts come with the schedules. A Lockbox the server could
 *       not read leaves the schedules without them.
 */
import { useCallback, useRef, useState } from "react";
import { Button, Empty, Popconfirm, Space, Spin, Tabs, Tag, Tooltip, Typography } from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import {
  chatTurnErrorFromUnknown, countText, type ChatTurnError, setUse, type AccessLevel, accessWords, scheduleAccounts,
  type ScheduleAccountRow, deleteSchedule, deleteWorkflow, shareWorkflow, mySchedules, myWorkflows, resumeSchedule,
  suspendSchedule, type MySchedule, type MyWorkflow,
} from "@motet/client";
import {
  workflowSharingText, canResume, isLive, nextText, ranAtText, runsText, runsWorkflowText, scheduleItPrompt, scheduleTitle,
  sortSchedules, statusLabel, whenText,
} from "../api/automations";
import { TurnErrorNotice } from "./TurnErrorNotice";
import { PanelNotice } from "./PanelNotice";
import { RailView } from "./RailView";
import { ScheduleAccounts } from "./ScheduleAccounts";
import { usePanelAction, usePolling } from "../hooks/usePanel";

const { Paragraph, Text } = Typography;
const REFRESH_MS = 10000;

const STATUS_COLOR: Record<string, string> = { active: "processing", failed: "error" };

export interface AutomationsPanelProps {
  /** True while the view is showing in the rail; the lists load and refresh then. */
  open: boolean;
  /** The open conversation, whose schedules come first; null before one exists. */
  conversationId: string | null;
  /** Request headers (auth and X-Project-Id) the rest of Chat Explorer sends. */
  headers: Record<string, string>;
  /** Put text in the message box for the person to finish and send ("Schedule it"). */
  onDraft?: (text: string) => void;
}

export function AutomationsPanel({ open, conversationId, headers, onDraft }: AutomationsPanelProps) {
  const [schedules, setSchedules] = useState<MySchedule[] | null>(null);
  const [workflows, setWorkflows] = useState<MyWorkflow[] | null>(null);
  const [loadError, setLoadError] = useState<ChatTurnError | null>(null);
  const headersRef = useRef(headers);
  headersRef.current = headers;

  const load = useCallback(async () => {
    try {
      const access = { headers: headersRef.current };
      const [s, w] = await Promise.all([mySchedules(access), myWorkflows(access)]);
      setSchedules(s.schedules);
      setWorkflows(w.registered_workflows);
      setLoadError(null);
    } catch (e) {
      setLoadError(chatTurnErrorFromUnknown(e));
    }
  }, []);

  usePolling(open, load, REFRESH_MS);
  const { busy, notice, act } = usePanelAction(load);

  const pauseOrResume = (s: MySchedule) =>
    canResume(s)
      ? act(`s:${s.schedule_id}`, () => resumeSchedule({ headers: headersRef.current }, s.schedule_id),
            `${scheduleTitle(s)}: resumed.`, "Could not resume the schedule")
      : act(`s:${s.schedule_id}`, () => suspendSchedule({ headers: headersRef.current }, s.schedule_id),
            `${scheduleTitle(s)}: paused. It will not run until you resume it.`, "Could not pause the schedule");

  const removeSchedule = (s: MySchedule) =>
    act(`s:${s.schedule_id}`, () => deleteSchedule({ headers: headersRef.current }, s.schedule_id),
        `${scheduleTitle(s)}: deleted.`, "Could not delete the schedule");

  /**
   * Allow one schedule's runs to use an account at a level, or stop that. Allowing from a row that says the
   * schedule changed approves what it runs now, and the request says so.
   */
  const setAccount = (s: MySchedule, row: ScheduleAccountRow, on: boolean, access?: AccessLevel) =>
    act(`s:${s.schedule_id}`,
        () => setUse({ headers: headersRef.current }, row.entry, row.consumer, on, on ? access : undefined, { approveChanged: on && row.status === "changed" }),
        on
          ? `${scheduleTitle(s)}: its runs can use ${row.title} as you, ${accessWords(access)}.`
          : `${scheduleTitle(s)}: its runs no longer use ${row.title}.`,
        on ? `Could not allow ${row.title} for the schedule` : `Could not remove ${row.title} from the schedule`);

  const toggleShare = (w: MyWorkflow) =>
    act(`w:${w.workflow_id}`, () => shareWorkflow({ headers: headersRef.current }, w.workflow_id, !w.shared),
        w.shared ? `${w.name}: only you can run it now.`
          : `${w.name}: everyone working in ${w.project_id || "its project"} can run it.`,
        w.shared ? "Could not stop sharing the workflow" : "Could not share the workflow");

  const removeWorkflow = (w: MyWorkflow) =>
    act(`w:${w.workflow_id}`, () => deleteWorkflow({ headers: headersRef.current }, w.workflow_id),
        `${w.name}: deleted.`, "Could not delete the workflow");

  const loadingFirst = schedules === null && !loadError;
  const nothingYet = schedules?.length === 0 && workflows?.length === 0;

  return (
    <RailView
      title="Automations"
      extra={
        <Tooltip title="Reload">
          <Button size="small" type="text" icon={<ReloadOutlined />} onClick={() => void load()} aria-label="Reload automations" />
        </Tooltip>
      }
    >
      <Paragraph type="secondary">
        What agents do for you without you there: schedules that run on their own, and workflows you saved.
      </Paragraph>

      <PanelNotice notice={notice} />

      {loadError ? (
        <TurnErrorNotice error={loadError} title="Could not load your automations" onRetry={() => void load()} />
      ) : loadingFirst ? (
        <div style={{ textAlign: "center", padding: 24 }}>
          <Spin />
        </div>
      ) : nothingYet ? (
        <Empty description="No schedules or workflows yet. Ask an agent to do something on a schedule, or to save steps as a workflow." />
      ) : (
        <Tabs
          size="small"
          defaultActiveKey="schedules"
          items={[
            {
              key: "schedules",
              label: `Schedules${schedules?.length ? ` (${schedules.length})` : ""}`,
              children: (
                <section aria-label="Schedules" className="panel-section">
                  {schedules && schedules.length > 0 ? (
                    <ul className="panel-list">
                      {sortSchedules(schedules, conversationId).map((s) => {
                        const key = `s:${s.schedule_id}`;
                        const timing = [whenText(s), nextText(s)].filter(Boolean).join(" · ");
                        const failing = s.last_error && (s.status === "failed" || s.consecutive_failures > 0);
                        // The server sends accounts only for the person's own schedules that can still fire.
                        const accounts = scheduleAccounts(s, ranAtText);
                        const workflowLine = runsWorkflowText(s, workflows);
                        return (
                          <li key={s.schedule_id} className="panel-row">
                            <div className="panel-row-text">
                              <span>{scheduleTitle(s)}</span>
                            </div>
                            <Space size={4} wrap className="panel-row-meta">
                              <Tag className="panel-tag" color={STATUS_COLOR[s.status] ?? "default"}>
                                {statusLabel(s.status)}
                              </Tag>
                              {conversationId && s.conversation_id === conversationId && (
                                <Tag className="panel-tag" color="blue">This chat</Tag>
                              )}
                            </Space>
                            {workflowLine && (
                              <div className="panel-row-meta">
                                <Text type="secondary">{workflowLine}</Text>
                              </div>
                            )}
                            <div className="panel-row-meta">
                              <Text type="secondary">{timing}</Text>
                            </div>
                            <div className="panel-row-meta">
                              <Text type="secondary">{runsText(s)}</Text>
                            </div>
                            {failing && (
                              <div className="panel-row-meta">
                                <Text type="danger">Last error: {s.last_error}</Text>
                              </div>
                            )}
                            <ScheduleAccounts rows={accounts} busy={busy}
                              onSet={(row, on, access) => void setAccount(s, row, on, access)} />
                            <Space size={4} className="panel-row-actions">
                              {(isLive(s) || canResume(s)) && (
                                <Button size="small" type="text" loading={busy === key} disabled={busy !== null}
                                  onClick={() => void pauseOrResume(s)}>
                                  {canResume(s) ? "Resume" : "Pause"}
                                </Button>
                              )}
                              <Popconfirm
                                title="Delete this schedule?"
                                description="It will not run again. Results of runs that already happened stay."
                                okText="Delete"
                                okButtonProps={{ danger: true }}
                                onConfirm={() => removeSchedule(s)}
                              >
                                <Button danger size="small" type="text" disabled={busy !== null}>
                                  Delete
                                </Button>
                              </Popconfirm>
                            </Space>
                          </li>
                        );
                      })}
                    </ul>
                  ) : (
                    <Text type="secondary">No schedules. Ask an agent to do something every morning, or at a time.</Text>
                  )}
                </section>
              ),
            },
            {
              key: "workflows",
              label: `Workflows${workflows?.length ? ` (${workflows.length})` : ""}`,
              children: (
                <section aria-label="Workflows" className="panel-section">
                  {workflows && workflows.length > 0 ? (
                    <>
                      <Paragraph type="secondary" className="panel-row-meta">
                        Only you can run these until you share one with the project you saved it in.
                      </Paragraph>
                      <ul className="panel-list">
                        {workflows.map((w) => (
                          <li key={w.workflow_id} className="panel-row">
                            <div className="panel-row-text">
                              <span>{w.name}</span>
                            </div>
                            {w.description && (
                              <div className="panel-row-meta">
                                <Text type="secondary">{w.description}</Text>
                              </div>
                            )}
                            <div className="panel-row-meta">
                              <Text type="secondary">
                                {countText(w.step_count, "step")} · {w.workflow_id}
                              </Text>
                            </div>
                            <div className="panel-row-meta">
                              <Text type="secondary">{workflowSharingText(w)}</Text>
                            </div>
                            <Space size={4} className="panel-row-actions">
                              {onDraft && (
                                <Tooltip title="Ask the agent to run it on a schedule: say when, then send.">
                                  <Button size="small" type="text" disabled={busy !== null}
                                    onClick={() => onDraft(scheduleItPrompt(w))}>
                                    Schedule it
                                  </Button>
                                </Tooltip>
                              )}
                              {w.shared ? (
                                <Button size="small" type="text" disabled={busy !== null}
                                  onClick={() => void toggleShare(w)}>
                                  Stop sharing
                                </Button>
                              ) : (
                                <Popconfirm
                                  title="Share this workflow with the project?"
                                  description="Everyone working in the project can find and run it, as themselves."
                                  okText="Share"
                                  onConfirm={() => toggleShare(w)}
                                >
                                  <Button size="small" type="text" disabled={busy !== null}>
                                    Share with project
                                  </Button>
                                </Popconfirm>
                              )}
                              <Popconfirm
                                title="Delete this workflow?"
                                description="No one can run it after this."
                                okText="Delete"
                                okButtonProps={{ danger: true }}
                                onConfirm={() => removeWorkflow(w)}
                              >
                                <Button danger size="small" type="text" loading={busy === `w:${w.workflow_id}`}
                                  disabled={busy !== null}>
                                  Delete
                                </Button>
                              </Popconfirm>
                            </Space>
                          </li>
                        ))}
                      </ul>
                    </>
                  ) : (
                    <Text type="secondary">No saved workflows. Ask an agent to save a set of steps as a workflow.</Text>
                  )}
                </section>
              ),
            },
          ]}
        />
      )}
    </RailView>
  );
}
