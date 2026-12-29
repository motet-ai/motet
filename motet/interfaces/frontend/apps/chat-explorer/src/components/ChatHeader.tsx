/**
 * Motet - Chat Explorer - Chat Header
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     Top application header bar providing authentication controls and settings.
 *
 *     Features:
 *     - SSO Login button (when not authenticated)
 *     - Scope switcher (ScopeSwitcher) beside the logo: the organization and,
 *       with more than one active project, the project ("Acme › Default");
 *       its menu switches project in place or reloads the tab in another
 *       organization. Plain text with nothing to switch.
 *     - User menu (JWT): Person icon + display name (the organization is
 *       the scope switcher's); dropdown with signed-in identity, Lockbox,
 *       Manage (the organization's admins), Motet Settings, Auth Settings, Logout.
 *     - Service Account / API Key menu: Motet Settings, Auth Settings, and Logout (clears SA/API key).
 *     - Unauthenticated: Motet Settings + Auth Settings icon buttons.
 *     - Devices (``devices``, signed in): the device indicator the app
 *       passes in (DeviceStatus), which shows whether one of the person's
 *       own devices is connected and how to connect one.
 *     - Support button (signed in, a conversation open): opens Send to
 *       support, to share turns of this conversation with the
 *       organization's admins.
 *     - Theme: Moon/sun icon button for one-click dark/light toggle (same pattern as manage app).
 *     - Agent Select in the header. An agent shows by its display name; its
 *       id (core.default) is the hover title, matches a search, and joins the
 *       name only when two listed agents share it. With no agent chosen it
 *       names the default agent, core.default ("Motet Agent"). Which
 *       surface's chats the list shows is the conversation list's choice.
 *     - Width is CSS (App.css): below 1280 px the user label
 *       (``header-label``) gives way to its icon and the selects narrow; below 1024 px the logo
 *       (``header-logo``) goes too, so the account menu stays on screen.
 *       A narrow window (``narrow``) only tightens the padding and spacing.
 *       Support is an icon always.
 *     - Settings popup: Watch events, Show errors, Show other channels (the
 *       conversation list's "Chats from" choice), cost display toggles.
 *     - Lockbox (signed-in menu): opens the right rail on the Lockbox
 *       view, the accounts and tokens agents use for the person. Files
 *       and Memory are views of the
 *       right rail too, not header buttons.
 *
 * Dependencies:
 *     - Ant Design: Button, Dropdown, Flex, Layout, Modal, Select, Space, Switch, Tooltip, Typography
 *     - @ant-design/icons: ControlOutlined, CustomerServiceOutlined, LockOutlined, LogoutOutlined, MoonOutlined, SettingOutlined, SlidersOutlined, SunOutlined, UserOutlined
 *     - @motet/ui-common: AuthState, identity labels, the person's organizations
 *     - ./ScopeSwitcher: organization and project
 *     - ../utils/costDisplay: CostDisplayPrefs, cost toggles
 *
 * Usage:
 *     <ChatHeader
 *       auth={auth}
 *       userDisplayName={userDisplayName}
 *       // ... other props
 *     />
 *
 * Notes:
 *     - Chat model, thinking, and reasoning effort are chosen below the composer.
 *     - Every icon control has an accessible name; the account button's name
 *       starts with the visible identity ("Acme User · Acme, account menu").
 */
import { useMemo, useState, type ReactNode } from "react";
import { Button, Dropdown, Flex, Layout, Modal, Select, Space, Switch, Tooltip, Typography } from "antd";
import { ControlOutlined, CustomerServiceOutlined, LockOutlined, LogoutOutlined, MoonOutlined, SettingOutlined, SlidersOutlined, SunOutlined, UserOutlined } from "@ant-design/icons";
import {
  formatSignedInAs,
  formatUserIdentity,
  useOwnOrganizations,
  type AuthState,
  type ProjectOption,
} from "@motet/ui-common";
import { COST_DISPLAY_TOGGLES, type CostDisplayPrefs } from "../utils/costDisplay";
import { ScopeSwitcher } from "./ScopeSwitcher";

const { Header } = Layout;

// The agent a turn runs with when none is chosen.
const DEFAULT_AGENT_ID = "core.default";
const { Text } = Typography;

type AgentInfo = {
  qualified_id: string;
  display_name?: string;
  selectable?: boolean;
};

/** An agent select option; ``title`` is the agent's qualified id. */
type AgentOption = { value: string; label: string; title: string };

function agentOptionMatches(input: string, option?: AgentOption): boolean {
  const q = input.trim().toLowerCase();
  if (!q || !option) return true;
  return option.label.toLowerCase().includes(q) || option.value.toLowerCase().includes(q);
}

/**
 * Props for the ChatHeader component.
 */
interface ChatHeaderProps {
  /** Ant Design theme token for consistent styling */
  token: any;
  /** Current authentication state */
  auth: AuthState;
  /** User's display name from identity endpoint (null if not fetched) */
  userDisplayName: string | null;
  /** Organization display name from identity (null if not fetched) */
  userOrganizationName?: string | null;
  /** Tenant id from identity (null if not fetched) */
  userTenantId?: string | null;
  /** Callback to log out (clears JWT / IdP session) */
  onLogout: () => void;
  /** Callback to clear service account token and/or API key */
  onClearNonJwtAuth: () => void;
  /** Callback to open auth settings modal */
  onOpenAuthModal: () => void;
  /** Whether dark mode is enabled */
  darkMode: boolean;
  /** Callback to toggle dark mode */
  setDarkMode: (checked: boolean) => void;
  /** Whether event bus watching is enabled */
  watchEvents: boolean;
  /** Callback to toggle event watching */
  setWatchEvents: (checked: boolean) => void;
  /** Whether error panel is visible */
  showErrors: boolean;
  /** Callback to toggle error visibility */
  setShowErrors: (checked: boolean) => void;
  /** Whether the conversation list offers chats from other channels (surfaces) */
  showSurfaces: boolean;
  /** Callback to toggle the conversation list's surface choice */
  setShowSurfaces: (checked: boolean) => void;
  /** Which priced cost lines to show */
  costDisplay: CostDisplayPrefs;
  /** Replace cost-display prefs */
  onCostDisplayChange: (next: CostDisplayPrefs) => void;

  /** The organization's active projects for the scope switcher; it offers a project only with two or more. */
  projects: ProjectOption[];
  /** Project the requests work in */
  selectedProjectId: string;
  /** Callback when user selects a project */
  onSelectProjectId: (projectId: string) => void;
  /** Called when the scope switcher opens (re-reads the project list) */
  onOpenScopeSwitcher?: () => void;
  /** Available agents from `/api/v1/agents` */
  availableAgents: AgentInfo[];
  /** Selected qualified agent ID (empty = backend default) */
  selectedAgentId: string;
  /** Callback when user selects an agent */
  onSelectAgentId: (agentId: string) => void;
  /** Opens the rail's Lockbox view; omitted, the menu item is hidden (signed out). */
  onOpenLockbox?: () => void;
  /** Manage for the tab's organization, for an admin of it; the menu has no item without it. */
  manageHref?: string | null;
  /** Opens Send to support; omitted, the Support button is hidden (signed out or no conversation). */
  onOpenSupport?: () => void;
  /** The device indicator (DeviceStatus), shown to a signed-in person. */
  devices?: ReactNode;
  /** A narrow window: tighter padding and spacing (labels and logo go by CSS) */
  narrow?: boolean;
}

function SettingsSwitch({
  label,
  checked,
  onChange,
}: {
  label: string;
  checked: boolean;
  onChange: (checked: boolean) => void;
}) {
  return (
    <Flex justify="space-between" align="center">
      <Text>{label}</Text>
      <Switch aria-label={label} checked={checked} onChange={onChange} />
    </Flex>
  );
}

export function ChatHeader({
  token,
  auth,
  userDisplayName,
  userOrganizationName,
  userTenantId,
  onLogout,
  onClearNonJwtAuth,
  onOpenAuthModal,
  darkMode,
  setDarkMode,
  watchEvents,
  setWatchEvents,
  showErrors,
  setShowErrors,
  showSurfaces,
  setShowSurfaces,
  costDisplay,
  onCostDisplayChange,
  projects,
  selectedProjectId,
  onSelectProjectId,
  onOpenScopeSwitcher,
  onOpenLockbox,
  manageHref,
  onOpenSupport,
  devices,
  availableAgents,
  selectedAgentId,
  onSelectAgentId,
  narrow = false,
}: ChatHeaderProps) {
  // An agent shows by its display name; its id is the hover title, matches a search, and
  // joins the name only when another listed agent has the same name.
  const agentOptions = useMemo(() => {
    const current = String(selectedAgentId || "").trim();
    const listed = (availableAgents || []).filter((a) => a.selectable !== false || a.qualified_id === current);
    const nameCounts = new Map<string, number>();
    for (const a of listed) {
      const name = String(a.display_name || "").trim();
      if (name) nameCounts.set(name, (nameCounts.get(name) ?? 0) + 1);
    }
    const options: AgentOption[] = listed.map((a) => {
      const id = String(a.qualified_id || "");
      const name = String(a.display_name || "").trim();
      return {
        value: id,
        label: !name ? id : (nameCounts.get(name) ?? 0) > 1 ? `${name} (${id})` : name,
        title: id,
      };
    });
    if (current && !options.some((o) => o.value === current)) {
      options.unshift({ value: current, label: `${current} (current)`, title: current });
    }
    return options;
  }, [availableAgents, selectedAgentId]);

  const [settingsOpen, setSettingsOpen] = useState(false);

  const hasJwt = !!(auth.jwt && auth.jwt.trim());
  const hasServiceAccount = !!(auth.serviceAccountToken && auth.serviceAccountToken.trim());
  const hasApiKey = !!(auth.apiKey && auth.apiKey.trim());
  const hasNonJwtAuth = hasServiceAccount || hasApiKey;

  const settingsMenuItems = [
    {
      key: "settings",
      icon: <SlidersOutlined />,
      label: "Motet Settings",
      onClick: () => setSettingsOpen(true),
    },
    {
      key: "auth",
      icon: <SettingOutlined />,
      label: "Auth Settings",
      onClick: onOpenAuthModal,
    },
  ];

  const organizations = useOwnOrganizations(auth.jwt);
  const userMenuItems = [
    {
      key: "identity",
      disabled: true,
      label: formatSignedInAs(userDisplayName, userOrganizationName, userTenantId),
    },
    { type: "divider" as const },
    ...(onOpenLockbox
      ? [{ key: "lockbox", icon: <LockOutlined />, label: "Lockbox", onClick: onOpenLockbox }]
      : []),
    ...(manageHref
      ? [{ key: "manage", icon: <ControlOutlined />, label: <a href={manageHref}>Manage</a> }]
      : []),
    ...settingsMenuItems,
    { type: "divider" as const },
    {
      key: "logout",
      icon: <LogoutOutlined />,
      label: "Logout",
      danger: true,
      onClick: onLogout,
    },
  ];

  const nonJwtMenuItems = [
    ...settingsMenuItems,
    { type: "divider" as const },
    {
      key: "logout",
      icon: <LogoutOutlined />,
      label: "Logout",
      danger: true,
      onClick: onClearNonJwtAuth,
    },
  ];

  const nonJwtAuthLabel = hasServiceAccount ? "Service Account" : "API Key";
  const identity = formatUserIdentity(userDisplayName, userOrganizationName, userTenantId);
  const identityText = identity.organization ? `${identity.name} · ${identity.organization}` : identity.name;

  return (
    <Header
      className="app-header"
      style={{
        background: token.colorBgContainer,
        borderBottom: `1px solid ${token.colorBorder}`,
        padding: narrow ? "0 8px" : "0 24px",
        height: 56,
        lineHeight: "56px",
      }}
    >
      <Flex justify="space-between" align="center" style={{ height: "100%" }}>
        <Flex align="center" gap={narrow ? 4 : 16} style={{ minWidth: 0 }}>
          <img
            src={`${import.meta.env.BASE_URL}images/Motet Identity Row - ${darkMode ? "KO" : "Black"}.svg`}
            alt="Motet"
            className="header-logo"
            style={{ height: 24 }}
          />
          <ScopeSwitcher
            organizationId={userTenantId}
            organizationName={userOrganizationName}
            organizations={organizations}
            projects={projects}
            selectedProjectId={selectedProjectId}
            onSelectProject={onSelectProjectId}
            onOpen={onOpenScopeSwitcher}
          />
        </Flex>
        <Space size={narrow ? 2 : "middle"} align="center">
          <Flex align="center" gap={8} className="header-scope-selects" style={{ height: 32 }}>
            <Select
              size="small"
              className="header-scope-select header-agent-select muted-until-hover-select"
              aria-label="Agent"
              placeholder="Agent"
              allowClear={Boolean(selectedAgentId) && selectedAgentId !== DEFAULT_AGENT_ID}
              showSearch
              filterOption={(input, option) => agentOptionMatches(input, option as AgentOption | undefined)}
              popupMatchSelectWidth={false}
              getPopupContainer={() => document.body}
              // No choice is the default agent: name it rather than show a placeholder.
              value={selectedAgentId || (agentOptions.some((o) => o.value === DEFAULT_AGENT_ID) ? DEFAULT_AGENT_ID : undefined)}
              options={agentOptions}
              onChange={(v) => onSelectAgentId(String(v || ""))}
            />
          </Flex>
          {devices ?? null}
          {onOpenSupport ? (
            <Tooltip title="Send to support: share this conversation with your organization's admins">
              <Button type="text" icon={<CustomerServiceOutlined />} onClick={onOpenSupport} aria-label="Send to support" />
            </Tooltip>
          ) : null}
          <Tooltip title={darkMode ? "Switch to light mode" : "Switch to dark mode"}>
            <Button
              type="text"
              aria-label={darkMode ? "Switch to light mode" : "Switch to dark mode"}
              icon={darkMode ? <SunOutlined /> : <MoonOutlined />}
              onClick={() => setDarkMode(!darkMode)}
            />
          </Tooltip>
          {hasJwt && (
            <Dropdown menu={{ items: userMenuItems }} trigger={["click"]}>
              <Button
                type="text"
                aria-label={`${identityText}, account menu`}
                aria-haspopup="menu"
                icon={<UserOutlined />}
              >
                <span className="header-label">{identity.name}</span>
              </Button>
            </Dropdown>
          )}
          {!hasJwt && hasNonJwtAuth && (
            <Dropdown menu={{ items: nonJwtMenuItems }} trigger={["click"]}>
              <Button
                type="text"
                aria-label={`${nonJwtAuthLabel}, account menu`}
                aria-haspopup="menu"
                icon={<UserOutlined />}
              >
                {nonJwtAuthLabel}
              </Button>
            </Dropdown>
          )}
          {!hasJwt && !hasNonJwtAuth && (
            <>
              <Tooltip title="Motet Settings">
                <Button type="text" aria-label="Motet Settings" icon={<SlidersOutlined />} onClick={() => setSettingsOpen(true)} />
              </Tooltip>
              <Tooltip title="Auth Settings">
                <Button type="text" aria-label="Auth Settings" icon={<SettingOutlined />} onClick={onOpenAuthModal} />
              </Tooltip>
            </>
          )}
          <Modal
            title="Motet Settings"
            open={settingsOpen}
            onCancel={() => setSettingsOpen(false)}
            footer={null}
            width={360}
            styles={{ body: { paddingTop: 8 } }}
          >
            <Space orientation="vertical" style={{ width: "100%" }} size="middle">
              <SettingsSwitch label="Watch events" checked={watchEvents} onChange={setWatchEvents} />
              <SettingsSwitch label="Show errors" checked={showErrors} onChange={setShowErrors} />
              <SettingsSwitch label="Show other channels" checked={showSurfaces} onChange={setShowSurfaces} />
              {COST_DISPLAY_TOGGLES.map(({ key, label }) => (
                <SettingsSwitch
                  key={key}
                  label={label}
                  checked={costDisplay[key]}
                  onChange={(checked) => onCostDisplayChange({ ...costDisplay, [key]: checked })}
                />
              ))}
            </Space>
          </Modal>
        </Space>
      </Flex>
    </Header>
  );
}

