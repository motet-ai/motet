/**
 * Motet - Admin Dashboard - Left Sidebar Navigation
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     Collapsible left sidebar using Ant Design Layout.Sider. The menu is
 *     built from the navigation model (./navModel.ts): one item per entry
 *     by what an admin does (Home, Activity, Oversight, Privacy, Agents,
 *     Automations, Tools and skills, Data, Credentials, Cost,
 *     Organization), then the Platform operator group for the platform
 *     role. An entry's pages are tabs above the page (./EntryTabs.tsx). An approver or reviewer who is not an admin sees only
 *     their pages. The Motet product version sits in the chrome row to the
 *     left of the collapse control.
 *
 * Notes:
 *     Light mode uses a stronger hairline on the sider edge so the nav
 *     boundary remains visible against the shared layout background.
 *     Version comes from GET /api/v1/developer-docs (same product version
 *     as the documentation rail). Hidden when the sider is collapsed;
 *     when expanded it sits in the chrome row left of the collapse button.
 *     A menu click keeps the shell's scope (the URL's tenant / project);
 *     an entry stays selected on every tab and detail route under it.
 */
import { useMemo } from "react";
import { Button, Layout, Menu, Tooltip } from "antd";
import type { MenuProps } from "antd";
import {
  MenuUnfoldOutlined,
  MenuFoldOutlined,
  HomeOutlined,
  HistoryOutlined,
  SafetyOutlined,
  SafetyCertificateOutlined,
  RobotOutlined,
  ClockCircleOutlined,
  ToolOutlined,
  DatabaseOutlined,
  LockOutlined,
  DollarOutlined,
  BankOutlined,
  DeploymentUnitOutlined,
  GlobalOutlined,
} from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import { useTheme } from "../context/ThemeContext";
import { NO_READER, entryItemLabel, entryKeyOf, visibleEntry, visibleNav, type ManageReader, type NavIcon } from "./navModel";

const ICONS: Record<NavIcon, React.ReactNode> = {
  home: <HomeOutlined />,
  activity: <HistoryOutlined />,
  oversight: <SafetyOutlined />,
  privacy: <SafetyCertificateOutlined />,
  agents: <RobotOutlined />,
  automations: <ClockCircleOutlined />,
  tools: <ToolOutlined />,
  data: <DatabaseOutlined />,
  credentials: <LockOutlined />,
  cost: <DollarOutlined />,
  organization: <BankOutlined />,
  infrastructure: <DeploymentUnitOutlined />,
  organizations: <GlobalOutlined />,
};

async function fetchMotetVersion(): Promise<string> {
  const response = await fetch("/api/v1/developer-docs");
  if (!response.ok) throw new Error(response.statusText);
  const data = await response.json();
  return typeof data.version === "string" ? data.version : "";
}

const { Sider } = Layout;

function menuItems(reader: ManageReader): MenuProps["items"] {
  return visibleNav(reader).map((group) => ({
    type: "group" as const,
    key: `group:${group.key}`,
    label: group.label ?? undefined,
    children: group.entries.map((entry) => ({ key: entry.path, icon: ICONS[entry.icon], label: entryItemLabel(entry) })),
  }));
}

interface LeftSidebarProps {
  token: any;
  collapsed: boolean;
  setCollapsed: (collapsed: boolean) => void;
  currentPath: string;
  onNavigate: (path: string) => void;
  reader?: ManageReader;
}

export function LeftSidebar({
  token,
  collapsed,
  setCollapsed,
  currentPath,
  onNavigate,
  reader = NO_READER,
}: LeftSidebarProps) {
  const darkMode = useTheme();
  const { data: version } = useQuery({
    queryKey: ["motet-version"],
    queryFn: fetchMotetVersion,
    staleTime: 5 * 60 * 1000,
  });
  const items = useMemo(() => menuItems(reader), [reader]);
  // An entry's item selects for every tab and detail route under it.
  const currentEntry = entryKeyOf(currentPath);
  const selectedKey = currentEntry ? visibleEntry(reader, currentEntry)?.path : undefined;

  const collapseButton = (
    <Button
      type="text"
      className="sider-collapse-btn"
      icon={collapsed ? <MenuUnfoldOutlined /> : <MenuFoldOutlined />}
      onClick={() => setCollapsed(!collapsed)}
      aria-label={collapsed ? "Expand navigation" : "Collapse navigation"}
    />
  );

  return (
    <Sider
      className={`app-sider${darkMode ? " app-sider--dark" : " app-sider--light"}`}
      width={228}
      collapsedWidth={64}
      collapsible
      collapsed={collapsed}
      onCollapse={setCollapsed}
      trigger={null}
      style={{
        background: token.colorBgLayout,
      }}
    >
      <div className={`sider-chrome${collapsed ? " sider-chrome--collapsed" : ""}`}>
        {!collapsed && version ? (
          <span
            className="sider-version"
            title={`Motet ${version}`}
            style={{
              fontSize: 12,
              fontWeight: 500,
              fontVariantNumeric: "tabular-nums",
              lineHeight: 1.2,
              color: token.colorTextSecondary,
            }}
          >
            {`version ${version}`}
          </span>
        ) : null}
        {collapsed ? (
          <Tooltip title="Expand navigation" placement="right">
            {collapseButton}
          </Tooltip>
        ) : (
          collapseButton
        )}
      </div>

      <Menu
        mode="inline"
        selectedKeys={selectedKey ? [selectedKey] : []}
        items={items}
        onClick={({ key }) => onNavigate(key)}
        inlineCollapsed={collapsed}
        className="app-sider-menu"
        style={{
          border: "none",
          background: "transparent",
        }}
      />
    </Sider>
  );
}
