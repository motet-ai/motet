/**
 * Motet - Chat Explorer - App
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     Top-level React application for the Chat Explorer UI. This file is the main
 *     composition layer that wires together all custom hooks and components:
 *
 *     - Authentication (useAuth): JWT, API key, SSO, token refresh.
 *       Unauthenticated users see SignedOutPage; the chat shell is unmounted.
 *     - Conversations (useConversation): List management, create/rename/delete
 *     - Attachments (useAttachments): File uploads, blob URL previews, cleanup
 *     - Event Bus (useEventBus): Optional SSE subscription for debugging
 *     - Chat Logic (useMotetChat): Message streaming, Reasoning Chain
 *
 *     - Projects (useProjectSelection): the organization's active projects
 *       and the one this user works in
 *
 *     The UI is built with Ant Design's Layout system:
 *     - Header: organization and project switcher (ScopeSwitcher; the
 *       project only when the organization has more than one active one),
 *       agent picker, auth status, settings dropdown
 *     - Left Sider: Conversation list, its search (titles as you type, messages
 *       on Enter), its "Chats from" surface choice (Motet Settings' Show
 *       other channels, or while on another surface) and, collapsed, an icon
 *       strip like the right rail's
 *     - Content: no frame, on the container surface (the rails stay on
 *       the darker page background); the open chat's header row
 *       (the chat's title, "New Chat" before it has one, the Thinking
 *       badge, the Remember this chat bulb) over a line that continues the right rail's header line, the
 *       thread and the composer (the one bordered box), across the column's
 *       full width
 *     - Right rail (RightSidebar): an icon strip and one view at a time.
 *       Activity is the turn's steps per agent, events and errors;
 *       Workspace is the open chat's workspaces and previews, with Reset,
 *       Open and Close (WorkspacePanel); Files is
 *       the person's files and the project's shared files (FilesPanel);
 *       Memory is what the agents remember about the person in the current
 *       project (MemoryPanel); Automations (signed in with SSO) is the
 *       person's own schedules and saved workflows as two tabs, with Pause,
 *       Resume and Delete, and a workflow's "Schedule it", which puts a
 *       request in the message box (AutomationsPanel); Lockbox (signed in with SSO) is the
 *       accounts and tokens agents use for the person, each with who it
 *       acts as and what uses it (LockboxPanel). The account menu's Lockbox
 *       opens the rail on that view, and a conversation menu's Workspace… opens that chat on
 *       the Workspace view. The last view is remembered
 *       (chat_explorer_right_rail_view).
 *     - A turn waiting for approval (the organization's tool policy) shows a
 *       card above the composer until an approver decides (ApprovalNotice);
 *       the tab's one records feed (RecordsFeedProvider) tells it when the
 *       person's requests or the resumed turn change; after a decision the
 *       thread shows the resumed turn as it runs (followResumedTurn)
 *     - When one of the chat's workspaces stopped being kept running (its
 *       job finished, its end time came, someone stopped it), one line
 *       above the composer says so on the person's return
 *       (KeepAwakeEndedNotice)
 *     - Send to support (header Support button, a conversation open):
 *       share turns of it with the organization's admins (SupportDialog)
 *     - A preview's address sends a browser with no preview cookie to
 *       ``?open_preview=<id>``, which opens it once the person is signed in
 *       (usePreviewLaunch)
 *     - Below 768 px wide (useNarrowViewport) both siders start collapsed
 *       and, closed, take no width (no icon strips): a menu button at the
 *       left of the conversation header row opens the conversation list and
 *       a Side panel button at its right opens the rail on its last view
 *       (with the Activity dot while a turn runs). An open one lies over the
 *       thread, one at a time, and a tap on the backdrop closes it. Text
 *       fields use 16px there so iOS Safari does not zoom in on a tap
 *
 * Dependencies:
 *     - React: UI framework
 *     - Ant Design: Layout, Space, Typography, Badge, Spin
 *     - Ant Design X: Bubble, Attachments, Sender, ThoughtChain (Reasoning Chain)
 *     - App hooks: useAuth, useConversation, useMotetChat; shared: useAttachments, useEventBus (@motet/ui-common)
 *     - Custom components: ChatHeader, LeftSidebar, RightSidebar, ChatInputArea, ChatThread, MemoryPanel, FilesPanel, LockboxPanel, WorkspacePanel, AutomationsPanel, SupportDialog
 *     - @motet/client: "don't remember this chat" (setConversationExtraction)
 *
 * Usage:
 *     Imported and rendered by `src/main.tsx` as the root component.
 *
 * Notes:
 *     - Keep this file focused on composition; push logic into hooks/components.
 *     - Theme (dark/light mode) is managed at the App level and persisted to localStorage;
 *       defaults to dark when no preference is saved.
 *     - The App component wraps AppContent in ConfigProvider to provide theme tokens.
 *     - Conversation scope is (agent_id, surface_id, and the chosen project);
 *       surface defaults to demo_chat and options come from /api/v1/surfaces
 *       filtered by agent allow-list.
 *     - Project: with more than one active project in the organization the
 *       header's scope switcher offers them. Every request hook gets ``requestAuth``, which
 *       sends X-Project-Id for the chosen project, so conversations, memory,
 *       uploads, agents and the event stream follow it; switching projects
 *       switches the conversation list. The choice is remembered per user
 *       (`chat_explorer_project`). With one project nothing is sent or shown.
 *       A service-account sign-in works only in its own project (no picker).
 *     - Model override is a single ``provider : model`` select below the composer,
 *       with a key icon when the provider has an API key. Models without a key
 *       stay in the list but cannot be selected. An option shows the display
 *       name; the API id shows only when two models share it. The Thinking
 *       select (Off or an effort) sits to the right. Provider, model, thinking, and
 *       effort persist per conversation in localStorage; switching chats
 *       restores that chat. New chats copy the last saved model and thinking.
 *       Unavailable saved models show Auto without wiping the stored choice.
 *     - Motet Settings persist cost-line visibility (`chat_explorer_cost_display`).
 *     - Retrieval is a composer popover (This chat / My files / This project) with a
 *       closed-state chip; Advanced holds optional file IDs and tags.
 *     - Auto-rename from first user message only for demo_chat surface; other
 *       surfaces keep unset titles as "New Chat" until the user renames.
 *     - Agent/surface catalogs refetch when credentials appear or disappear,
 *       not when the JWT string rotates.
 *     - A failed history load shows an error notice with Retry above the
 *       thread; a failed list load or delete shows one in the left sidebar.
 *       Neither is shown as an empty thread or list.
 *     - Whether a chat is remembered is a toggle at the right of the chat's
 *       header row (the Memory panel's bulb while it is; a slashed bulb in
 *       the warning color, with "Not remembered" where there is room, while
 *       it is not) and an item in each conversation's menu. It works before the
 *       first message too: the server registers the new chat under the
 *       selected agent and surface. The list marks chats that are off.
 *     - Logout clears this app's tokens and every cached
 *       conversation list and active conversation (chat_explorer_conversation_*).
 */
import { useState, useEffect, useMemo, useRef, useCallback } from "react";
import {
  ConfigProvider,
  Layout,
  theme,
  Space,
  Tooltip,
  Typography,
  Badge,
  Button,
  Spin,
  Modal,
  message,
} from "antd";
import {
  AppstoreOutlined,
  BulbOutlined,
  CodeOutlined,
  FileTextOutlined,
  LockOutlined,
  MenuOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons";
import { useAuth, buildHeaders as buildRequestHeaders } from "./hooks/useAuth";
import { CONVERSATION_STORAGE_PREFIX, useConversation } from "./hooks/useConversation";
import { useMotetChat } from "./hooks/useMotetChat";
import {
  autoTitleFromUserText,
  firstUserMessageText,
  pendingTitlesToFlush,
  shouldQueueAutoTitle,
  shouldQueueAutoTitleFromSend,
} from "./hooks/conversationHistoryApply";
import { mentionsIn, mentionsLast, shortTitle, type Mention, type MentionRow } from "./api/mentions";
import {
  effectiveOverridesForRequest,
  useRequestContext,
  useProjectSelection,
  SignedOutPage,
  NotInOrganizationPage,
  usePathOrganization,
  organizationBasePath,
  markSignedOut,
  clearSignedOutFlag,
  wasSignedOut,
  appLogoutRedirectUri,
  finishRemoteLogout,
  readSsoTokens,
  SSO_TOKEN_PREFIX,
  clearConversationCaches,
  useAttachments,
  useEventBus,
  RecordsFeedProvider,
  authIdentityKey,
  AuthModal,
  type AuthState,
} from "@motet/ui-common";
import {
  resolveAgentDisplayName, sumKnownCostUsd, latestHistorySent, treatsThinkingAsAlwaysOn, chatTurnErrorFromUnknown,
  type ReasoningEffort, type DeleteConversationOptions, listAgents, type AgentListing, setConversationExtraction,
} from "@motet/client";
import { ChatHeader } from "./components/ChatHeader";
import { DeviceStatus } from "./components/DeviceStatus";
import { LeftSidebar } from "./components/LeftSidebar";
import { RightSidebar, type RailExtraView, type RailViewKey } from "./components/RightSidebar";
import { BulbOffOutlined } from "./components/icons";
import { ChatInputArea } from "./components/ChatInputArea";
import { BackgroundCalls } from "./components/BackgroundCalls";
import { QueuedMessages } from "./components/QueuedMessages";
import { ChatThread } from "./components/ChatThread";
import { TurnErrorNotice } from "./components/TurnErrorNotice";
import { RenameModal } from "./components/RenameModal";
import { FilesPanel } from "./components/FilesPanel";
import { SupportDialog } from "./components/SupportDialog";
import { ApprovalNotice } from "./components/ApprovalNotice";
import { KeepAwakeEndedNotice } from "./components/KeepAwakeEndedNotice";
import { MemoryPanel } from "./components/MemoryPanel";
import { LockboxPanel } from "./components/LockboxPanel";
import { WorkspacePanel } from "./components/WorkspacePanel";
import { AutomationsPanel } from "./components/AutomationsPanel";
import { useConversationAddress } from "./hooks/useConversationAddress";
import { usePreviewLaunch } from "./hooks/usePreviewLaunch";
import { readCostDisplayPrefs, type CostDisplayPrefs } from "./utils/costDisplay";
import {
  DEFAULT_SURFACE_ID,
  fallbackSurface,
  readShowSurfaces,
  surfaceFilterShown,
  surfaceOptions,
  writeShowSurfaces,
  type SurfaceInfo,
} from "./utils/surfaces";
import { isNarrowViewport, useNarrowViewport } from "./hooks/useNarrowViewport";
import { STORAGE_PREFIX, storageKey } from "./utils/storageKeys";
import "./App.css";

const { Content } = Layout;

const RAIL_VIEWS: readonly RailViewKey[] = ["activity", "workspace", "files", "memory", "automations", "lockbox"];

/** The rail view this browser showed last; Activity when none is stored. */
function readRailView(): RailViewKey {
  try {
    const stored = localStorage.getItem(storageKey("right_rail_view"));
    return RAIL_VIEWS.includes(stored as RailViewKey) ? (stored as RailViewKey) : "activity";
  } catch {
    return "activity";
  }
}

function writeRailView(view: RailViewKey): void {
  try {
    localStorage.setItem(storageKey("right_rail_view"), view);
  } catch {
    // Storage blocked: the rail still works, it just won't remember the view.
  }
}
const { useToken } = theme;
const { Text } = Typography;

type ModelInfo = {
  provider: string;
  name: string;
  display_name?: string;
  capabilities: string[];
  max_output_tokens: number;
  supported_adapters: string[];
  default_adapter: string;
  supported_builtin_tools: string[];
  requires_api_key?: boolean;
  has_api_key?: boolean;
  available?: boolean;
};

type SurfacesListResponse = {
  surfaces: SurfaceInfo[];
  total: number;
};

// Composer overrides (model + thinking) persist per conversation via useRequestContext.

/**
 * Checks if the user is authenticated.
 * Returns true if user has JWT, service account token, or API key.
 */
function isAuthenticated(auth: AuthState): boolean {
  return !!(
    (auth.jwt && auth.jwt.trim().length > 20) ||
    (auth.serviceAccountToken && auth.serviceAccountToken.trim().length > 0) ||
    (auth.apiKey && auth.apiKey.trim().length > 0)
  );
}

/**
 * Inner component that consumes Ant Design theme tokens.
 * Must be rendered inside ConfigProvider to access the design token context.
 * This separation allows the outer App to manage theme state before ConfigProvider.
 */
function AppContent({ darkMode, setDarkMode }: { darkMode: boolean; setDarkMode: (value: boolean) => void }) {
  // Access theme tokens from ConfigProvider context (colors, borders, etc.)
  const { token } = useToken();
  
  // ─────────────────────────────────────────────────────────────────────────────
  // CUSTOM HOOKS: Each hook encapsulates a specific domain of functionality.
  // The hooks are designed to be composable and share minimal state between them.
  // ─────────────────────────────────────────────────────────────────────────────
  const { 
    auth, 
    setAuth, 
    showAuthModal, 
    setShowAuthModal, 
    userDisplayName,
    userOrganizationName,
    userTenantId,
    userProjectId,
    userIsAdmin,
    handleSsoLogin,
    authorizedMessages,
    openOAuthPopup,
    buildHeaders,
    logout,
    sessionExpired,
  } = useAuth();
  const [signedOut, setSignedOut] = useState(() => wasSignedOut(STORAGE_PREFIX));

  // Harden auth persistence on refresh for demo usage (API-key workflows).
  useEffect(() => {
    try {
      localStorage.setItem(storageKey("auth"), JSON.stringify(auth));
      if (auth.apiKey && auth.apiKey.trim()) {
        localStorage.setItem(storageKey("last_api_key"), auth.apiKey);
      }
    } catch {
      // ignore persistence errors
    }
  }, [auth]);

  // Restore API key fallback if auth object exists but apiKey is temporarily empty on refresh.
  useEffect(() => {
    if (auth.apiKey && auth.apiKey.trim()) return;
    try {
      const lastApiKey = localStorage.getItem(storageKey("last_api_key")) || "";
      if (lastApiKey.trim()) {
        setAuth((prev) => ({ ...prev, apiKey: lastApiKey }));
      }
    } catch {
      // ignore localStorage errors
    }
  }, [auth.apiKey, setAuth]);

  const [selectedAgentId, setSelectedAgentId] = useState<string>(() => {
    try {
      return String(localStorage.getItem(storageKey("agent_id")) || "");
    } catch {
      return "";
    }
  });
  // Sidebar list stays on the parent chat agent. The header can show
  // core.subagent when a spawn child is open without emptying the list.
  const [listAgentId, setListAgentId] = useState<string>(() => {
    try {
      return String(localStorage.getItem(storageKey("agent_id")) || "");
    } catch {
      return "";
    }
  });

  const [selectedSurfaceId, setSelectedSurfaceId] = useState<string>(() => {
    try {
      const stored = String(localStorage.getItem(storageKey("surface_id")) || "").trim();
      return stored || DEFAULT_SURFACE_ID;
    } catch {
      return DEFAULT_SURFACE_ID;
    }
  });

  // Project the requests work in: a picker only when the organization has
  // more than one active project. A service account keeps its own project.
  const usesServiceAccount =
    !(auth.jwt && auth.jwt.trim().length > 20) && Boolean(auth.serviceAccountToken && auth.serviceAccountToken.trim());
  const {
    projects: availableProjects,
    showPicker: showProjectPicker,
    selectedProjectId,
    requestProjectId,
    requestAuth,
    selectProject,
    refreshProjects,
  } = useProjectSelection({
    auth,
    tenantId: userTenantId,
    homeProjectId: userProjectId,
    storageKey: storageKey("project"),
    enabled: !usesServiceAccount,
  });

  const {
    conversations,
    activeConversationKey,
    // addConversation, // Not used directly in UI
    setConversation,
    handleNewConversation,
    handleConversationChange,
    openConversation,
    keepOpenConversation,
    handleRenameConversation,
    handleRenameSubmit,
    handleDeleteConversation,
    handleDeleteAllConversations,
    persistConversationTitle,
    conversationId,
    // setConversationId, // Managed by hook
    showRenameModal,
    setShowRenameModal,
    renameValue,
    setRenameValue,
    updatedTitlesRef,
    refreshConversationList,
    conversationListError,
    dismissConversationListError,
    waitingForLinked,
  } = useConversation(requestAuth, {
    agent_id: listAgentId || "default",
    surface_id: selectedSurfaceId || DEFAULT_SURFACE_ID,
    project_id: requestProjectId,
  });

  // Ref to the Attachments component for programmatic file selection.
  const attachmentsRef = useRef<any>(null);

  // ─────────────────────────────────────────────────────────────────────────────
  // LOCAL APP STATE: UI toggles and transient values not owned by hooks.
  // ─────────────────────────────────────────────────────────────────────────────
  const {
    overrides,
    setOverrides,
    forgetConversations,
    seedNewConversation,
  } = useRequestContext({
    storageKey: storageKey("overrides_by_conversation"),
    conversationId,
  });

  const [inputValue, setInputValue] = useState<string>("");
  const [watchEvents, setWatchEvents] = useState(false);
  const [showErrors, setShowErrors] = useState<boolean>(false);
  const [showSurfaces, setShowSurfacesState] = useState<boolean>(readShowSurfaces);
  const setShowSurfaces = useCallback((show: boolean) => {
    setShowSurfacesState(show);
    writeShowSurfaces(show);
  }, []);
  const [costDisplay, setCostDisplay] = useState<CostDisplayPrefs>(readCostDisplayPrefs);
  // Side panels: open beside the thread on a wide window; on a narrow one they start
  // collapsed and open over the thread, one at a time.
  const narrow = useNarrowViewport();
  const [siderCollapsed, setSiderCollapsedState] = useState<boolean>(isNarrowViewport);
  const [rightSiderCollapsed, setRightSiderCollapsedState] = useState<boolean>(isNarrowViewport);
  const setSiderCollapsed = useCallback((collapsed: boolean) => {
    setSiderCollapsedState(collapsed);
    if (!collapsed && narrow) setRightSiderCollapsedState(true);
  }, [narrow]);
  const setRightSiderCollapsed = useCallback((collapsed: boolean) => {
    setRightSiderCollapsedState(collapsed);
    if (!collapsed && narrow) setSiderCollapsedState(true);
  }, [narrow]);
  useEffect(() => {
    if (narrow) {
      setSiderCollapsedState(true);
      setRightSiderCollapsedState(true);
    }
  }, [narrow]);
  const [availableModels, setAvailableModels] = useState<ModelInfo[]>([]);
  // Auto in the picker/request when the saved model is gone or unavailable.
  // Stored overrides stay intact so the choice returns when the catalog can use it.
  const requestOverrides = useMemo(
    () => effectiveOverridesForRequest(overrides, availableModels),
    [overrides, availableModels],
  );

  // Attachments hook: manages file uploads, blob URL caching, and server cleanup.
  // Requires `auth` for authenticated API calls to /api/v1/artifacts.
  // Passes conversationId to associate uploads with the current conversation.
  const {
    attachmentList,
    setAttachmentList,
    imageBlobUrls,
    showAttachments,
    setShowAttachments,
    draftUploads,
    setDraftUploads,
    handleUpload,
    ensureImagePreview,
    videoStreamUrls,
    ensureVideoSource,
    deleteArtifactBestEffort,
    removeBlobUrl,
    fileCardList
  } = useAttachments(requestAuth, conversationId);
  const [availableAgents, setAvailableAgents] = useState<AgentListing[]>([]);
  const [availableSurfaces, setAvailableSurfaces] = useState<SurfaceInfo[]>([]);
  const selectedAgentQualifiedId = selectedAgentId || "core.default";
  const selectedAgentDisplayName = useMemo(
    () => resolveAgentDisplayName(selectedAgentQualifiedId, availableAgents).agentName,
    [availableAgents, selectedAgentQualifiedId]
  );

  // Overrides persist per conversation via useRequestContext

  // Keep overrides aligned when an always-on model (e.g. Kimi K3) is selected.
  useEffect(() => {
    const provider = String(overrides?.model_provider || "");
    const modelName = String(overrides?.model_name || "");
    if (!treatsThinkingAsAlwaysOn(provider, modelName)) return;
    if (overrides?.enable_thinking === true && overrides?.reasoning_effort === "max") return;
    setOverrides((prev) => ({
      ...(prev || {}),
      enable_thinking: true,
      reasoning_effort: "max",
    }));
  }, [
    overrides?.model_provider,
    overrides?.model_name,
    overrides?.enable_thinking,
    overrides?.reasoning_effort,
    setOverrides,
  ]);

  useEffect(() => {
    try {
      localStorage.setItem(storageKey("agent_id"), listAgentId || "");
    } catch {
      // ignore
    }
  }, [listAgentId]);

  useEffect(() => {
    try {
      localStorage.setItem(storageKey("surface_id"), selectedSurfaceId || DEFAULT_SURFACE_ID);
    } catch {
      // ignore
    }
  }, [selectedSurfaceId]);

  useEffect(() => {
    try {
      localStorage.setItem(storageKey("cost_display"), JSON.stringify(costDisplay));
    } catch {
      // ignore persistence errors
    }
  }, [costDisplay]);

  // Credential presence only — JWT string rotation must not refetch catalogs.
  const authenticated = isAuthenticated(auth);

  useEffect(() => {
    if (!authenticated) return;
    clearSignedOutFlag(STORAGE_PREFIX);
    setSignedOut(false);
  }, [authenticated]);

  // Fetch model list for the model picker. Auth headers let the API include vault keys.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const res = await fetch("/api/v1/models", {
          headers: authenticated ? buildRequestHeaders(requestAuth) : undefined,
        });
        if (!res.ok) return;
        const data = (await res.json()) as ModelInfo[];
        if (!cancelled && Array.isArray(data)) setAvailableModels(data);
      } catch {
        // ignore (UI can still operate without a picker)
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [authenticated, requestProjectId]);

  // Fetch role-filtered agents for the selector (they follow the project).
  useEffect(() => {
    let cancelled = false;
    if (!authenticated) {
      setAvailableAgents([]);
      return;
    }
    listAgents({ headers: buildRequestHeaders(requestAuth) })
      .catch((): AgentListing[] => [])
      .then((agents) => {
        if (!cancelled) setAvailableAgents(agents);
      });
    return () => {
      cancelled = true;
    };
  }, [authenticated, requestProjectId]);

  // Fetch surfaces catalog for the surface picker.
  useEffect(() => {
    let cancelled = false;
    if (!authenticated) {
      setAvailableSurfaces([]);
      return;
    }
    (async () => {
      try {
        const headers = buildRequestHeaders(requestAuth);
        const res = await fetch("/api/v1/surfaces", { headers });
        if (!res.ok) {
          if (!cancelled) setAvailableSurfaces([]);
          return;
        }
        const data = (await res.json()) as SurfacesListResponse;
        const surfaces = Array.isArray(data?.surfaces) ? data.surfaces : [];
        if (!cancelled) setAvailableSurfaces(surfaces);
      } catch {
        if (!cancelled) setAvailableSurfaces([]);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [authenticated, requestProjectId]);

  // Clear stale selection when current selection is no longer visible/allowed.
  useEffect(() => {
    if (availableAgents.length === 0) return;
    if (selectedAgentId && !availableAgents.some((a) => a.qualified_id === selectedAgentId)) {
      setSelectedAgentId("");
    }
    if (listAgentId && !availableAgents.some((a) => a.qualified_id === listAgentId && a.selectable !== false)) {
      setListAgentId("");
    }
  }, [availableAgents, selectedAgentId, listAgentId]);

  // The selected agent's surface allow-list: the list's "Chats from" choices, and
  // where the list goes when the agent may not use the current surface.
  const allowedSurfaceIds = useMemo(
    () => availableAgents.find((a) => a.qualified_id === selectedAgentQualifiedId)?.allowed_surface_ids,
    [availableAgents, selectedAgentQualifiedId],
  );
  useEffect(() => {
    const next = fallbackSurface(availableSurfaces, allowedSurfaceIds, selectedSurfaceId);
    if (next) setSelectedSurfaceId(next);
  }, [availableSurfaces, allowedSurfaceIds, selectedSurfaceId]);
  const surfaceChoices = useMemo(
    () => surfaceOptions(availableSurfaces, allowedSurfaceIds, selectedSurfaceId),
    [availableSurfaces, allowedSurfaceIds, selectedSurfaceId],
  );
  const selectSurface = useCallback((surfaceId: string) => {
    setSelectedSurfaceId((surfaceId || "").trim() || DEFAULT_SURFACE_ID);
  }, []);

  // ─────────────────────────────────────────────────────────────────────────────
  // EVENT BUS: Optional SSE subscription for observing system events (debugging).
  // Only connects when `watchEvents` is true and user is authenticated.
  // ─────────────────────────────────────────────────────────────────────────────
  const { eventBus, errors: eventErrors } = useEventBus(requestAuth, watchEvents);

  // The person's chats by id, for a screen that names one (the Lockbox's "Used by").
  const chatTitles = useMemo(
    () => Object.fromEntries(
      (conversations as Array<{ key?: string; label?: unknown }>)
        .filter((c) => c.key && typeof c.label === "string" && c.label)
        .map((c) => [String(c.key), String(c.label)])),
    [conversations]
  );

  // ─────────────────────────────────────────────────────────────────────────────
  // CHAT LOGIC: Core hook integrating Ant Design X's useXChat with Motet backend.
  // Handles message streaming, throttling, Reasoning Chain extraction, and OAuth prompts.
  const applyConversationTurnAgent = useCallback(
    (key: string, turnAgentId?: string | null) => {
      const fromConv = (
        conversations as Array<{ key?: string; turn_agent_id?: string }>
      ).find((c) => c.key === key)?.turn_agent_id;
      const next = String(turnAgentId || fromConv || "").trim();
      if (next) {
        setSelectedAgentId(next);
        return;
      }
      setSelectedAgentId(listAgentId);
    },
    [conversations, listAgentId]
  );

  const openConversationWithTurnAgent = useCallback(
    (id: string, opts?: { title?: string; agentId?: string }) => {
      openConversation(id, opts);
      applyConversationTurnAgent(id, opts?.agentId);
    },
    [openConversation, applyConversationTurnAgent]
  );

  // A chat a new-chat card created: it keeps the model and thinking of the one it came from.
  const openStartedConversation = useCallback(
    (id: string, opts?: { title?: string; agentId?: string }) => {
      seedNewConversation(id);
      openConversationWithTurnAgent(id, opts);
      void refreshConversationList();
    },
    [seedNewConversation, openConversationWithTurnAgent, refreshConversationList]
  );

  const handleSelectConversation = useCallback(
    (key: string) => {
      handleConversationChange(key);
      applyConversationTurnAgent(key);
    },
    [handleConversationChange, applyConversationTurnAgent]
  );

  const handleNewConversationWithAgent = useCallback(() => {
    const newId = handleNewConversation();
    seedNewConversation(newId);
    setSelectedAgentId(listAgentId);
  }, [handleNewConversation, listAgentId, seedNewConversation]);

  const handleDeleteConversationWithOverrides = useCallback(
    async (key: string, options?: DeleteConversationOptions) => {
      await handleDeleteConversation(key, options);
      forgetConversations([key]);
    },
    [forgetConversations, handleDeleteConversation],
  );

  const handleDeleteAllConversationsWithOverrides = useCallback(async (options?: DeleteConversationOptions) => {
    const ids = conversations.map((c) => String(c.key || "").trim()).filter(Boolean);
    const newId = await handleDeleteAllConversations(options);
    forgetConversations(ids);
    if (newId) seedNewConversation(newId);
  }, [conversations, forgetConversations, handleDeleteAllConversations, seedNewConversation]);

  const handleSelectHeaderAgent = useCallback(
    (id: string) => {
      setSelectedAgentId(id);
      const agent = availableAgents.find((a) => a.qualified_id === id);
      if (!id || agent?.selectable !== false) {
        setListAgentId(id);
      }
    },
    [availableAgents]
  );

  // ─────────────────────────────────────────────────────────────────────────────
  const {
    messages: throttledMessages, // Use throttled messages for UI
    storeMessages,
    bubbleListItems,
    onRequest,
    sendWhileRunning,
    messageQueue,
    backgroundCalls,
    sendQueuedNow,
    editQueued,
    deleteQueued,
    isRequesting,
    stopRequest,
    requestContext,
    reasoningPanels,
    thinkingState,
    historyError,
    reloadHistory,
    followResumedTurn,
    hasOlderHistory,
    loadingOlderHistory,
    olderHistoryError,
    loadOlderHistory,
    conversationCostUsd,
    stoppedTurnCostUsd,
    storeReadyKey,
    inFlightConversationIds,
    startedFrom,
  } = useMotetChat(
    requestAuth,
    conversationId,
    activeConversationKey,
    imageBlobUrls,
    ensureImagePreview,
    videoStreamUrls,
    ensureVideoSource,
    darkMode,
    requestOverrides,
    // Always send a concrete agent id (empty selector → core.default) so chat
    // requests and agent_turn Inputs never omit / null agent_id.
    selectedAgentQualifiedId,
    selectedSurfaceId || DEFAULT_SURFACE_ID,
    availableAgents,
    authorizedMessages,
    openOAuthPopup,
    openConversationWithTurnAgent,
    applyConversationTurnAgent,
    openStartedConversation
  );
  // A stopped turn has no end event; its cost comes from the conversation rollup.
  const turnCostUsd =
    stoppedTurnCostUsd ?? sumKnownCostUsd(reasoningPanels.map((panel) => panel.costUsd));
  // How much of the conversation the last reply's model was sent (its end frame, or the reloaded row).
  const turnHistorySent = useMemo(
    () => latestHistorySent(throttledMessages as Parameters<typeof latestHistorySent>[0]),
    [throttledMessages],
  );
  const hasAssistantReply = (throttledMessages as Array<{ role?: string; message?: { role?: string } }>).some(
    (row) => (row?.message?.role || row?.role) === "assistant"
  );

  // ─────────────────────────────────────────────────────────────────────────────
  // MEMORY: the Memory drawer and "don't remember this chat"
  // ─────────────────────────────────────────────────────────────────────────────
  const [supportOpen, setSupportOpen] = useState(false);
  const memoryHeaders = useMemo(() => buildRequestHeaders(requestAuth), [requestAuth]);
  const previewLaunch = usePreviewLaunch(authenticated, memoryHeaders);
  const pathOrganization = usePathOrganization(auth.jwt);
  useConversationAddress({
    enabled: authenticated && pathOrganization?.status === "named",
    waitingForLinked,
    activeConversationKey,
    conversations: conversations as Array<{ key?: string }>,
    onNavigate: handleConversationChange,
  });
  const recordsHeaders = useCallback(() => buildRequestHeaders(requestAuth), [requestAuth]);
  const memoryProjectLabel = showProjectPicker
    ? (availableProjects ?? []).find((p) => p.id === selectedProjectId)?.name ?? null
    : null;

  // ─────────────────────────────────────────────────────────────────────────────
  // RIGHT RAIL: Activity, Workspace, Files, Memory, Automations and Lockbox, one view at a time
  // ─────────────────────────────────────────────────────────────────────────────
  const [railView, setRailViewState] = useState<RailViewKey>(readRailView);
  const openRailView = useCallback(
    (view: RailViewKey) => {
      setRailViewState(view);
      writeRailView(view);
      setRightSiderCollapsed(false);
    },
    [setRightSiderCollapsed],
  );
  // A strip click on the view already showing closes the rail.
  const selectRailView = useCallback(
    (view: RailViewKey) => {
      if (!rightSiderCollapsed && view === railView) setRightSiderCollapsed(true);
      else openRailView(view);
    },
    [rightSiderCollapsed, railView, openRailView, setRightSiderCollapsed],
  );
  const railShows = (view: RailViewKey) => !rightSiderCollapsed && railView === view;
  // On a phone the strip is hidden while the rail is closed; its Activity dot moves to the header button.
  const railActivityDot = isRequesting && !railShows("activity");
  const signedInPerson = !!auth.jwt && auth.jwt.trim().length > 20;
  // The chat menu's Workspace… opens that chat, then the rail on its workspace.
  const showWorkspaceFor = useCallback(
    (key: string) => {
      if (key !== conversationId) handleSelectConversation(key);
      openRailView("workspace");
    },
    [conversationId, handleSelectConversation, openRailView],
  );
  const railExtraViews: RailExtraView[] = [
    {
      key: "workspace",
      label: "Workspace",
      icon: <CodeOutlined />,
      node: <WorkspacePanel open={railShows("workspace")} conversationId={conversationId || null} headers={memoryHeaders} />,
    },
    {
      key: "files",
      label: "Files",
      icon: <FileTextOutlined />,
      node: (
        <FilesPanel
          open={railShows("files")}
          headers={memoryHeaders}
          scopeKey={requestProjectId ?? ""}
          projectLabel={memoryProjectLabel}
        />
      ),
    },
    {
      key: "memory",
      label: "Memory",
      icon: <BulbOutlined />,
      node: (
        <MemoryPanel
          open={railShows("memory")}
          headers={memoryHeaders}
          scopeKey={requestProjectId ?? ""}
          projectLabel={memoryProjectLabel}
        />
      ),
    },
    ...(signedInPerson
      ? [
          {
            key: "automations" as const,
            label: "Automations",
            icon: <ThunderboltOutlined />,
            node: (
              <AutomationsPanel open={railShows("automations")} conversationId={conversationId || null} headers={memoryHeaders}
                onDraft={setInputValue} />
            ),
          },
          {
            key: "lockbox" as const,
            label: "Lockbox",
            icon: <LockOutlined />,
            node: <LockboxPanel open={railShows("lockbox")} headers={memoryHeaders} chatTitles={chatTitles} />,
          },
        ]
      : []),
  ];
  const notRememberedIds = useMemo(
    () =>
      new Set(
        (conversations as Array<{ key: string; memory_extraction?: boolean }>)
          .filter((c) => c.memory_extraction === false)
          .map((c) => c.key),
      ),
    [conversations],
  );
  const conversationsRef = useRef(conversations);
  conversationsRef.current = conversations;
  // A new chat switched before its first message is not in the list yet: keep the choice until it is.
  const [rememberChoices, setRememberChoices] = useState<Record<string, boolean>>({});

  const handleSetRemembered = useCallback(
    async (key: string, remember: boolean) => {
      try {
        // A new chat can be switched before its first message: the server registers it under this agent and surface.
        await setConversationExtraction({ headers: memoryHeaders }, key, remember, {
          agentId: selectedAgentQualifiedId,
          surfaceId: selectedSurfaceId || DEFAULT_SURFACE_ID,
        });
        const conv = (conversationsRef.current as any[]).find((c) => c.key === key);
        if (conv) setConversation(key, { ...conv, memory_extraction: remember });
        setRememberChoices((prev) => ({ ...prev, [key]: remember }));
        message.success(
          remember
            ? "Memory is on for this chat again."
            : "I won't learn anything about you from this chat unless you ask me to remember something.",
        );
      } catch (error) {
        const info = chatTurnErrorFromUnknown(error);
        message.error(`That could not be changed. ${info.message}`);
      }
    },
    [memoryHeaders, setConversation, selectedAgentQualifiedId, selectedSurfaceId],
  );
  const activeRemembered = rememberChoices[activeConversationKey] ?? !notRememberedIds.has(activeConversationKey);
  // The header row names the chat by its list title (the list labels an untitled chat
  // "New Chat"). A chat not in the list yet is "New Chat" until it has messages; one
  // opened from a message search outside the list reads "Conversation".
  const activeTitle = useMemo(
    () => (conversations as Array<{ key?: string; label?: string }>).find((c) => c.key === activeConversationKey)?.label ?? null,
    [conversations, activeConversationKey],
  );
  const headerTitle = activeTitle || (throttledMessages.length > 0 ? "Conversation" : "New Chat");

  // ─────────────────────────────────────────────────────────────────────────────
  // SIDE EFFECTS
  // ─────────────────────────────────────────────────────────────────────────────

  /**
   * Auto-rename conversation title with first user message — demo_chat only.
   * Other surfaces (e.g. openai_compat) keep the registry default ("New Chat")
   * until the user renames manually.
   *
   * Send titles from the outgoing text for that conversation id. Untitled
   * history hydrates from the unthrottled store only after it belongs to
   * this chat. PATCH is per id: wait until that conversation has been in
   * flight (agent_turn claimed it) and is idle. A sibling stream does not
   * block or overwrite another title.
   */
  const pendingTitlesRef = useRef<Map<string, string>>(new Map());
  const seenInFlightRef = useRef<Set<string>>(new Set());

  const applyAutoTitle = (key: string, content: string) => {
    const currentConv = conversations.find((c: any) => c.key === key);
    const named = conversations.filter((c: any) => c.key !== key).map((c: any) => shortTitle(String(c.label || "").trim()));
    const title = autoTitleFromUserText(mentionsLast(content, named));
    if (!title) return;
    if (currentConv) {
      setConversation(key, { ...currentConv, label: title });
    }
    updatedTitlesRef.current.add(key);
    pendingTitlesRef.current.set(key, title);
  };

  useEffect(() => {
    const surface = selectedSurfaceId.trim() || DEFAULT_SURFACE_ID;
    if (surface !== DEFAULT_SURFACE_ID) return;

    const content = firstUserMessageText(storeMessages);
    const currentConv = conversations.find((c: any) => c.key === activeConversationKey);
    const canSetNewTitle = shouldQueueAutoTitle({
      storeReadyKey,
      activeKey: activeConversationKey,
      label: currentConv?.label,
      alreadyUpdated: updatedTitlesRef.current.has(activeConversationKey),
      hasUserMessage: Boolean(content),
    });
    if (!canSetNewTitle) {
      return;
    }
    applyAutoTitle(activeConversationKey, content);
  }, [
    storeMessages,
    activeConversationKey,
    storeReadyKey,
    conversations,
    selectedSurfaceId,
    setConversation,
    updatedTitlesRef,
  ]);

  useEffect(() => {
    for (const id of inFlightConversationIds) {
      seenInFlightRef.current.add(id);
    }
    const toFlush = pendingTitlesToFlush({
      pending: pendingTitlesRef.current,
      inFlightIds: inFlightConversationIds,
      seenInFlight: seenInFlightRef.current,
    });
    if (toFlush.length === 0) return;
    for (const { key, title } of toFlush) {
      pendingTitlesRef.current.delete(key);
      persistConversationTitle(key, title);
    }
    refreshConversationList();
  }, [inFlightConversationIds, persistConversationTitle, refreshConversationList]);

  // A list that arrives while a message is being written does not move the person to another conversation.
  const writing = Boolean(inputValue.trim()) || attachmentList.length > 0 || draftUploads.length > 0;
  useEffect(() => {
    if (writing) keepOpenConversation();
  }, [writing, keepOpenConversation]);

  // ─────────────────────────────────────────────────────────────────────────────
  // EVENT HANDLERS
  // ─────────────────────────────────────────────────────────────────────────────

  /** The model settings the running turn started with. */
  const turnOverridesRef = useRef<string>("");
  const showQueueError = (error: unknown) => {
    message.error(chatTurnErrorFromUnknown(error).message);
  };

  /**
   * Handles sending a chat message.
   * - Validates that there's content or attachments to send
   * - Packages attachments metadata with the message
   * - Clears input state after sending
   * - Blocks sending if user is not authenticated
   * - While a turn runs the message joins it, or with ``queue`` waits for a
   *   turn of its own; one that is refused comes back to the input
   */
  /** Conversations picked with @ since the last message; only those its text still names are sent. */
  const pickedMentionsRef = useRef<Mention[]>([]);
  const handleSend = (queue = false) => {
    // Block sending if user is not authenticated
    if (!isAuthenticated(auth)) {
      setShowAuthModal(true);
      return;
    }
    const trimmed = String(inputValue || "").trim();
    // Attachments validation is handled in ChatInputArea or here?
    // ChatInputArea checks for "uploading" status.
    // Here we check for empty content.
    if (!trimmed && attachmentList.length === 0) return;

    const surface = selectedSurfaceId.trim() || DEFAULT_SURFACE_ID;
    const currentConv = conversations.find((c: any) => c.key === activeConversationKey);
    if (
      surface === DEFAULT_SURFACE_ID &&
      shouldQueueAutoTitleFromSend({
        label: currentConv?.label,
        alreadyUpdated: updatedTitlesRef.current.has(activeConversationKey),
        hasUserMessage: Boolean(trimmed),
      })
    ) {
      applyAutoTitle(activeConversationKey, trimmed);
    }

    const mentions = mentionsIn(trimmed, pickedMentionsRef.current);
    pickedMentionsRef.current = [];
    const request = {
      ...(mentions.length > 0 ? { mentions: mentions.map((conversation_id) => ({ conversation_id })) } : {}),
      messages: [{
        role: "user",
        content: trimmed,
        ...(attachmentList.length > 0 ? {
          attachments: attachmentList.map(att => ({
            artifact_id: att.artifact_id,
            filename: att.filename,
            content_type: att.content_type,
            bytes: att.bytes
          }))
        } : {})
      }],
      ...requestContext
    };
    if (!isRequesting) {
      turnOverridesRef.current = JSON.stringify(requestOverrides ?? null);
      onRequest(request);
    } else {
      const attached = attachmentList;
      if (!queue && turnOverridesRef.current && turnOverridesRef.current !== JSON.stringify(requestOverrides ?? null)) {
        message.info("The running turn keeps the model and thinking it started with. Your change applies from the next turn.");
      }
      sendWhileRunning(request, queue).catch((error: unknown) => {
        message.error(chatTurnErrorFromUnknown(error).message);
        setInputValue((now) => now || trimmed);
        setAttachmentList((now) => (now.length > 0 ? now : attached));
      });
    }

    setInputValue("");
    setAttachmentList([]);
    setDraftUploads([]);
    setShowAttachments(false);
  };

  const handleLogout = () => {
    const idToken = readSsoTokens(SSO_TOKEN_PREFIX).id;
    const headers = buildHeaders();
    const redirectUri = appLogoutRedirectUri();
    markSignedOut(STORAGE_PREFIX);
    setSignedOut(true);
    logout();
    clearConversationCaches(CONVERSATION_STORAGE_PREFIX);
    void finishRemoteLogout({ headers, idToken, redirectUri });
  };

  // A service-account token or API key has no sign-in session of its own:
  // clear it here, and never end the browser's identity-provider session.
  const handleClearNonJwtAuth = () => {
    markSignedOut(STORAGE_PREFIX);
    setSignedOut(true);
    logout();
    clearConversationCaches(CONVERSATION_STORAGE_PREFIX);
  };

  const authModal = (
    <AuthModal
      open={showAuthModal}
      onCancel={() => setShowAuthModal(false)}
      auth={auth}
      setAuth={setAuth}
      tokenStoragePrefix={SSO_TOKEN_PREFIX}
    />
  );

  // ─────────────────────────────────────────────────────────────────────────────
  // RENDER: Signed-out landing (no chat shell, no leftover session UI)
  // ─────────────────────────────────────────────────────────────────────────────
  if (!authenticated) {
    return (
      <>
        <SignedOutPage
          variant={sessionExpired ? "expired" : signedOut ? "signed_out" : "welcome"}
          productLabel="Chat Explorer"
          logoSrc={`${import.meta.env.BASE_URL}images/Motet Identity Row - ${darkMode ? "KO" : "Black"}.svg`}
          isDarkMode={darkMode}
          onToggleDarkMode={() => setDarkMode(!darkMode)}
          onSsoLogin={handleSsoLogin}
          onOpenAuthModal={() => setShowAuthModal(true)}
        />
        {authModal}
      </>
    );
  }

  // ─────────────────────────────────────────────────────────────────────────────
  // RENDER: The address names an organization this sign-in is not in, or none yet
  // ─────────────────────────────────────────────────────────────────────────────
  if (pathOrganization?.status === "not_member") {
    return (
      <Layout className="app-shell" style={{ background: token.colorBgLayout, justifyContent: "center" }}>
        <NotInOrganizationPage named={pathOrganization.named} memberships={pathOrganization.memberships} />
      </Layout>
    );
  }
  // A bare /chat is being replaced by the organization's address: render nothing meanwhile.
  if (pathOrganization?.status === "missing") return null;

  // ─────────────────────────────────────────────────────────────────────────────
  // RENDER: Main application layout
  // ─────────────────────────────────────────────────────────────────────────────
  return (
    <RecordsFeedProvider headers={recordsHeaders} identity={authIdentityKey(auth)}>
      <Layout className={narrow ? "app-shell app-narrow" : "app-shell"} style={{ background: token.colorBgLayout }}>
        <ChatHeader
          token={token}
          auth={auth}
          userDisplayName={userDisplayName}
          userOrganizationName={userOrganizationName}
          userTenantId={userTenantId}
          onLogout={handleLogout}
          onOpenAuthModal={() => setShowAuthModal(true)}
          onClearNonJwtAuth={handleClearNonJwtAuth}
          darkMode={darkMode}
          setDarkMode={setDarkMode}
          watchEvents={watchEvents}
          setWatchEvents={setWatchEvents}
          showErrors={showErrors}
          setShowErrors={setShowErrors}
          showSurfaces={showSurfaces}
          setShowSurfaces={setShowSurfaces}
          costDisplay={costDisplay}
          onCostDisplayChange={setCostDisplay}
          projects={showProjectPicker ? availableProjects ?? [] : []}
          selectedProjectId={selectedProjectId}
          onSelectProjectId={selectProject}
          onOpenScopeSwitcher={refreshProjects}
          availableAgents={availableAgents}
          selectedAgentId={selectedAgentId}
          onSelectAgentId={handleSelectHeaderAgent}
          onOpenLockbox={() => openRailView("lockbox")}
          manageHref={userIsAdmin ? organizationBasePath("/manage", userTenantId || "") : null}
          onOpenSupport={auth.jwt && auth.jwt.trim().length > 20 && conversationId ? () => setSupportOpen(true) : undefined}
          devices={auth.jwt && auth.jwt.trim().length > 20 ? <DeviceStatus headers={memoryHeaders} /> : undefined}
          narrow={narrow}
        />

        <Layout style={{ background: token.colorBgLayout }}>
          {narrow && (!siderCollapsed || !rightSiderCollapsed) ? (
            <div
              className="rail-mask"
              aria-hidden
              onClick={() => {
                setSiderCollapsedState(true);
                setRightSiderCollapsedState(true);
              }}
            />
          ) : null}
          <LeftSidebar
            token={token}
            collapsed={siderCollapsed}
            setCollapsed={setSiderCollapsed}
            conversations={conversations}
            inFlightConversationIds={inFlightConversationIds}
            notRememberedIds={notRememberedIds}
            onSetRemembered={handleSetRemembered}
            onShowWorkspace={showWorkspaceFor}
            activeKey={activeConversationKey}
            onNewConversation={handleNewConversationWithAgent}
            onSelectConversation={handleSelectConversation}
            onRenameConversation={handleRenameConversation}
            onDeleteConversation={handleDeleteConversationWithOverrides}
            onDeleteAllConversations={handleDeleteAllConversationsWithOverrides}
            onRefreshConversationList={refreshConversationList}
            listError={conversationListError}
            onDismissListError={dismissConversationListError}
            searchHeaders={signedInPerson ? memoryHeaders : undefined}
            surfaceChoices={surfaceFilterShown(showSurfaces, selectedSurfaceId) ? surfaceChoices : undefined}
            selectedSurfaceId={selectedSurfaceId || DEFAULT_SURFACE_ID}
            onSelectSurfaceId={selectSurface}
          />

          {/* The reading area is the container surface; the rails stay on the page background. */}
          <Content className="content" style={{ background: token.colorBgContainer }}>
            <div className="conversation-pane">
              <div className="conversation-header">
                {narrow ? (
                  <Button
                    type="text"
                    className="conversation-header-rail-button"
                    aria-label="Conversations"
                    aria-expanded={!siderCollapsed}
                    icon={<MenuOutlined />}
                    onClick={() => setSiderCollapsed(!siderCollapsed)}
                  />
                ) : null}
                <div className="conversation-header-title">
                  <Text strong className="conversation-header-name" ellipsis={{ tooltip: headerTitle }}>
                    {headerTitle}
                  </Text>
                  {startedFrom ? (
                    startedFrom.exists === false ? (
                      <Text type="secondary" style={{ fontSize: 12 }}>From a deleted chat</Text>
                    ) : (
                      <Button
                        type="link"
                        size="small"
                        className="conversation-header-origin"
                        title={startedFrom.title ?? undefined}
                        onClick={() => openConversationWithTurnAgent(startedFrom.conversation_id, {
                          title: startedFrom.title ?? undefined,
                        })}
                      >
                        From “{startedFrom.title || "another chat"}”
                      </Button>
                    )
                  ) : null}
                  {thinkingState && (
                    <Badge
                      status="processing"
                      text={
                        <Space size="small">
                          <Spin size="small" />
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            {thinkingState.charAt(0) + thinkingState.slice(1).toLowerCase()}
                          </Text>
                        </Space>
                      }
                    />
                  )}
                </div>
                {/* On a phone a tap would leave the tooltip open; the toast says what changed. */}
                <Tooltip
                  title={
                    narrow
                      ? undefined
                      : activeRemembered
                      ? "Remembering this chat. Turn off to keep what you say here out of your memory"
                      : "Not remembered: nothing from this chat is added to your memory. Turn on to remember it"
                  }
                >
                  <Button
                    type="text"
                    className={activeRemembered ? "conversation-memory-toggle" : "conversation-memory-toggle conversation-memory-off"}
                    aria-label="Remember this chat"
                    aria-pressed={activeRemembered}
                    icon={activeRemembered ? <BulbOutlined /> : <BulbOffOutlined />}
                    onClick={() => void handleSetRemembered(activeConversationKey, !activeRemembered)}
                  >
                    {activeRemembered ? null : (
                      <span className="conversation-memory-label" aria-hidden>
                        Not remembered
                      </span>
                    )}
                  </Button>
                </Tooltip>
                {narrow ? (
                  <Button
                    type="text"
                    className="conversation-header-rail-button"
                    aria-label={railActivityDot ? "Side panel, a turn is running" : "Side panel"}
                    aria-expanded={!rightSiderCollapsed}
                    icon={
                      <Badge dot={railActivityDot} offset={[2, 0]}>
                        <AppstoreOutlined />
                      </Badge>
                    }
                    onClick={() => setRightSiderCollapsed(!rightSiderCollapsed)}
                  />
                ) : null}
              </div>
              <div className="chat-container">
                {historyError ? (
                  <TurnErrorNotice
                    error={historyError}
                    title="This conversation could not be loaded"
                    onRetry={reloadHistory}
                    retryLabel="Retry loading this conversation"
                    alwaysOfferRetry
                    style={{ marginBottom: 12 }}
                  />
                ) : null}
                <ChatThread
                  items={bubbleListItems}
                  hasOlder={hasOlderHistory}
                  loadingOlder={loadingOlderHistory}
                  olderError={olderHistoryError}
                  onLoadOlder={loadOlderHistory}
                />
                <ApprovalNotice
                  headers={memoryHeaders}
                  conversationId={conversationId}
                  turnKey={bubbleListItems.length}
                  onResumed={reloadHistory}
                  onFollow={followResumedTurn}
                  chats={conversations}
                  onOpenChat={(id, title) => openConversationWithTurnAgent(id, { title })}
                />
                <KeepAwakeEndedNotice
                  headers={memoryHeaders}
                  conversationId={conversationId}
                  turnKey={bubbleListItems.length}
                />
                <BackgroundCalls count={backgroundCalls} />
                <QueuedMessages
                  queue={messageQueue}
                  onSendNow={(id) => sendQueuedNow(id).catch(showQueueError)}
                  onEdit={(id, text) => editQueued(id, text).catch(showQueueError)}
                  onDelete={(id) => deleteQueued(id).catch(showQueueError)}
                />
                <ChatInputArea
                  mentionRows={conversations as MentionRow[]}
                  conversationId={activeConversationKey}
                  onMention={(picked) => { pickedMentionsRef.current = [...pickedMentionsRef.current, picked]; }}
                  token={token}
                  compact={narrow}
                  inputValue={inputValue}
                  setInputValue={setInputValue}
                  isRequesting={isRequesting}
                  onSend={() => handleSend()}
                  onQueue={() => handleSend(true)}
                  onStop={stopRequest}
                  showAttachments={showAttachments}
                  setShowAttachments={setShowAttachments}
                  fileCardList={fileCardList}
                  draftUploads={draftUploads}
                  setDraftUploads={setDraftUploads}
                  handleUpload={handleUpload}
                  attachmentsRef={attachmentsRef}
                  disabled={!authenticated}
                  availableModels={availableModels}
                  selectedModelProvider={String(requestOverrides?.model_provider || "")}
                  selectedModelName={String(requestOverrides?.model_name || "")}
                  onSelectModel={(provider, modelName) => {
                    setOverrides((prev) => {
                      const next = {
                        ...(prev || {}),
                        model_provider: provider || "",
                        model_name: modelName || "",
                      };
                      if (treatsThinkingAsAlwaysOn(next.model_provider, next.model_name)) {
                        next.enable_thinking = true;
                        next.reasoning_effort = "max";
                      }
                      return next;
                    });
                  }}
                  enableThinking={!!overrides?.enable_thinking}
                  onEnableThinking={(v) => {
                    setOverrides((prev) => ({ ...(prev || {}), enable_thinking: v }));
                  }}
                  reasoningEffort={(overrides?.reasoning_effort as ReasoningEffort) || "medium"}
                  onReasoningEffortChange={(v) => {
                    setOverrides((prev) => ({ ...(prev || {}), reasoning_effort: v || "medium" }));
                  }}
                  turnCostUsd={costDisplay.turn ? turnCostUsd : null}
                  conversationCostUsd={costDisplay.conversation ? conversationCostUsd : null}
                  historySent={costDisplay.history ? turnHistorySent : null}
                  onAttachmentsChange={(info) => {
                    const nextUids = new Set(info.fileList.map((f: any) => f.uid));
                    setDraftUploads((prev) => prev.filter((d) => nextUids.has(d.uid)));
                    setAttachmentList((prev) => {
                      const removed = prev.filter((a) => !nextUids.has(a.artifact_id));
                      for (const r of removed) {
                        removeBlobUrl(r.artifact_id);
                        deleteArtifactBestEffort(r.artifact_id);
                      }
                      return prev.filter((a) => nextUids.has(a.artifact_id));
                    });
                  }}
                />
              </div>
            </div>
          </Content>

          <RightSidebar
            token={token}
            narrow={narrow}
            collapsed={rightSiderCollapsed}
            view={railView}
            onSelectView={selectRailView}
            extraViews={railExtraViews}
            reasoningPanels={reasoningPanels}
            selectedAgentId={selectedAgentQualifiedId}
            selectedAgentName={selectedAgentDisplayName}
            eventBus={eventBus}
            errors={eventErrors}
            watchEventsEnabled={watchEvents}
            showErrorsEnabled={showErrors}
            isRequesting={isRequesting}
            hasAssistantReply={hasAssistantReply}
            showAgentCost={costDisplay.agent}
          />
        </Layout>
      </Layout>

      {authModal}
      <SupportDialog
        open={supportOpen}
        onClose={() => setSupportOpen(false)}
        headers={memoryHeaders}
        conversationId={conversationId}
      />
      <Modal
        title={previewLaunch.state === "waking" ? "Waking the preview" : "Opening the preview"}
        open={previewLaunch.state !== "idle"}
        footer={null}
        closable={previewLaunch.state === "failed"}
        onCancel={() => window.location.assign(window.location.pathname)}
      >
        {previewLaunch.state === "waking" || previewLaunch.state === "opening" ? (
          <Spin />
        ) : (
          previewLaunch.error && <TurnErrorNotice error={previewLaunch.error} title="The preview did not open" />
        )}
      </Modal>
      <RenameModal
        open={showRenameModal}
        onCancel={() => setShowRenameModal(false)}
        onOk={handleRenameSubmit}
            value={renameValue}
        onChange={setRenameValue}
      />
    </RecordsFeedProvider>
  );
}

/**
 * Root App component.
 * Manages theme state (dark/light mode) and provides it to the entire app via ConfigProvider.
 * This outer component exists because theme configuration must be set before ConfigProvider
 * renders, so we can't use useToken() here — that's why we have the inner AppContent.
 */
function App() {
  const [darkMode, setDarkMode] = useState<boolean>(() => {
    const saved = localStorage.getItem(storageKey("dark_mode"));
    return saved ? JSON.parse(saved) : true;
  });

  // Persist dark mode
  useEffect(() => {
    localStorage.setItem(storageKey("dark_mode"), JSON.stringify(darkMode));
  }, [darkMode]);

  return (
    <ConfigProvider 
      theme={{ 
        token: { colorPrimary: "#1677ff" },
        algorithm: darkMode ? theme.darkAlgorithm : theme.defaultAlgorithm,
        components: {
          Card: {
            colorBgContainer: darkMode ? '#141414' : '#ffffff',
          },
          Layout: {
            headerBg: darkMode ? '#141414' : '#ffffff',
            bodyBg: darkMode ? '#000000' : '#f5f5f5',
          },
        },
      }}
    >
      <AppContent darkMode={darkMode} setDarkMode={setDarkMode} />
    </ConfigProvider>
  );
}

export default App;
