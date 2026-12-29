/**
 * Motet - Admin Dashboard - Main App
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     Main application component using Ant Design Layout system:
 *     - Header: Title, organization / project controls, help menu (API,
 *       Documentation), user menu
 *     - Left Sider: Navigation menu by job (collapsible; ./layout/navModel.ts)
 *     - Content: Active page (SPA routing via React Router)
 *     - Right Sider: AI assistant chat (collapsible), for the platform role
 *
 *     Theme: Motet-adjacent ops shell (steel blue accent, elevated surfaces).
 *     Pages render directly in the main content area (no outer Card).
 *     The API docs route is full-bleed so ReDoc fills the pane.
 *     ``/`` lands on Home for an organization's admin, Seats for the
 *     platform role, Approvals for an approver and Agent actions for a
 *     reviewer who is not an admin; /workers goes to Seats.
 *     API and Documentation collapse the left nav so the page gets the width.
 *     Below 992 px the left nav starts folded to its icons and folds again
 *     after a menu click, so it never covers the page.
 *
 *     State Persistence:
 *     - Theme (dark/light mode) is persisted to localStorage; defaults to dark when unset
 *     - Scope (organization/project filters) is held by the shell and mirrored
 *       in URL query params; a menu click or a link that drops them keeps it
 *     - Sidebar collapsed state is NOT persisted (resets on reload)
 *
 * Dependencies:
 *     - React: UI framework
 *     - React Router: Client-side SPA routing
 *     - Ant Design: Layout, ConfigProvider
 *     - @motet/ui-common: useAuth, AuthModal, SignedOutPage
 *
 * Notes:
 *     Logout snapshots tokens, marks the tab signed out, clears the local
 *     session immediately (this app's tokens and the
 *     assistant conversation id; unmounting the shell for SignedOutPage), then
 *     revokes the server refresh token and redirects to the IdP. Do not
 *     await those network calls before clearing or Logout looks dead.
 *     Catalog routes wait until identity has applied the organization
 *     scope (the principal's tenant; the project filter starts at "All
 *     projects") so the first query key is the scoped one. JWT rotation
 *     does not refetch identity or rebuild the ConfigProvider theme. A
 *     failed identity read shows its error with Retry, not empty pages.
 *     Page gates read what /api/v1/identity/me says the principal may do
 *     (platform admin, tenant admin) and, for anyone else, the person's own
 *     approver and reviewer grants (/api/v1/identity/grants). An approver or
 *     reviewer gets their inbox and what they review, and a route outside
 *     those says so; someone with none of these gets only the header and
 *     NotAdministratorPage. Roles it holds that have no effect
 *     here are shown in a warning above the page. Organizations, Seats and
 *     Task Flow need the platform role, as their APIs do; Organization
 *     settings and People, Privacy, Vault, Memory, Artifacts, Conversations, Cases, Support,
 *     Tool policy and Checks the organization's admin; Approvals lists what the caller decides;
 *     Agent actions lists the action record entries the caller may see (its
 *     settings and reviewers for the organization's admin);
 *     Audit and Cost get the authority to choose their links.
 *     The shell opens the tab's one records feed (``RecordsFeedProvider``:
 *     ``/api/v1/events?event_kinds=records.changed`` for the chosen
 *     organization) and pages refetch on it; a platform admin on "All
 *     organizations" has no feed and the pages keep their own polls.
 */
import { useState, useEffect, useMemo, useRef } from "react";
import { Routes, Route, Navigate, Link, useLocation, useNavigate } from "react-router-dom";
import { Alert, Button, ConfigProvider, Grid, Layout, Modal, Result, Spin, theme } from "antd";
import { AntdAppProvider } from "./antdApp";
import {
  useAuth,
  AuthModal,
  SignedOutPage,
  NotInOrganizationPage,
  usePathOrganization,
  RequireAuthority,
  authorityFromIdentity,
  NO_AUTHORITY,
  type Authority,
  type IgnoredRole,
  markSignedOut,
  clearSignedOutFlag,
  wasSignedOut,
  signedOutReason,
  useIdleSignOut,
  appLogoutRedirectUri,
  finishRemoteLogout,
  readSsoTokens,
  SSO_TOKEN_PREFIX,
  useOwnOrganizations,
  RecordsFeedProvider,
  authIdentityKey,
} from "@motet/ui-common";
import { HeaderBar } from "./layout/HeaderBar";
import { LeftSidebar } from "./layout/LeftSidebar";
import { EntryLanding, EntryTabs, MovedOrMissing, OversightLanding } from "./layout/EntryTabs";
import { ADMIN_CONVERSATION_STORAGE_KEY, RightSidebar } from "./layout/RightSidebar";
import { getAuthHeaders, MANAGE_STORAGE_PREFIX, readHttpError, setLiveAuth } from "./api/http";
import { useScope, type Scope } from "./hooks/useScope";
import { withScopeParams } from "./components/scopeRules";
import { fetchOwnGrants } from "./api/oversight";
import {
  NO_READER,
  entersManage,
  landingPath,
  manageReader,
  opensPage,
  type ManageReader,
} from "./layout/navModel";
import { NotAdministratorPage } from "./components/NotAdministratorPage";
import { ThemeProvider } from "./context/ThemeContext";
import "./App.css";

// Page imports
import { HomePage } from "./pages/HomePage";
import { BudgetsPage } from "./pages/BudgetsPage";
import { ProjectDetailPage } from "./pages/ProjectDetailPage";
import { MCPServersPage } from "./pages/MCPServersPage";
import { WorkspacesPage } from "./pages/WorkspacesPage";
import { SeatsPage } from "./pages/SeatsPage";
import { HostsPage } from "./pages/HostsPage";
import { SnapshotsPage } from "./pages/SnapshotsPage";
import { TasksPage } from "./pages/TasksPage";
import { SchedulesPage } from "./pages/SchedulesPage";
import { MemoryPage } from "./pages/MemoryPage";
import { VaultPage } from "./pages/VaultPage";
import { WorkflowsPage } from "./pages/WorkflowsPage";
import { BundlesPage } from "./pages/BundlesPage";
import { CommandsPage } from "./pages/CommandsPage";
import { ToolsPage } from "./pages/ToolsPage";
import { SkillsPage } from "./pages/SkillsPage";
import { AgentsPage } from "./pages/AgentsPage";
import { DevicesPage } from "./pages/DevicesPage";
import { SurfacesPage } from "./pages/SurfacesPage";
import { ArtifactsPage } from "./pages/ArtifactsPage";
import { ModelsPage } from "./pages/ModelsPage";
import { CostPage } from "./pages/CostPage";
import { ComputeTimePage } from "./pages/ComputeTimePage";
import { ModelCallsPage } from "./pages/ModelCallsPage";
import { AuditPage } from "./pages/AuditPage";
import { CasesPage } from "./pages/CasesPage";
import { SupportPage } from "./pages/SupportPage";
import { ToolPolicyPage } from "./pages/ToolPolicyPage";
import { ApprovalsPage } from "./pages/ApprovalsPage";
import { ActionRecordPage } from "./pages/ActionRecordPage";
import { ChecksPage } from "./pages/ChecksPage";
import { LogsPage } from "./pages/LogsPage";
import { HandlersPage } from "./pages/HandlersPage";
import { OrganizationsPage } from "./pages/OrganizationsPage";
import { OrganizationSettingsPage } from "./pages/OrganizationSettingsPage";
import { PeoplePage } from "./pages/PeoplePage";
import { IdentityProvidersPage } from "./pages/IdentityProvidersPage";
import { ServicesPage } from "./pages/ServicesPage";
import { PrivacyPage } from "./pages/PrivacyPage";
import { ConversationsPage } from "./pages/ConversationsPage";
import { ApiDocsPage } from "./pages/ApiDocsPage";
import { DeveloperDocsPage } from "./pages/DeveloperDocsPage";
import { TaskFlowPage } from "./pages/TaskFlowPage";

const { useToken } = theme;

// Storage key prefix for this app (prevents collision with chat-x)
const STORAGE_PREFIX = MANAGE_STORAGE_PREFIX;
// A signed-in person with no input in any Motet tab for this long is signed out, warned this long before.
const IDLE_SIGN_OUT_MS = 15 * 60_000;
const IDLE_WARNING_MS = 60_000;

interface CurrentPrincipalScope {
  id?: string | null;
  tenant_id?: string | null;
  project_id?: string | null;
  roles?: string[];
  is_platform_admin?: boolean;
  is_tenant_admin?: boolean;
  ignored_roles?: IgnoredRole[];
}



/**
 * Inner component that consumes Ant Design theme tokens.
 * Must be rendered inside ConfigProvider to access the design token context.
 * Receives darkMode/setDarkMode from parent to keep theme state synchronized.
 */
function AppContent({ 
  darkMode, 
  setDarkMode 
}: { 
  darkMode: boolean; 
  setDarkMode: (value: boolean) => void;
}) {
  const { token } = useToken();
  const location = useLocation();
  const navigate = useNavigate();

  // ─────────────────────────────────────────────────────────────────────────────
  // AUTHENTICATION: JWT, SSO, API key management
  // ─────────────────────────────────────────────────────────────────────────────
  const {
    auth,
    setAuth,
    userDisplayName,
    userOrganizationName,
    userTenantId,
    setUserDisplayName,
    showAuthModal,
    setShowAuthModal,
    handleSsoLogin,
    isAuthenticated,
    sessionExpired,
    logout,
    buildHeaders,
  } = useAuth({
    storageKey: `${STORAGE_PREFIX}_auth`,
    tokenStoragePrefix: SSO_TOKEN_PREFIX,
    ssoRedirectUri: "/manage",
  });
  const organizations = useOwnOrganizations(auth.jwt);
  const pathOrganization = usePathOrganization(auth.jwt);

  // ─────────────────────────────────────────────────────────────────────────────
  // SCOPE: Organization/project filtering (persisted to URL params)
  // ─────────────────────────────────────────────────────────────────────────────
  const { scope, setScope } = useScope();
  const [authority, setAuthority] = useState<Authority>(NO_AUTHORITY);
  const [reader, setReader] = useState<ManageReader>(NO_READER);
  const [identityState, setIdentityState] = useState<"loading" | "ready" | "failed">("loading");
  const [identityError, setIdentityError] = useState<string | null>(null);
  const [identityAttempt, setIdentityAttempt] = useState(0);
  const identityAppliedRef = useRef(false);
  const pendingIdentityScopeRef = useRef<Scope | null>(null);
  const [catalogReady, setCatalogReady] = useState(() => !isAuthenticated);
  const [signedOut, setSignedOut] = useState(() => wasSignedOut(STORAGE_PREFIX));
  const [signedOutIdle, setSignedOutIdle] = useState(() => signedOutReason(STORAGE_PREFIX) === "idle");

  setLiveAuth(auth);

  useEffect(() => {
    if (!isAuthenticated) return;
    clearSignedOutFlag(STORAGE_PREFIX);
    setSignedOut(false);
    setSignedOutIdle(false);
  }, [isAuthenticated]);

  // Apply identity scope once per login, then show catalog routes. Do not
  // depend on JWT string or current scope — rotation and "All organizations"
  // must not rewrite the URL or remount pages.
  useEffect(() => {
    if (!isAuthenticated) {
      identityAppliedRef.current = false;
      pendingIdentityScopeRef.current = null;
      setCatalogReady(false);
      setAuthority(NO_AUTHORITY);
      setReader(NO_READER);
      setIdentityState("loading");
      return;
    }
    if (identityAppliedRef.current) {
      setCatalogReady(true);
      return;
    }

    let cancelled = false;
    (async () => {
      let waitingForUrlScope = false;
      try {
        // The grants open Manage to an approver or reviewer; read beside identity, used only for a non-admin.
        const grantsRead = fetchOwnGrants().then(
          (grants) => ({ grants, error: null as unknown }),
          (error: unknown) => ({ grants: [] as { kind: string }[], error }),
        );
        const response = await fetch("/api/v1/identity/me", { headers: getAuthHeaders() });
        if (!response.ok) {
          const failure = await readHttpError(response);
          if (cancelled) return;
          setIdentityError(failure.message);
          setIdentityState("failed");
          return;
        }
        const identity = (await response.json()) as CurrentPrincipalScope;
        const nextAuthority = authorityFromIdentity(identity);
        const read = await grantsRead;
        if (!nextAuthority.tenantAdmin && read.error) throw read.error;
        const grants = nextAuthority.tenantAdmin ? [] : read.grants;
        if (cancelled) return;
        setAuthority(nextAuthority);
        setReader(manageReader(nextAuthority, grants));
        setIdentityError(null);
        setIdentityState("ready");
        const params = new URLSearchParams(window.location.search);
        const urlHasScope = Boolean(params.get("tenant") || params.get("project"));
        if (!urlHasScope && identity.tenant_id) {
          // The organization only: list filters start at "All projects".
          const nextScope = { tenantId: identity.tenant_id, projectId: null };
          pendingIdentityScopeRef.current = nextScope;
          waitingForUrlScope = true;
          setScope(nextScope);
        }
      } catch (err) {
        if (cancelled) return;
        setIdentityError(err instanceof Error ? err.message : String(err));
        setIdentityState("failed");
        return;
      } finally {
        if (!cancelled) {
          identityAppliedRef.current = true;
          if (!waitingForUrlScope) {
            setCatalogReady(true);
          } else {
            window.setTimeout(() => {
              if (pendingIdentityScopeRef.current) {
                pendingIdentityScopeRef.current = null;
                setCatalogReady(true);
              }
            }, 750);
          }
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [isAuthenticated, setScope, identityAttempt]);

  const retryIdentity = () => {
    identityAppliedRef.current = false;
    setIdentityState("loading");
    setIdentityAttempt((n) => n + 1);
  };

  // Finish the first-paint gate after setSearchParams commits identity scope.
  useEffect(() => {
    const pending = pendingIdentityScopeRef.current;
    if (!pending) return;
    if (scope.tenantId === pending.tenantId && scope.projectId === pending.projectId) {
      pendingIdentityScopeRef.current = null;
      setCatalogReady(true);
    }
  }, [scope.tenantId, scope.projectId]);

  // ─────────────────────────────────────────────────────────────────────────────
  // UI STATE: Sidebar collapsed states (NOT persisted - resets on reload)
  // ─────────────────────────────────────────────────────────────────────────────
  const [leftSiderCollapsed, setLeftSiderCollapsed] = useState(false);
  const [rightSiderCollapsed, setRightSiderCollapsed] = useState(true);

  // Get current path for navigation highlight
  const currentPath = location.pathname;
  // The assistant's agent (motet_admin) serves the platform role only.
  const assistant = reader.platformAdmin;
  // A menu item or help link opens with the held scope, so it needs none of
  // the replacing navigation useScope makes for a link that drops it.
  // Below 992 px the menu starts folded to its icons and folds again after a click, so it never covers the page.
  const screens = Grid.useBreakpoint();
  const narrow = screens.lg === false;
  const openPage = (key: string) => {
    const [pathname, query = ""] = key.split("?");
    const search = withScopeParams(query, scope);
    navigate({ pathname, search: search ? `?${search}` : "" });
    if (narrow) setLeftSiderCollapsed(true);
  };
  const isApiDocs = currentPath === "/api-docs";
  const isDocsSurface =
    isApiDocs || currentPath.startsWith("/developer-docs");

  useEffect(() => {
    setLeftSiderCollapsed(isDocsSurface || narrow);
  }, [isDocsSurface, narrow]);

  const handleLogout = (reason: "chosen" | "idle" = "chosen") => {
    const idToken = readSsoTokens(SSO_TOKEN_PREFIX).id;
    const headers = buildHeaders();
    const redirectUri = appLogoutRedirectUri();
    markSignedOut(STORAGE_PREFIX, reason);
    setSignedOut(true);
    setSignedOutIdle(reason === "idle");
    logout();
    try {
      localStorage.removeItem(ADMIN_CONVERSATION_STORAGE_KEY);
    } catch {
      // ignore
    }
    void finishRemoteLogout({ headers, idToken, redirectUri });
  };

  // Administration signs a person out after a time without input in any
  // Motet tab: an unattended page keeps refreshing, which holds the
  // organization's seats and Valkey awake, and an admin session left open is
  // a risk of its own.
  const { secondsLeft: idleSecondsLeft, stay: stayActive } = useIdleSignOut({
    enabled: isAuthenticated,
    idleMs: IDLE_SIGN_OUT_MS,
    warnMs: IDLE_WARNING_MS,
    onIdle: () => handleLogout("idle"),
  });
  const idleModal = (
    <Modal
      open={idleSecondsLeft !== null}
      title="Still there?"
      okText="Stay signed in"
      cancelText="Sign out now"
      onOk={stayActive}
      onCancel={() => handleLogout()}
      closable={false}
      maskClosable={false}
      keyboard={false}
    >
      Administration signs you out after {IDLE_SIGN_OUT_MS / 60_000} minutes without activity.
      You will be signed out in {idleSecondsLeft ?? 0} seconds.
    </Modal>
  );

  const authModal = (
    <AuthModal
      open={showAuthModal}
      onCancel={() => setShowAuthModal(false)}
      auth={auth}
      setAuth={setAuth}
      tokenStoragePrefix={SSO_TOKEN_PREFIX}
    />
  );

  if (!isAuthenticated) {
    return (
      <ThemeProvider darkMode={darkMode}>
        <SignedOutPage
          variant={sessionExpired ? "expired" : signedOutIdle ? "idle" : signedOut ? "signed_out" : "welcome"}
          productLabel="Administration"
          logoSrc={`${import.meta.env.BASE_URL}images/Motet Identity Row - ${darkMode ? "KO" : "Black"}.svg`}
          isDarkMode={darkMode}
          onToggleDarkMode={() => setDarkMode(!darkMode)}
          onSsoLogin={handleSsoLogin}
          onOpenAuthModal={() => setShowAuthModal(true)}
        />
        {authModal}
      </ThemeProvider>
    );
  }

  const header = (
    <HeaderBar
      token={token}
      scope={scope}
      onScopeChange={setScope}
      authority={authority}
      isAuthenticated={isAuthenticated}
      userDisplayName={userDisplayName}
      userOrganizationName={userOrganizationName}
      userTenantId={userTenantId}
      organizations={organizations}
      isDarkMode={darkMode}
      onToggleDarkMode={() => setDarkMode(!darkMode)}
      onOpenAuthModal={() => setShowAuthModal(true)}
      onLogout={() => handleLogout()}
      onOpenPage={openPage}
    />
  );

  // ─────────────────────────────────────────────────────────────────────────────
  // RENDER: The address names an organization this sign-in is not in, or none yet
  // ─────────────────────────────────────────────────────────────────────────────
  if (pathOrganization?.status === "not_member") {
    return (
      <ThemeProvider darkMode={darkMode}>
        <Layout className="app-shell" style={{ background: token.colorBgLayout }}>
          {authModal}
          {idleModal}
          {header}
          <main className="app-main" style={{ flex: 1, padding: "48px 24px", background: token.colorBgLayout }}>
            <NotInOrganizationPage named={pathOrganization.named} memberships={pathOrganization.memberships} />
          </main>
        </Layout>
      </ThemeProvider>
    );
  }
  // A bare /manage is being replaced by the organization's address: render nothing meanwhile.
  if (pathOrganization?.status === "missing") return null;

  // ─────────────────────────────────────────────────────────────────────────────
  // RENDER: No account to show (identity failed), or no role that opens Manage
  // ─────────────────────────────────────────────────────────────────────────────
  if (identityState === "failed" || (identityState === "ready" && !entersManage(reader))) {
    return (
      <ThemeProvider darkMode={darkMode}>
        <Layout className="app-shell" style={{ background: token.colorBgLayout }}>
          {authModal}
          {idleModal}
          {header}
          <main className="app-main" style={{ flex: 1, padding: "48px 24px", background: token.colorBgLayout }}>
            {identityState === "failed" ? (
              <Result
                status="error"
                title="Could not load your account"
                subTitle={identityError || "The identity service did not answer."}
                extra={
                  <Button type="primary" onClick={retryIdentity}>
                    Retry
                  </Button>
                }
              />
            ) : (
              <NotAdministratorPage
                displayName={userDisplayName}
                organizationName={userOrganizationName}
                tenantId={userTenantId}
                ignoredRoles={authority.ignoredRoles}
                onLogout={() => handleLogout()}
              />
            )}
          </main>
        </Layout>
      </ThemeProvider>
    );
  }

  // ─────────────────────────────────────────────────────────────────────────────
  // RENDER: Full dashboard layout (header, left sider, main, right sidebar)
  // ─────────────────────────────────────────────────────────────────────────────
  return (
    <ThemeProvider darkMode={darkMode}>
    <RecordsFeedProvider
      headers={getAuthHeaders}
      identity={authIdentityKey(auth)}
      tenantId={scope.tenantId}
      enabled={identityState === "ready" && (scope.tenantId !== null || !authority.platformAdmin)}
    >
    <Layout className="app-shell" style={{ background: token.colorBgLayout }}>
      {authModal}
      {idleModal}

      {/* Header */}
      {header}

      {/* Two-column layout: left sidebar + content. Right sidebar overlays when expanded. */}
      <div
        className="app-body"
        style={{
          display: "flex",
          flex: 1,
          minHeight: 0,
          width: "100%",
          background: token.colorBgLayout,
        }}
      >
        <LeftSidebar
          token={token}
          collapsed={leftSiderCollapsed}
          setCollapsed={setLeftSiderCollapsed}
          currentPath={currentPath}
          onNavigate={openPage}
          reader={reader}
        />

        <main
          className="app-main"
          style={{
            flex: 1,
            minWidth: 0,
            display: isApiDocs ? "flex" : undefined,
            flexDirection: isApiDocs ? "column" : undefined,
            padding: isApiDocs ? 0 : "20px 24px",
            paddingRight: isApiDocs
              ? (assistant && rightSiderCollapsed ? 48 : 0)
              : (assistant && rightSiderCollapsed ? 56 : 24),
            overflow: isApiDocs ? "hidden" : "auto",
            background: token.colorBgLayout,
          }}
        >
          {authority.ignoredRoles.length > 0 && !isApiDocs ? (
            <Alert
              type="warning"
              showIcon
              closable
              style={{ marginBottom: 16 }}
              message="Some of your roles have no effect here"
              description={authority.ignoredRoles.map((item) => item.reason || item.role).join(" ")}
            />
          ) : null}
          {isAuthenticated && (!catalogReady || identityState !== "ready") ? (
            <div style={{ display: "flex", justifyContent: "center", padding: 80 }}>
              <Spin />
            </div>
          ) : !opensPage(reader, currentPath) ? (
            <Result
              status="info"
              title="Not part of your access"
              subTitle="Manage shows you the approval requests you decide and the agent actions you review."
              extra={<Link to={landingPath(reader) ?? "/"}>Go to your page</Link>}
            />
          ) : (
          <>
          <EntryTabs reader={reader} scope={scope} />
          <Routes>
            <Route path="/" element={<Navigate to={{ pathname: landingPath(reader) ?? "/home", search: location.search }} replace />} />
            <Route
              path="/home"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <HomePage scope={scope} />
                </RequireAuthority>
              }
            />
            <Route path="/activity" element={<EntryLanding entryKey="activity" reader={reader} />} />
            <Route path="/activity/runs" element={<TasksPage scope={scope} />} />
            <Route
              path="/task-flow"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <TaskFlowPage scope={scope} />
                </RequireAuthority>
              }
            />
            <Route path="/activity/logs" element={<LogsPage scope={scope} authority={authority} />} />
            <Route path="/activity/audit" element={<AuditPage scope={scope} authority={authority} />} />
            <Route path="/activity/agent-actions" element={<ActionRecordPage part="entries" scope={scope} authority={authority} ownTenantId={userTenantId} />} />
            <Route path="/oversight" element={<OversightLanding reader={reader} />} />
            <Route path="/oversight/approvals" element={<ApprovalsPage authority={authority} />} />
            <Route
              path="/oversight/tool-policy"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <ToolPolicyPage scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route
              path="/oversight/checks"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <ChecksPage scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route
              path="/oversight/action-record"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <ActionRecordPage part="settings" scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route
              path="/privacy"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <PrivacyPage scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route
              path="/privacy/cases"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <CasesPage scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route
              path="/privacy/support"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <SupportPage authority={authority} />
                </RequireAuthority>
              }
            />
            <Route path="/agents" element={<AgentsPage scope={scope} />} />
            <Route path="/agents/surfaces" element={<SurfacesPage scope={scope} />} />
            <Route path="/agents/models" element={<ModelsPage tab="specs" scope={scope} authority={authority} />} />
            <Route path="/automations" element={<EntryLanding entryKey="automations" reader={reader} />} />
            <Route path="/automations/schedules" element={<SchedulesPage scope={scope} />} />
            <Route path="/automations/handlers" element={<HandlersPage scope={scope} />} />
            <Route path="/automations/workflows" element={<WorkflowsPage scope={scope} />} />
            <Route path="/tools" element={<ToolsPage scope={scope} />} />
            <Route path="/tools/skills" element={<SkillsPage scope={scope} />} />
            <Route path="/tools/bundles" element={<BundlesPage scope={scope} authority={authority} />} />
            <Route path="/tools/mcp-servers" element={<MCPServersPage scope={scope} authority={authority} />} />
            <Route path="/tools/devices" element={<DevicesPage scope={scope} />} />
            <Route path="/tools/commands" element={<CommandsPage scope={scope} />} />
            <Route path="/data" element={<EntryLanding entryKey="data" reader={reader} />} />
            <Route
              path="/data/memory"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <MemoryPage scope={scope} authority={authority} />
                </RequireAuthority>
              }
            />
            <Route
              path="/data/files"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <ArtifactsPage scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route
              path="/data/conversations"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <ConversationsPage scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route
              path="/credentials"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <VaultPage scope={scope} />
                </RequireAuthority>
              }
            />
            <Route path="/credentials/model-keys" element={<ModelsPage tab="providers" scope={scope} authority={authority} />} />
            <Route
              path="/credentials/services"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <ServicesPage scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route path="/cost" element={<CostPage scope={scope} authority={authority} />} />
            <Route path="/cost/compute" element={<ComputeTimePage scope={scope} authority={authority} />} />
            <Route path="/cost/calls" element={<ModelCallsPage scope={scope} authority={authority} />} />
            <Route
              path="/cost/budgets"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <BudgetsPage scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route
              path="/organization"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <OrganizationSettingsPage part="projects" scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route
              path="/organization/projects/:projectId"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <ProjectDetailPage scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route
              path="/organization/people"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <PeoplePage scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route
              path="/organization/app-sign-ins"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <IdentityProvidersPage scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route
              path="/organization/settings"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <OrganizationSettingsPage part="settings" scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route path="/infrastructure" element={<EntryLanding entryKey="infrastructure" reader={reader} />} />
            <Route
              path="/infrastructure/seats"
              element={
                <RequireAuthority need="tenant" authority={authority}>
                  <SeatsPage scope={scope} authority={authority} ownTenantId={userTenantId} />
                </RequireAuthority>
              }
            />
            <Route
              path="/infrastructure/hosts"
              element={
                <RequireAuthority need="platform" authority={authority}>
                  <HostsPage />
                </RequireAuthority>
              }
            />
            <Route
              path="/infrastructure/snapshots"
              element={
                <RequireAuthority need="platform" authority={authority}>
                  <SnapshotsPage />
                </RequireAuthority>
              }
            />
            <Route path="/infrastructure/workspaces" element={<WorkspacesPage scope={scope} />} />
            <Route
              path="/infrastructure/model-profile"
              element={
                <RequireAuthority need="platform" authority={authority}>
                  <ModelsPage tab="profile" scope={scope} authority={authority} />
                </RequireAuthority>
              }
            />
            <Route
              path="/organizations"
              element={
                <RequireAuthority need="platform" authority={authority}>
                  <OrganizationsPage scope={scope} />
                </RequireAuthority>
              }
            />
            <Route path="/api-docs" element={<ApiDocsPage />} />
            <Route path="/developer-docs" element={<DeveloperDocsPage />} />
            <Route path="/developer-docs/:docId" element={<DeveloperDocsPage />} />
            <Route path="*" element={<MovedOrMissing />} />
          </Routes>
          </>
          )}
        </main>
      </div>

      {/* Right sidebar (platform role): fixed overlay so main content is not squished when expanded */}
      {assistant ? (
      <div
        className="right-sidebar-overlay"
        style={{
          position: "fixed",
          right: 0,
          top: 56,
          bottom: 0,
          width: rightSiderCollapsed ? 48 : 640,
          zIndex: 100,
        }}
      >
        <RightSidebar
          token={token}
          collapsed={rightSiderCollapsed}
          setCollapsed={setRightSiderCollapsed}
          scope={scope}
          currentPath={currentPath}
          buildHeaders={buildHeaders}
          darkMode={darkMode}
        />
      </div>
      ) : null}
    </Layout>
    </RecordsFeedProvider>
    </ThemeProvider>
  );
}

/**
 * Root App component.
 * Manages theme state (dark/light mode) and provides it to the entire app via ConfigProvider.
 * This outer component exists because theme configuration must be set before ConfigProvider
 * renders, so we can't use useToken() here — that's why we have the inner AppContent.
 */
export default function App() {
  // Initialize dark mode from localStorage (same pattern as chat-x)
  const [darkMode, setDarkMode] = useState<boolean>(() => {
    const saved = localStorage.getItem(`${STORAGE_PREFIX}_dark_mode`);
    return saved ? JSON.parse(saved) : true;
  });

  // Persist dark mode to localStorage on change
  useEffect(() => {
    localStorage.setItem(`${STORAGE_PREFIX}_dark_mode`, JSON.stringify(darkMode));
  }, [darkMode]);

  const antdTheme = useMemo(() => {
    const lightBgLayout = "#f0f3f5";
    const lightBgContainer = "#ffffff";
    const darkBgLayout = "#0f1215";
    const darkBgContainer = "#1a1f24";
    const primary = darkMode ? "#748ffc" : "#3b5bdb";
    const primarySoft = darkMode ? "rgba(116, 143, 252, 0.14)" : "rgba(59, 91, 219, 0.10)";
    const primaryActive = darkMode ? "rgba(116, 143, 252, 0.20)" : "rgba(59, 91, 219, 0.16)";
    const primaryLink = darkMode ? "#91a7ff" : "#3b5bdb";
    return {
      algorithm: darkMode ? theme.darkAlgorithm : theme.defaultAlgorithm,
      token: {
        colorPrimary: primary,
        colorInfo: primary,
        colorLink: primaryLink,
        borderRadius: 8,
        fontSize: 14,
        colorBgLayout: darkMode ? darkBgLayout : lightBgLayout,
        colorBgContainer: darkMode ? darkBgContainer : lightBgContainer,
        colorBorder: darkMode ? "#2a323a" : "#e2e8ee",
        colorBorderSecondary: darkMode ? "#232a31" : "#ebf0f4",
      },
      components: {
        Card: {
          colorBgContainer: darkMode ? darkBgContainer : lightBgContainer,
          borderRadiusLG: 10,
        },
        Layout: {
          headerBg: darkMode ? darkBgContainer : lightBgContainer,
          bodyBg: darkMode ? darkBgLayout : lightBgLayout,
          siderBg: darkMode ? darkBgLayout : lightBgLayout,
          triggerBg: "transparent",
        },
        Menu: {
          itemBg: "transparent",
          subMenuItemBg: "transparent",
          itemSelectedBg: primarySoft,
          itemSelectedColor: primary,
          itemHoverBg: darkMode ? "rgba(255, 255, 255, 0.04)" : "rgba(15, 18, 21, 0.04)",
          itemActiveBg: primaryActive,
          itemBorderRadius: 8,
          itemMarginInline: 8,
          activeBarBorderWidth: 0,
        },
        Button: {
          borderRadius: 8,
        },
      },
    };
  }, [darkMode]);

  return (
    <ConfigProvider
      theme={antdTheme}
    >
      <AntdAppProvider>
        <AppContent darkMode={darkMode} setDarkMode={setDarkMode} />
      </AntdAppProvider>
    </ConfigProvider>
  );
}
