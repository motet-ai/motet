/**
 * Motet - Admin Dashboard - Header Bar
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     Header using Ant Design Layout.Header with Motet mark, Administration
 *     label, the role-shaped organization / project controls
 *     (ScopeSelector), theme toggle, a help menu (API reference and
 *     Documentation) and the user menu. The user control shows display
 *     name plus organization, and its menu links to Chat Explorer in the
 *     tab's organization. Someone without an administrator role (an
 *     approver or reviewer) gets no organization or project control.
 */
import { Layout, Space, Button, Dropdown, Flex, Typography } from "antd";
import {
  UserOutlined,
  SettingOutlined,
  LogoutOutlined,
  SunOutlined,
  MoonOutlined,
  QuestionCircleOutlined,
  ApiOutlined,
  BookOutlined,
  MessageOutlined,
} from "@ant-design/icons";
import {
  formatSignedInAs,
  organizationBasePath,
  organizationMenuItems,
  UserIdentityLabel,
  type Authority,
  type OwnOrganization,
} from "@motet/ui-common";
import { ScopeSelector } from "../components/ScopeSelector";
import type { Scope } from "../hooks/useScope";

const { Header } = Layout;
const { Text } = Typography;

interface HeaderBarProps {
  token: any;
  scope: Scope;
  onScopeChange: (scope: Partial<Scope>) => void;
  authority: Authority;
  isAuthenticated: boolean;
  userDisplayName: string | null;
  userOrganizationName?: string | null;
  userTenantId?: string | null;
  /** The person's organizations; with more than one the account menu can switch the tab's. */
  organizations?: OwnOrganization[];
  isDarkMode: boolean;
  onToggleDarkMode: () => void;
  onOpenAuthModal: () => void;
  onLogout: () => void;
  /** Opens an in-app page (the help menu's), keeping the scope. */
  onOpenPage: (path: string) => void;
}

export function HeaderBar({
  token,
  scope,
  onScopeChange,
  authority,
  isAuthenticated,
  userDisplayName,
  userOrganizationName,
  userTenantId,
  organizations = [],
  isDarkMode,
  onToggleDarkMode,
  onOpenAuthModal,
  onLogout,
  onOpenPage,
}: HeaderBarProps) {
  const helpMenuItems = [
    { key: "/api-docs", icon: <ApiOutlined />, label: "API reference" },
    { key: "/developer-docs", icon: <BookOutlined />, label: "Documentation" },
  ];
  const userMenuItems = [
    {
      key: "identity",
      disabled: true,
      label: formatSignedInAs(userDisplayName, userOrganizationName, userTenantId),
    },
    { type: "divider" as const },
    ...organizationMenuItems(organizations, userTenantId),
    {
      key: "chat",
      icon: <MessageOutlined />,
      label: <a href={organizationBasePath("/chat", userTenantId || "")}>Chat</a>,
    },
    {
      key: "settings",
      icon: <SettingOutlined />,
      label: "Auth Settings",
      onClick: onOpenAuthModal,
    },
    { type: "divider" as const },
    {
      key: "logout",
      icon: <LogoutOutlined />,
      label: "Logout",
      danger: true,
      onClick: onLogout,
    },
  ];

  return (
    <Header
      className="app-header"
      style={{
        background: token.colorBgContainer,
        borderBottom: `1px solid ${token.colorBorderSecondary}`,
        boxShadow: isDarkMode
          ? "0 1px 0 rgba(255, 255, 255, 0.03)"
          : "0 1px 0 rgba(15, 18, 21, 0.04)",
        padding: "0 24px",
        height: 56,
        lineHeight: "56px",
      }}
    >
      <Flex justify="space-between" align="center" style={{ height: "100%" }}>
        <Space size="large" align="center">
          <Flex align="center" gap={12} className="app-brand">
            <img
              src={`${import.meta.env.BASE_URL}images/Motet Identity Row - ${isDarkMode ? "KO" : "Black"}.svg`}
              alt="Motet"
              style={{ height: 22, display: "block" }}
            />
            <Text
              className="app-brand-label"
              style={{
                color: token.colorTextSecondary,
                fontSize: 13,
                fontWeight: 500,
                letterSpacing: "0.04em",
                textTransform: "uppercase",
                lineHeight: 1,
                borderLeft: `1px solid ${token.colorBorder}`,
                paddingLeft: 12,
              }}
            >
              Administration
            </Text>
          </Flex>
          <ScopeSelector
            scope={scope}
            onChange={onScopeChange}
            authority={authority}
            organizationName={userOrganizationName}
            organizationId={userTenantId}
            enabled={isAuthenticated}
          />
        </Space>

        <Space size="middle">
          <Button
            type="text"
            icon={isDarkMode ? <SunOutlined /> : <MoonOutlined />}
            onClick={onToggleDarkMode}
            aria-label={isDarkMode ? "Switch to light mode" : "Switch to dark mode"}
          />
          <Dropdown menu={{ items: helpMenuItems, onClick: ({ key }) => onOpenPage(key) }} trigger={["click"]}>
            <Button type="text" icon={<QuestionCircleOutlined />} aria-label="Help">
              Help
            </Button>
          </Dropdown>
          <Dropdown menu={{ items: userMenuItems }} trigger={["click"]}>
            <Button type="text" icon={<UserOutlined />}>
              <UserIdentityLabel
                displayName={userDisplayName}
                organizationName={userOrganizationName}
                tenantId={userTenantId}
              />
            </Button>
          </Dropdown>
        </Space>
      </Flex>
    </Header>
  );
}
