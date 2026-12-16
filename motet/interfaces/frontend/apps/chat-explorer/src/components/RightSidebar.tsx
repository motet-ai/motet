/**
 * Motet - Chat Explorer - Right Sidebar
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     The right rail: an icon strip on the window's edge and, when the rail
 *     is open, one view beside it. The views are Activity (built here) and
 *     the views the app passes in (Workspace, Files, Memory, Automations,
 *     Lockbox).
 *
 *     - Activity: the turn's tool and workflow steps, one collapsible
 *       subsection per agent when SSE frames carry agent_id, and the Event
 *       Bus and Errors cards when Motet Settings turns them on. Provider
 *       thinking text is not shown here; it stays on the chat bubble or
 *       spawn card. An agent's subsection appears when it starts thinking
 *       and shows a Thinking spinner while the trace is in progress.
 *     - The strip: one icon button per view, with its name as tooltip and
 *       accessible name. A click opens the rail on that view; a click on
 *       the view already showing closes the rail. On a wide window the strip
 *       stays on screen when the rail is closed; in a narrow one (``narrow``)
 *       the closed rail is hidden and the app's header button opens it.
 *     - While a turn runs and Activity is not showing, the Activity icon
 *       carries a dot; the rail never switches views on its own.
 *
 * Dependencies:
 *     - @ant-design/x: ThoughtChain
 *     - Ant Design: Badge, Button, Card, Collapse, Layout/Sider, Tooltip, Tree, Typography
 *     - ./RailView: the view frame (title row and scrolling body)
 *
 * Usage:
 *     <RightSidebar
 *       collapsed={collapsed}
 *       view={view}
 *       onSelectView={selectView}
 *       extraViews={[{ key: "files", label: "Files", icon: <FileTextOutlined />, node: <FilesPanel ... /> }]}
 *       ...activity props
 *     />
 *
 * Notes:
 *     - Every view stays mounted while hidden, so it keeps its state; the
 *       app tells each panel whether it is showing (its ``open`` prop), and
 *       panels load and poll only then.
 */
import { useState, useEffect, useMemo, type ReactNode } from "react";
import { Badge, Button, Card, Collapse, Layout, Tooltip, Tree, Typography } from "antd";
import { LoadingOutlined, NodeIndexOutlined } from "@ant-design/icons";
import { ThoughtChain, type ThoughtChainItemType } from "@ant-design/x";
import { jsonToTreeData, getEventRootLabel } from "../utils";
import { formatCostUsd, DEFAULT_STREAM_AGENT_KEY, type AgentReasoningPanel } from "@motet/client";
import { RailView } from "./RailView";

const { Sider } = Layout;
const { Text } = Typography;

/** The icon strip's width; the rail's closed width. */
export const RAIL_STRIP_WIDTH = 48;
/** The open rail: strip plus view. */
const RAIL_OPEN_WIDTH = RAIL_STRIP_WIDTH + 420;

export type RailViewKey = "activity" | "workspace" | "files" | "memory" | "automations" | "lockbox";

/** A view the app adds to the rail beside Activity. */
export interface RailExtraView {
  key: Exclude<RailViewKey, "activity">;
  /** Name in the strip's tooltip and the button's accessible name. */
  label: string;
  icon: ReactNode;
  node: ReactNode;
}

interface RightSidebarProps {
  token: unknown;
  collapsed: boolean;
  /** A narrow window: the open rail lies over the thread */
  narrow?: boolean;
  /** The view showing when the rail is open. */
  view: RailViewKey;
  /** Strip click: open the rail on a view, or close it when that view is showing. */
  onSelectView: (view: RailViewKey) => void;
  /** Views after Activity, in strip order. */
  extraViews?: RailExtraView[];
  /** Per-agent step chain; one entry when only one stream */
  reasoningPanels: AgentReasoningPanel[];
  /** Selected chat agent (used to seed initial accordion panel before first stream frames). */
  selectedAgentId?: string;
  selectedAgentName?: string;
  eventBus: unknown[];
  errors: string[];
  watchEventsEnabled: boolean;
  showErrorsEnabled: boolean;
  /** True while the current turn is still streaming. */
  isRequesting?: boolean;
  /** True when this chat already has an assistant reply (direct or with tools). */
  hasAssistantReply?: boolean;
  /** Show priced agent cost under each step list. */
  showAgentCost?: boolean;
}

function emptyStepsLabel(isRequesting: boolean, hasAssistantReply: boolean): string {
  if (isRequesting) return "Responding Directly";
  if (hasAssistantReply) return "Responded Directly";
  return "No tools used yet";
}

function ReasoningPanelBody({
  panel,
  headingMode,
  emptyLabel,
  showAgentCost,
}: {
  panel: AgentReasoningPanel;
  /** `full`: show registry name + id (single-panel). `none`: title is on Collapse header only. */
  headingMode: "full" | "none";
  emptyLabel: string;
  showAgentCost: boolean;
}) {
  const showHeading =
    headingMode === "full" && panel.agentKey !== DEFAULT_STREAM_AGENT_KEY;
  const agentCost = showAgentCost ? formatCostUsd(panel.costUsd) : null;
  const hasSteps = panel.thoughtChainItems.length > 0;

  return (
    <div className="reasoning-panel-body">
      {showHeading && (
        <div style={{ marginBottom: 4 }}>
          <Text strong style={{ fontSize: 14 }}>
            {panel.agentName}
          </Text>
          <Text type="secondary" style={{ display: "block", fontSize: 11, marginTop: 2 }}>
            {panel.agentKey}
          </Text>
        </div>
      )}
      {panel.thinkingActive && (
        <Text type="secondary" className="reasoning-thinking-indicator">
          <LoadingOutlined spin aria-hidden />
          Thinking
        </Text>
      )}
      {hasSteps ? (
        <div className="reasoning-panel-steps">
          <ThoughtChain items={panel.thoughtChainItems as ThoughtChainItemType[]} line="solid" />
        </div>
      ) : panel.thinkingActive ? null : (
        <Text type="secondary">{emptyLabel}</Text>
      )}
      {agentCost && (
        <Text type="secondary" style={{ fontSize: 12 }}>
          {agentCost}
        </Text>
      )}
    </div>
  );
}

export function RightSidebar({
  token,
  collapsed,
  narrow = false,
  view,
  onSelectView,
  extraViews = [],
  reasoningPanels,
  selectedAgentId,
  selectedAgentName,
  eventBus,
  errors,
  watchEventsEnabled,
  showErrorsEnabled,
  isRequesting = false,
  hasAssistantReply = false,
  showAgentCost = true,
}: RightSidebarProps) {
  const t = token as { colorBgLayout?: string; colorBorder?: string; colorBgContainer?: string };

  const seededPanel: AgentReasoningPanel = {
    agentKey: selectedAgentId || DEFAULT_STREAM_AGENT_KEY,
    displayLabel: selectedAgentName || "Assistant",
    agentName: selectedAgentName || "Assistant",
    thoughtChainItems: [],
    thinkingText: null,
    thinkingComplete: false
  };
  const hasTurnPanel = reasoningPanels.length > 0;
  const effectivePanels = hasTurnPanel ? reasoningPanels : [seededPanel];
  const emptyLabel = emptyStepsLabel(isRequesting, hasAssistantReply || hasTurnPanel);

  const [expandedKeys, setExpandedKeys] = useState<string[]>(() =>
    effectivePanels.map((p) => p.agentKey)
  );

  const panelKeyString = useMemo(
    () => effectivePanels.map((p) => p.agentKey).join(","),
    [effectivePanels]
  );

  useEffect(() => {
    const panelKeys = panelKeyString.split(",").filter(Boolean);
    const newKeys = panelKeys.filter((k) => !expandedKeys.includes(k));
    if (newKeys.length > 0) {
      setExpandedKeys((prev) => [...prev, ...newKeys]);
    }
  }, [panelKeyString]);

  const reasoningInner =
    (
      <Collapse
        size="small"
        activeKey={expandedKeys}
        onChange={(keys) => setExpandedKeys(Array.isArray(keys) ? (keys as string[]) : [keys as string])}
        items={effectivePanels.map((p) => ({
          key: p.agentKey,
          label: (
            <span>
              <Text strong>{p.agentName}</Text>
              {p.agentKey !== DEFAULT_STREAM_AGENT_KEY && (
                <Text type="secondary" style={{ marginLeft: 8, fontSize: 11, fontWeight: "normal" }}>
                  {p.agentKey}
                </Text>
              )}
            </span>
          ),
          children: (
            <ReasoningPanelBody
              panel={p}
              headingMode="none"
              emptyLabel={emptyLabel}
              showAgentCost={showAgentCost}
            />
          )
        }))}
      />
    );

  const activityNode = (
    <RailView title="Activity">
      <div className="rail-activity">
        {reasoningInner}
        {watchEventsEnabled && (
          <Card title="Event Bus" size="small" style={{ background: t.colorBgContainer }}>
            {eventBus.length === 0 ? (
              <Text type="secondary">No events</Text>
            ) : (
              <div>
                {eventBus.map((item: unknown, idx: number) => (
                  <div
                    key={idx}
                    style={{ padding: "8px 0", borderBottom: `1px solid ${t.colorBorder}` }}
                  >
                    <Tree
                      showLine
                      selectable={false}
                      defaultExpandAll={false}
                      treeData={jsonToTreeData(item, `event:${idx}`, getEventRootLabel(item, idx))}
                    />
                  </div>
                ))}
              </div>
            )}
          </Card>
        )}
        {showErrorsEnabled && (
          <Card title="Errors" size="small" style={{ background: t.colorBgContainer }}>
            {errors.length === 0 ? (
              <Text type="secondary">No errors</Text>
            ) : (
              <div>
                {errors.map((err: string, idx: number) => (
                  <div
                    key={idx}
                    style={{ padding: "8px 0", borderBottom: `1px solid ${t.colorBorder}` }}
                  >
                    <Text type="danger">{err}</Text>
                  </div>
                ))}
              </div>
            )}
          </Card>
        )}
      </div>
    </RailView>
  );

  const views: Array<{ key: RailViewKey; label: string; icon: ReactNode; node: ReactNode }> = [
    { key: "activity", label: "Activity", icon: <NodeIndexOutlined />, node: activityNode },
    ...extraViews,
  ];
  const shown = views.some((v) => v.key === view) ? view : "activity";
  const activityDot = isRequesting && (collapsed || shown !== "activity");

  return (
    <Sider
      width={RAIL_OPEN_WIDTH}
      collapsedWidth={RAIL_STRIP_WIDTH}
      collapsible
      collapsed={collapsed}
      trigger={null}
      className={narrow ? "rail-right-sider rail-right-narrow" : "rail-right-sider"}
      style={{ background: t.colorBgLayout, borderLeft: `1px solid ${t.colorBorder}` }}
    >
      <div className="rail-right">
        <div className="rail-right-views" hidden={collapsed}>
          {views.map((v) => (
            <div key={v.key} className="rail-right-view" hidden={v.key !== shown}>
              {v.node}
            </div>
          ))}
        </div>
        <nav className="rail-strip" aria-label="Side panel">
          {views.map((v) => {
            const active = !collapsed && v.key === shown;
            const dot = v.key === "activity" && activityDot;
            return (
              <Tooltip key={v.key} title={v.label} placement="left">
                <Button
                  type="text"
                  className={active ? "rail-strip-button rail-strip-active" : "rail-strip-button"}
                  aria-label={dot ? `${v.label}, a turn is running` : v.label}
                  aria-pressed={active}
                  onClick={() => onSelectView(v.key)}
                  icon={
                    <Badge dot={dot} offset={[2, 0]}>
                      <span className="rail-strip-icon">{v.icon}</span>
                    </Badge>
                  }
                />
              </Tooltip>
            );
          })}
        </nav>
      </div>
    </Sider>
  );
}
