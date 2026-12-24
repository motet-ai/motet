/**
 * Motet - Chat Explorer - Motet Chat Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Core chat integration hook that bridges Ant Design X's useXChat with the
 *     Motet AI backend. Handles the complete chat lifecycle:
 *
 *     Message Flow:
 *     1. User calls onRequest with message content
 *     2. MotetChatProvider sends SSE request to /api/v1/chat
 *     3. Streaming tokens update messages array
 *     4. useThrottle limits UI updates to prevent jank (50ms)
 *     5. useChatProcessing extracts Reasoning Chain metadata
 *     6. bubbleListItems transforms messages into Bubble.List format
 *
 *     Features:
 *     - Streaming message updates via SSE
 *     - 50ms throttling to prevent excessive re-renders
 *     - Reasoning Chain extraction for reasoning visualization
 *     - The lockbox card for a tool call that needs the person's own
 *       account or token (Connect, Allow or Reconnect)
 *     - Attachment preview prefetching for images
 *     - Markdown + Mermaid rendering for assistant responses
 *     - One assistant bubble per turn: spawn children are compact cards
 *       (title and thinking) that open the isolated child conversation.
 *       In-thread peer agents (expert-panel, roundtable) are speaker blocks
 *       with name, thinking, and full reply. The turn's agent and each
 *       speaker open with a header row inside the bubble (TurnHeader): the
 *       agent's badge, its name and the thinking control on one line, the
 *       thinking text full width below. Bubbles carry no avatar, and the
 *       agent's reply is plain text (borderless) across 90% of the width; the
 *       person's own messages are the right-aligned, filled bubbles.
 *       Thinking stays in the bubble, not the parent right rail. The selected chat agent's thinking and
 *       synthesis follow below them. Opening a spawn child while the parent
 *       turn is live projects that child's stream so thinking and tool steps
 *       update in both conversations.
 *     - A thinking block stays closed until the reader opens it. It reads
 *       "Thinking..." until its agent's part of the turn ends, then
 *       "Thought for Ns" ("Done thinking" when no time was stored).
 *     - Option A: loads history from GET /api/v1/conversations/:id when
       switching conv (not on JWT refresh, not on every SSE token)
 *     - History is applied only after useXChat's per-conversation store has
 *       switched; writing earlier lands in the previous chat and the selected
 *       thread stays empty
 *     - Reloaded history groups consecutive attributed assistants from one
 *       user turn into a single bubble (same nested layout as live; thinking
 *       restored when the history item stored thinking_text)
 *     - A conversation whose stored rows cannot be read fails to load
 *       (code record_unreadable) and shows the load error, not empty history
 *     - Markdown + Mermaid rendering for all assistant bubbles (including during streaming)
 *     - Explicit Continue after max_iterations / max_model_calls budget stops (issue #188)
 *     - A failed turn (meta.error from the reducer) renders as a notice
 *       below whatever was streamed, not as the agent's reply; a turn that
 *       failed before any output shows only the notice. Retryable failures
 *       offer Retry, which drops the failed exchange from the thread and
 *       resends the last user message through the normal send path.
 *     - History is paged: opening a conversation reads its newest page of
 *       turns; loadOlderHistory puts the page before the oldest shown ahead
 *       of the thread (hasOlderHistory, loadingOlderHistory,
 *       olderHistoryError), and a reload reads as many pages as are shown.
 *     - History GET failures surface as historyError with reloadHistory;
 *       a conversation the server has never seen loads as a new empty chat
 *     - Stop: the reply keeps its text and is marked "Stopped"; its cost is
 *       the conversation rollup after the stop minus the rollup when the turn
 *       was sent (stoppedTurnCostUsd), because the closed stream never
 *       delivers the end event that carries the turn cost
 *     - A dropped connection does not stop the turn: the provider reattaches
 *       to it after the last frame id and the reply keeps rendering; when
 *       that fails for about a minute the reply ends with a stream_lost
 *       notice (no Retry, since the turn is still running on the server)
 *
 * Dependencies:
 *     - @ant-design/x-sdk: useXChat for chat state management
 *     - @ant-design/x: FileCard for attachments, Think for in-bubble thinking traces
 *     - MotetChatProvider: SSE streaming provider
 *     - useThrottle: Limits update frequency
 *     - useChatProcessing: Extracts metadata from messages
 *     - TurnErrorNotice: failure notice with Retry
 *     - A notice for each MCP server an agent reached for that the
 *       organization has not installed (``mcp_not_installed``), linking to
 *       Manage's gallery
 *     - A notice when a call was refused at the organization's seat budget
 *       (``seat_budget_full``)
 *     - KeepRunningCard: the card the agent's ask to keep a workspace
 *       running draws (``keep_awake_offer``), whose buttons keep it running
 *       as the person
 *
 * Usage:
 *     const { bubbleListItems, onRequest, isRequesting } = useMotetChat(
 *       auth, conversationId, activeConversationKey, imageBlobUrls,
 *       ensureImagePreview, videoStreamUrls, ensureVideoSource, darkMode,
 *       overrides, agentId, surfaceId, availableAgents,
 *       authorizedMessages, openOAuthPopup
 *     );
 *
 * Notes:
 *     - bubbleListItems keys must be stable across renders (avoid Date.now())
 *     - Image previews are prefetched when attachments appear in messages
 *     - A turn's ``auth_required`` is rendered inline as the lockbox card
 *       (LockboxCard), under what the agent said when it said anything;
 *       a turn that stops for it keeps its row (replyVisibility.ts)
 *     - A question a running call's MCP server asks the person
 *       (``meta.serverQuestions``) is rendered inline as ServerQuestionCard
 *     - One assistant bubble per turn; spawn-child cards open the child
 *       conversation; peer speakers stay in this thread; then the selected
 *       agent's thinking and synthesis
 *     - useXChat keeps conversationKey and the message store one/two frames
 *       behind the activeConversationKey prop; do not setMessages until the
 *       store identity has caught up. A send whose store is not ready starts
 *       the owner SSE only and plants the user row when that store appears.
 *       Throttle snaps on storeReadyKey so a mid-turn switch does not paint
 *       the previous chat's agents onto the new rail. Each conversation
 *       keeps its own SSE. Leaving mid-turn keeps reducing that owner
 *       stream; a send in another chat does not replace it. Coming back
 *       overlays that chat's in-flight assistant until end. The composer
 *       is busy only for the visible conversation (or a spawn child of an
 *       active parent).
 *     - followResumedTurn (the approval card, after a decision) shows the
 *       turn the approval resumed under its own task as it runs: its frames
 *       continue the reply it paused in, in the conversation's live slot,
 *       with Stop and the busy composer as for a turn sent here.
 *     - sendWhileRunning sends a message while a turn runs: it joins that
 *       turn, whose stream then shows it (threadRows splits the reply
 *       there), or waits in the queue (useMessageQueue). When a turn ends
 *       and another starts after it (a queued message's, or one the turn
 *       had not read), the thread gets a new reply row and follows that
 *       turn's task. A message that joined a turn this page was not showing
 *       reloads the history once that turn ends.
 *     - reloadHistory (the approval card when a resumed turn cannot be
 *       followed, or a retry after a failed read) marks its conversation:
 *       that read's history replaces the shown rows, the live stream's
 *       included, once no turn of the conversation is in flight.
 */
import React, { useMemo, useEffect, useRef, useCallback, useState } from "react";
import { useXChat } from "@ant-design/x-sdk";
import { FileCard, Think } from "@ant-design/x";
import { MotetChatProvider, type ChatMessage, type ChatInput, type ChatOutput } from "../chatProvider";
import { TurnErrorNotice } from "../components/TurnErrorNotice";
import { LockboxCard } from "../components/LockboxCard";
import { ServerQuestionCard } from "../components/ServerQuestionCard";
import { KeepRunningCard } from "../components/KeepRunningCard";
import { NewChatCard } from "../components/NewChatCard";
import {
  backgroundCallCount, type KeepAwakeOffer, type ServerQuestion, assistantTurnSlices, assistantTranscriptTurnSlice, spawnCardsForTurn,
  peerSpeakerSlices, type FileCitation, type TurnCitation, isBudgetStopReason, formatThinkingTitle,
  CONTINUE_AFTER_BUDGET_USER_MESSAGE, knownCostUsd, turnErrorOf, chatTurnErrorFromUnknown, type AssistantTurnSlice,
  type ChatTurnError, type SpawnChildCard, getConversation, getConversationPages, getConversationCost,
  getConversationCostSummary, mapHistoryToMessages, openFileInNewTab, settleStoppedTurnCost, startConversationFrom,
  type ConversationOffer, type ConversationStartedChat, type ConversationStartedFrom,
  type ConversationCostSummary, joinedMessagesOf, MotetApiError, sendQueuedMessage,
} from "@motet/client";
import { useLiveTurns, useThrottle } from "@motet/react";
import {
  MediaRenderer,
  TurnSources,
  renderMarkdownWithMermaid,
  inferFileCardProps,
  type AttachmentState,
  type AuthState,
  organizationBasePath,
  readTabOrganization,
} from "@motet/ui-common";
import { useChatProcessing } from "./useChatProcessing";
import { lastTurnFailed, planTurnRetry } from "./turnRetry";
import { inboxNote, threadRows } from "./threadRows";
import { useMessageQueue } from "./useMessageQueue";
import { buildHeaders } from "./useAuth";
import {
  shouldApplyHistory,
  shouldFetchConversationHistory,
  messageInfosHaveAgentStreams,
  messageInfosHaveStreamingAssistant,
  messageInfosHaveToolExecutions,
  messageInfosHaveToolSummaries,
  shouldClearLiveTurn,
  shouldKeepLiveStreamOverHistory,
  shouldWriteSendToStore,
  historyHasUnseenTurn,
} from "./conversationHistoryApply";
import { hasAssistantThinkingMeta, isAssistantRowShown, isStoppedReply, showsReplyWithSignIn } from "./replyVisibility";

function spawnCardThinking(
  card: SpawnChildCard,
  childSlices: AssistantTurnSlice[]
): { text: string; complete: boolean; ms?: number } {
  const slice = childSlices.find(
    (s) =>
      (!!card.agent_id && s.agentKey === card.agent_id) ||
      s.childConversationId === card.child_conversation_id
  );
  const text = (slice?.thinkingText || card.thinking_text || "").trim();
  return { text, complete: slice ? slice.thinkingComplete : true, ms: slice?.thinkingMs ?? card.thinking_ms };
}

/**
 * Thinking trace in a reply: closed until the reader opens it (it streams in
 * while open), titled "Thinking..." until the agent's part of the turn ends,
 * then by how long it thought. Thinking arrives in a burst per model call,
 * so opening it on its own would only flash.
 */
function ThinkBlock({ text, complete, ms }: { text: string; complete: boolean; ms?: number }): React.ReactElement | null {
  if (!text) return null;
  return (
    <div className="assistant-turn-thinking">
      <Think
        title={complete ? formatThinkingTitle(ms) : "Thinking..."}
        loading={!complete}
        defaultExpanded={false}
      >
        {text}
      </Think>
    </div>
  );
}

/**
 * The top of an agent's part of a turn: its badge, its name and its thinking
 * control on one line; open thinking runs the full width below (App.css lays
 * the row out as a grid).
 */
function TurnHeader({ slice }: { slice: AssistantTurnSlice }): React.ReactElement {
  return (
    <div className="assistant-turn-header">
      {buildAgentAvatar(slice.agentName, slice.agentKey)}
      <span className="assistant-turn-header-name">{slice.agentName}</span>
      <ThinkBlock text={slice.thinkingText} complete={slice.thinkingComplete} ms={slice.thinkingMs} />
    </div>
  );
}

/** Stable color from agent key for per-agent avatars. */
function colorFromAgentKey(agentKey: string): string {
  let hash = 0;
  for (let i = 0; i < agentKey.length; i += 1) {
    hash = (hash * 31 + agentKey.charCodeAt(i)) | 0;
  }
  const hue = Math.abs(hash) % 360;
  return `hsl(${hue} 70% 42%)`;
}

function initialsFromAgentName(agentName: string): string {
  const words = agentName
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  if (words.length === 0) return "AI";
  if (words.length === 1) return words[0].slice(0, 2).toUpperCase();
  return `${words[0][0] || ""}${words[1][0] || ""}`.toUpperCase();
}

function appendLocalUserIfMissing(
  current: unknown[],
  user: ChatMessage
): unknown[] {
  const infos = Array.isArray(current) ? [...current] : [];
  const last = infos[infos.length - 1] as { message?: ChatMessage; role?: string } | undefined;
  const lastMsg = (last?.message || last) as ChatMessage | undefined;
  if (lastMsg?.role === "user" && String(lastMsg.content || "") === String(user.content || "")) {
    return infos;
  }
  infos.push({
    id: "local-user-seed",
    message: { ...user, role: "user", status: "success" },
    status: "success",
  });
  return infos;
}

/** The thread's last reply (the one a resumed turn continues), or null. */
function lastAssistantMessage(current: unknown[]): ChatMessage | null {
  for (let i = current.length - 1; i >= 0; i -= 1) {
    const row = current[i] as { message?: ChatMessage; role?: string } | undefined;
    const msg = (row?.message || row) as ChatMessage | undefined;
    if (msg && msg.role === "assistant") return msg;
  }
  return null;
}

function withLiveAssistant(
  current: unknown[],
  assistant: ChatMessage
): Array<{ id: string; message: ChatMessage; status: "updating" | "success" }> {
  const infos = Array.isArray(current) ? [...current] : [];
  const status = assistant.status === "success" || assistant.status === "error" ? "success" : "updating";
  const next = { ...assistant, status } as ChatMessage;
  for (let i = infos.length - 1; i >= 0; i -= 1) {
    const row = infos[i] as { id?: string; message?: ChatMessage; role?: string };
    const msg = row?.message || row;
    if (msg && (msg as ChatMessage).role === "assistant") {
      infos[i] = {
        id: String(row.id || `live-assistant-${i}`),
        message: next,
        status,
      };
      return infos as Array<{ id: string; message: ChatMessage; status: "updating" | "success" }>;
    }
  }
  infos.push({
    id: "live-assistant",
    message: next,
    status,
  });
  return infos as Array<{ id: string; message: ChatMessage; status: "updating" | "success" }>;
}

function buildAgentAvatar(agentName: string, agentKey: string): React.ReactNode {
  return (
    <div
      title={agentName}
      style={{
        width: 24,
        height: 24,
        borderRadius: "50%",
        background: colorFromAgentKey(agentKey),
        color: "#fff",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        fontSize: 10,
        fontWeight: 700,
        letterSpacing: 0.2,
        userSelect: "none"
      }}
    >
      {initialsFromAgentName(agentName)}
    </div>
  );
}

/**
 * React hook for integrating Motet AI chat with Ant Design X components.
 *
 * @param auth - Auth state for constructing request headers
 * @param conversationId - Current conversation ID for API calls
 * @param activeConversationKey - Active conversation key for SDK state
 * @param imageBlobUrls - Cached blob URLs for image previews
 * @param ensureImagePreview - Function to fetch image previews
 * @param videoStreamUrls - Cached tokenized stream URLs for video playback (ADR-0118)
 * @param ensureVideoSource - Function to mint playback/stream URLs for videos
 * @param darkMode - Whether dark mode is enabled (affects styling)
 * @param overrides - Model/behavior overrides
 * @param agentId - Selected qualified agent id for requests
 * @param surfaceId - Selected surface/channel id for conversation registry (ADR-0083)
 * @param availableAgents - Registry list (for reasoning sidebar display names)
 * @param authorizedMessages - Map of messages that completed OAuth
 * @param openOAuthPopup - Function to open OAuth popup
 * @param onOpenConversation - Open an isolated spawn-child conversation (id + title)
 * @param onConversationTurnAgent - Follow-up agent for the opened conversation
 * @param onStartedConversation - Open a chat a new-chat card created
 */
export function useMotetChat(
  auth: AuthState,
  conversationId: string,
  activeConversationKey: string,
  imageBlobUrls: Map<string, string>,
  ensureImagePreview: (id: string) => Promise<string | undefined>,
  videoStreamUrls: Map<string, string>,
  ensureVideoSource: (id: string) => Promise<string | undefined>,
  darkMode: boolean,
  overrides: any,
  agentId: string,
  surfaceId: string,
  availableAgents: Array<{ qualified_id: string; display_name?: string }>,
  authorizedMessages: Map<string, { serviceId: string; displayName: string }>,
  openOAuthPopup: (endpoint: string, serviceId: string, messageId: string, conversationId?: string) => void,
  onOpenConversation?: (conversationId: string, opts?: { title?: string; agentId?: string }) => void,
  onConversationTurnAgent?: (conversationId: string, turnAgentId: string | null) => void,
  onStartedConversation?: (conversationId: string, opts?: { title?: string; agentId?: string }) => void
) {
  // ─────────────────────────────────────────────────────────────────────────────
  // SETUP: Provider and request context
  // ─────────────────────────────────────────────────────────────────────────────

  // Create singleton MotetChatProvider for SSE streaming
  const provider = useMemo(() => new MotetChatProvider(), []);

  // Open a cited file in a new tab at its page, fetched with this session's auth.
  const openCitation = useCallback(
    async (citation: FileCitation) => {
      try {
        await openFileInNewTab({ headers: buildHeaders(auth) }, citation.api_path, { file: citation.file, page: citation.page });
      } catch (error) {
        console.warn("open_citation_failed", citation.artifact_id, error);
      }
    },
    [auth],
  );
  provider.displayConversationKey = activeConversationKey;

  // Build request context with current auth and settings (surface_id for conversation registry)
  const requestContext = useMemo(() => ({
    headers: buildHeaders(auth),
    overrides,
    conversation_id: conversationId,
    surface_id: (surfaceId || "").trim() || "demo_chat",
    agent_id: (agentId || "").trim() || "core.default",
  }), [auth, overrides, conversationId, agentId, surfaceId]);

  // ─────────────────────────────────────────────────────────────────────────────
  // CHAT STATE: Messages and streaming status
  // ─────────────────────────────────────────────────────────────────────────────

  // Core chat hook from Ant Design X SDK
  const { messages, onRequest, isRequesting: sdkIsRequesting, setMessages } = useXChat<ChatMessage, ChatMessage, ChatInput, ChatOutput>({
    provider,
    conversationKey: activeConversationKey,
  });
  const live = useLiveTurns(provider.liveTurns);
  const isRequesting = sdkIsRequesting || live.isBusy(activeConversationKey);
  /** Conversation cost rollup when each conversation's latest turn was sent. */
  const turnCostBaselinesRef = useRef<Map<string, Promise<ConversationCostSummary | null>>>(new Map());
  /** Cost of a conversation's latest turn when the user stopped it. */
  const [stoppedTurnCosts, setStoppedTurnCosts] = useState<Map<string, number>>(() => new Map());
  // Stop button: cancel the turn's task on the server, mark the reply stopped,
  // close the stream, then price the turn from the conversation rollup.
  const stopRequest = useCallback(() => {
    const cid = String(conversationId || "").trim();
    if (!provider.stopConversation(cid)) return;
    const baselinePromise = turnCostBaselinesRef.current.get(cid);
    if (!baselinePromise) return;
    const superseded = () => turnCostBaselinesRef.current.get(cid) !== baselinePromise;
    void (async () => {
      const baseline = await baselinePromise;
      const cost = await settleStoppedTurnCost({
        baseline,
        fetchSummary: () => getConversationCostSummary({ headers: buildHeaders(authRef.current) }, cid),
        onSummary: (summary) => {
          if (activeConversationKeyRef.current === cid && summary.costUsd != null) {
            setConversationCostUsd(summary.costUsd);
          }
        },
        isCancelled: superseded,
      });
      if (cost == null || superseded()) return;
      setStoppedTurnCosts((prev) => new Map(prev).set(cid, cost));
    })();
  }, [provider, conversationId]);
  const pendingLocalUsersRef = useRef<Map<string, ChatMessage>>(new Map());

  /** A turn of ``cid`` starts: price it from here if the person stops it. */
  const noteTurnStart = useCallback((cid: string) => {
    turnCostBaselinesRef.current.set(
      cid,
      getConversationCostSummary({ headers: buildHeaders(authRef.current) }, cid),
    );
    setStoppedTurnCosts((prev) => {
      if (!prev.has(cid)) return prev;
      const next = new Map(prev);
      next.delete(cid);
      return next;
    });
  }, []);

  const requestOnOwnerStore = useCallback(
    (params: Partial<ChatInput>) => {
      const cid = String(params.conversation_id || activeConversationKeyRef.current || "").trim();
      const payload = { ...params, conversation_id: cid };
      if (cid) noteTurnStart(cid);
      if (shouldWriteSendToStore(storeReadyKeyRef.current, cid)) {
        onRequest(payload);
        return;
      }
      const last = payload.messages?.[payload.messages.length - 1];
      pendingLocalUsersRef.current.set(cid, {
        role: "user",
        content: last?.content || "",
        status: "success",
        attachments: last?.attachments,
      });
      provider.startOwnerStream(payload as ChatInput);
    },
    [onRequest, provider, noteTurnStart]
  );

  /** Issue #188: Continue after budget stop — new turn, fresh budget (not resume). */
  const continueAfterBudget = useCallback(() => {
    if (isRequesting) return;
    requestOnOwnerStore({
      messages: [
        {
          role: "user",
          content: CONTINUE_AFTER_BUDGET_USER_MESSAGE,
        },
      ],
      continue_after_budget: true,
      ...requestContext,
    });
  }, [isRequesting, requestOnOwnerStore, requestContext]);

  /** The person's click on a new-chat card: create the chat, send the brief there when it is to be done, open it. */
  const startNewChat = useCallback(
    async (originalId: string, offer: ConversationOffer, brief: string) => {
      const made = await startConversationFrom({ headers: buildHeaders(authRef.current) }, originalId, {
        offer_id: offer.offer_id,
        title: offer.title,
        brief,
        mode: offer.mode,
      });
      setStartedChats((prev) => ({
        ...prev,
        [originalId]: {
          ...prev[originalId],
          [offer.offer_id]: { offer_id: offer.offer_id, conversation_id: made.conversation_id, exists: true },
        },
      }));
      if (offer.mode === "do" && made.created) {
        requestOnOwnerStore({
          messages: [{ role: "user", content: brief }],
          ...requestContext,
          conversation_id: made.conversation_id,
          agent_id: made.agent_id || requestContext.agent_id,
        });
      }
      onStartedConversation?.(made.conversation_id, { title: offer.title, agentId: made.agent_id ?? undefined });
    },
    [requestOnOwnerStore, requestContext, onStartedConversation]
  );

  // Keep latest setMessages in a ref so the load-history effect can call it after async fetch without needing it in deps (avoids duplicate GET when setMessages ref changes each render).
  const setMessagesRef = useRef(setMessages);
  setMessagesRef.current = setMessages;
  const isRequestingRef = useRef(isRequesting);
  isRequestingRef.current = isRequesting;
  const activeConversationKeyRef = useRef(activeConversationKey);
  activeConversationKeyRef.current = activeConversationKey;
  const streamingConversationKeyRef = useRef<string | null>(null);

  /** Latest auth for history GET headers (JWT refresh must not retrigger this effect). */
  const authRef = useRef(auth);
  authRef.current = auth;
  const hydratedConversationKeysRef = useRef<Set<string>>(new Set());
  const pendingHistoryRef = useRef<{
    key: string;
    messageInfos: Array<{ id: string; message: ChatMessage; status: "success" | "updating" }>;
  } | null>(null);
  // History GET failure for the visible conversation; reloadHistory retries it.
  const [historyError, setHistoryError] = useState<ChatTurnError | null>(null);
  const [historyReloadNonce, setHistoryReloadNonce] = useState(0);
  // Pages of history shown per conversation (1: the newest page); a reload reads that many again.
  const historyPagesRef = useRef<Map<string, number>>(new Map());
  const lastHistoryKeyRef = useRef<string | null>(null);
  // The next older page of the visible conversation: its cursor, a read in flight, a failed read.
  const [olderHistory, setOlderHistory] = useState<{
    key: string | null;
    cursor: string | null;
    loading: boolean;
    error: ChatTurnError | null;
  }>({ key: null, cursor: null, loading: false, error: null });
  const olderHistoryRef = useRef(olderHistory);
  olderHistoryRef.current = olderHistory;
  // The conversation whose history the page asked for (``reloadHistory``): that read replaces what is shown,
  // the live stream's rows included, once no turn of it is in flight.
  const reloadAskedForRef = useRef<string | null>(null);
  const reloadHistory = useCallback(() => {
    reloadAskedForRef.current = activeConversationKeyRef.current;
    setHistoryError(null);
    setHistoryReloadNonce((n) => n + 1);
  }, []);
  const [conversationCostUsd, setConversationCostUsd] = useState<number | null>(null);
  // useXChat creates the per-key store synchronously on first mount, then lags
  // one/two frames on later key changes (conversationKey state + store swap).
  const storeReadyKeyRef = useRef<string | null>(activeConversationKey);
  const [storeReadyKey, setStoreReadyKey] = useState<string | null>(activeConversationKey);

  // New chats: what each conversation's cards created, and where one was started from.
  const [startedChats, setStartedChats] = useState<Record<string, Record<string, ConversationStartedChat>>>({});
  const [startedFroms, setStartedFroms] = useState<Record<string, ConversationStartedFrom | null>>({});

  /** False → true on login; stays true across JWT refresh (deps use credential strings, not `auth` identity). */
  const canFetchHistory = useMemo(
    () =>
      !!(
        (auth?.jwt && auth.jwt.trim().length > 0) ||
        (auth?.apiKey && auth.apiKey.trim().length > 0) ||
        (auth?.serviceAccountToken && auth.serviceAccountToken.trim().length > 0)
      ),
    [auth?.jwt, auth?.apiKey, auth?.serviceAccountToken]
  );

  const messagesRef = useRef<unknown[]>([]);
  messagesRef.current = messages as unknown[];

  /**
   * Show the turn an approval resumed (``taskId``, its own task) as it runs,
   * continuing the reply it paused in. True once it is shown to its end, or
   * the person stopped it; false when it cannot be (another turn streams in
   * this chat, or its stream could not be read): the caller reloads the
   * conversation instead.
   */
  const followResumedTurn = useCallback(async (taskId: string): Promise<boolean> => {
    const cid = String(activeConversationKeyRef.current || "").trim();
    const id = String(taskId || "").trim();
    if (!cid || !id || provider.isActive(cid)) return false;
    const paused = lastAssistantMessage(Array.isArray(messagesRef.current) ? messagesRef.current : []);
    const outcome = await provider.followTask(cid, id, buildHeaders(authRef.current), paused ?? undefined);
    return outcome !== "lost";
  }, [provider]);

  const messageQueue = useMessageQueue({
    headers: () => buildHeaders(authRef.current),
    conversationId: activeConversationKey,
    busy: isRequesting,
    onMovedOn: reloadHistory,
  });
  const showQueue = messageQueue.show;
  const refreshQueue = messageQueue.refresh;

  /** A turn a message started just as the one shown here ended: shown after it. */
  const startedAfterRef = useRef<Map<string, { taskId: string; message: ChatMessage }>>(new Map());

  /**
   * Show a turn that started without a request of this page streaming it (a queued message's, or the one after
   * a turn that ended): a new reply row, then its task's stream. ``message`` when the stream does not show what
   * the turn answers.
   */
  const followNextTurn = useCallback((cid: string, taskId: string, message?: ChatMessage) => {
    noteTurnStart(cid);
    setMessagesRef.current(((rows: unknown[]) => [
      ...rows,
      ...(message ? [{ id: `turn-${taskId}:message`, message, status: "success" }] : []),
      { id: `turn-${taskId}`, message: { role: "assistant", content: "", status: "loading" }, status: "loading" },
    ]) as unknown as Parameters<typeof setMessages>[0]);
    void provider.followTask(cid, taskId, buildHeaders(authRef.current)).then((outcome) => {
      if (outcome === "lost" && activeConversationKeyRef.current === cid) reloadHistory();
    });
    void refreshQueue();
  }, [provider, noteTurnStart, reloadHistory, refreshQueue]);

  /**
   * Send a message while the conversation's turn runs: it joins that turn, or with ``queue`` waits for its own.
   * Throws ``MotetApiError`` when it was not taken.
   */
  const sendWhileRunning = useCallback(async (params: Partial<ChatInput>, queue: boolean): Promise<void> => {
    const cid = String(params.conversation_id || "").trim();
    const sent = await provider.deliver({ ...(params as ChatInput), ...(queue ? { if_running: "queue" as const } : {}) });
    if (sent.outcome === "queued") {
      await refreshQueue();
      return;
    }
    if (sent.outcome === "joined") {
      // The turn's stream shows the message, when this page reads it. In a sub-agent's conversation that is its
      // parent's stream, and the message may have started a turn of its own (the sub-agent had just finished).
      const owner = provider.overlayOwner(cid);
      const reads = owner === cid || (owner != null && live.get(owner)?.message.taskId === sent.taskId);
      if (!reads && activeConversationKeyRef.current === cid) followNextTurn(cid, sent.taskId);
      return;
    }
    const last = params.messages?.[params.messages.length - 1];
    const message: ChatMessage = {
      role: "user", content: last?.content || "", status: "success",
      ...(last?.attachments ? { attachments: last.attachments } : {}),
    };
    if (provider.isActive(cid)) startedAfterRef.current.set(cid, { taskId: sent.taskId, message });
    else if (activeConversationKeyRef.current === cid) followNextTurn(cid, sent.taskId, message);
  }, [provider, refreshQueue, followNextTurn]);

  /** Send a queued message now: it joins the running turn, or starts its own, shown here. */
  const sendQueuedNow = useCallback(async (messageId: string): Promise<void> => {
    const cid = activeConversationKeyRef.current;
    try {
      const sent = await sendQueuedMessage({ headers: buildHeaders(authRef.current) }, cid, messageId);
      if (sent.outcome === "held") {
        throw new MotetApiError({
          code: "access_denied", message: "This message cannot start a turn now. It is back in the queue.",
          retryable: false, retryAfterSeconds: null,
        });
      }
      if (sent.outcome === "started" && sent.task_id && !provider.isActive(cid) && activeConversationKeyRef.current === cid) {
        followNextTurn(cid, sent.task_id);
      }
    } finally {
      void refreshQueue();
    }
  }, [provider, refreshQueue, followNextTurn]);

  /**
   * Retry after a failed turn: drop the failed exchange from the thread and
   * resend the last user message through the normal send path.
   */
  const retryLastTurn = useCallback(() => {
    if (isRequestingRef.current) return;
    const plan = planTurnRetry(Array.isArray(messagesRef.current) ? messagesRef.current : []);
    if (!plan) return;
    const cid = String(activeConversationKeyRef.current || "").trim();
    if (cid) provider.clearLiveTurn(cid);
    setMessagesRef.current(plan.keep as Parameters<typeof setMessages>[0]);
    requestOnOwnerStore({ ...requestContext, ...plan.request });
  }, [provider, requestOnOwnerStore, requestContext]);

  const applyPendingHistoryIfStoreReady = () => {
    const pending = pendingHistoryRef.current;
    if (!pending) return;
    const reloadAsked = reloadAskedForRef.current === pending.key;
    if (
      !shouldApplyHistory({
        pendingKey: pending.key,
        activeKey: activeConversationKeyRef.current,
        storeReadyKey: storeReadyKeyRef.current,
        isRequesting: isRequestingRef.current,
        localMessageCount: Array.isArray(messagesRef.current) ? messagesRef.current.length : 0,
        alreadyHydrated: hydratedConversationKeysRef.current.has(pending.key),
        streamingConversationKey:
          provider.liveTurns.overlayOwner(pending.key) || streamingConversationKeyRef.current,
        ownerLiveActive: provider.liveTurns.isActive(pending.key),
        reloadAsked,
      })
    ) {
      if (
        !isRequestingRef.current &&
        !hydratedConversationKeysRef.current.has(pending.key) &&
        Array.isArray(messagesRef.current) &&
        messagesRef.current.length > 0
      ) {
        hydratedConversationKeysRef.current.add(pending.key);
        pendingHistoryRef.current = null;
      }
      return;
    }

    // Only inspect this conversation's messages — messagesRef is stale until the
    // store swaps, so richer-state must run after storeReadyKey matches.
    // Keep live toolExecutions and in-flight bubbles; do not replace them
    // with a GET snapshot that regroups steps.
    if (!reloadAsked && hydratedConversationKeysRef.current.has(pending.key)) {
      const current = messagesRef.current as Array<{
        message?: { meta?: { agentStreams?: Record<string, { toolSummaries?: unknown[] }> } };
      }>;
      if (
        !historyHasUnseenTurn(current, pending.messageInfos) &&
        shouldKeepLiveStreamOverHistory({
          liveHasAgentStreams: messageInfosHaveAgentStreams(current),
          liveHasToolSummaries: messageInfosHaveToolSummaries(current),
          liveHasToolExecutions: messageInfosHaveToolExecutions(current),
          liveIsStreaming: messageInfosHaveStreamingAssistant(current),
          historyHasToolSummaries: messageInfosHaveToolSummaries(pending.messageInfos),
        })
      ) {
        pendingHistoryRef.current = null;
        return;
      }
    }

    setMessagesRef.current(pending.messageInfos);
    hydratedConversationKeysRef.current.add(pending.key);
    pendingHistoryRef.current = null;
    if (reloadAsked) reloadAskedForRef.current = null;
  };

  // setMessages identity changes when useXChat swaps to the active conversation store.
  useEffect(() => {
    const ready = activeConversationKeyRef.current;
    storeReadyKeyRef.current = ready;
    setStoreReadyKey(ready);
    applyPendingHistoryIfStoreReady();
  }, [setMessages]);

  useEffect(() => {
    const owner = live.overlayOwner(activeConversationKeyRef.current);
    if (owner && live.isActive(owner)) {
      streamingConversationKeyRef.current = owner;
    }
  }, [sdkIsRequesting, live.epoch, live]);

  useEffect(() => {
    if (storeReadyKey !== activeConversationKey) return;
    // The SDK writes the owner store for the in-flight request. Overlaying
    // on start() used to insert a second empty assistant (loading dots).
    if (live.isActive(activeConversationKey) && sdkIsRequesting) return;
    const overlay = live.overlayFor(activeConversationKey);
    if (!overlay) return;
    setMessagesRef.current(withLiveAssistant(messagesRef.current, overlay));
  }, [activeConversationKey, storeReadyKey, sdkIsRequesting, live, live.epoch]);

  useEffect(() => {
    if (storeReadyKey !== activeConversationKey) return;
    const seed = pendingLocalUsersRef.current.get(storeReadyKey);
    if (!seed) return;
    pendingLocalUsersRef.current.delete(storeReadyKey);
    const withUser = appendLocalUserIfMissing(messagesRef.current, seed);
    const overlay = live.overlayFor(storeReadyKey);
    setMessagesRef.current(
      (overlay ? withLiveAssistant(withUser, overlay) : withUser) as Parameters<
        typeof setMessages
      >[0]
    );
  }, [storeReadyKey, activeConversationKey, live, live.epoch]);

  useEffect(() => {
    if (storeReadyKey !== activeConversationKey) return;
    const turn = live.get(activeConversationKey);
    if (
      shouldClearLiveTurn({
        displayConversationId: activeConversationKey,
        streamConversationId: turn?.conversationId,
        displayIsRequesting: sdkIsRequesting,
        streamIsActive: turn?.active,
      })
    ) {
      if (streamingConversationKeyRef.current === activeConversationKey) {
        streamingConversationKeyRef.current = null;
      }
      const started = startedAfterRef.current.get(activeConversationKey);
      const next = provider.nextTaskId(activeConversationKey) || started?.taskId || "";
      const joinedUnseenTurn = joinedMessagesOf(turn?.message).some((m) => m.own);
      startedAfterRef.current.delete(activeConversationKey);
      provider.clearLiveTurn(activeConversationKey);
      if (next) followNextTurn(activeConversationKey, next, started?.taskId === next ? started.message : undefined);
      else if (joinedUnseenTurn) reloadHistory();
    }
  }, [sdkIsRequesting, activeConversationKey, storeReadyKey, provider, live, live.epoch, followNextTurn, reloadHistory]);

  const viewingChildDuringParentTurn = Boolean(
    activeConversationKey &&
      live.isBusy(activeConversationKey) &&
      !live.isActive(activeConversationKey)
  );
  const ownerStreamLive = Boolean(
    activeConversationKey && (live.isActive(activeConversationKey) || isRequesting)
  );

  // Load history when switching conversations or gaining credentials — not
  // when JWT rotates, and not on every live SSE frame (that GET is discarded
  // and saturates conversation_get workers). Opening a spawn child while the
  // parent turn is live still hydrates that child's GET (brief at mint, reply
  // after join) and polls every 2s until the parent goes idle.
  useEffect(() => {
    let cancelled = false;
    if (!activeConversationKey || !canFetchHistory) return;
    if (
      !shouldFetchConversationHistory({
        canFetch: canFetchHistory,
        ownerStreamLive,
        viewingChildDuringParentTurn,
      })
    ) {
      return;
    }
    setHistoryError(null);
    const headers = buildHeaders(authRef.current);
    const key = activeConversationKey;
    if (lastHistoryKeyRef.current !== key) {
      // Opening a conversation shows its newest page; older pages load again on scroll.
      lastHistoryKeyRef.current = key;
      historyPagesRef.current.set(key, 1);
      setOlderHistory({ key, cursor: null, loading: false, error: null });
    }
    const load = () => {
      getConversationPages({ headers }, key, historyPagesRef.current.get(key) ?? 1).then((detail) => {
        if (cancelled) return;
        if (activeConversationKeyRef.current !== key) return;
        // null: the server has never seen this id — a new, empty chat.
        setHistoryError(null);
        if (detail) {
          setStartedChats((prev) => ({
            ...prev,
            [key]: Object.fromEntries((detail.started ?? []).map((made) => [made.offer_id, made])),
          }));
          setStartedFroms((prev) => ({ ...prev, [key]: detail.started_from ?? null }));
        }
        setConversationCostUsd(knownCostUsd(detail?.cost_usd));
        showQueue(key, detail?.queue);
        onConversationTurnAgent?.(
          key,
          typeof detail?.turn_agent_id === "string" && detail.turn_agent_id.trim()
            ? detail.turn_agent_id.trim()
            : null
        );
        if (!detail?.history?.length) {
          const overlay = provider.overlayFor(key);
          if (overlay) {
            pendingHistoryRef.current = {
              key,
              messageInfos: withLiveAssistant(
                Array.isArray(messagesRef.current) ? messagesRef.current : [],
                overlay
              ),
            };
            applyPendingHistoryIfStoreReady();
          }
          return;
        }
        const streamingKey = streamingConversationKeyRef.current;
        const ownerLive = provider.isActive(key);
        if (
          activeConversationKeyRef.current === key &&
          (isRequestingRef.current || ownerLive) &&
          (!streamingKey || streamingKey === key)
        ) {
          return;
        }
        setOlderHistory({ key, cursor: detail.next_cursor ?? null, loading: false, error: null });
        const mapped = mapHistoryToMessages(detail.history, agentId);
        let messageInfos: Array<{ id: string; message: ChatMessage; status: "success" | "updating" }> = mapped.map((m, i) => ({
          id: `restored-${key}-${i}`,
          message: { ...m, status: "success" as const } as ChatMessage,
          status: "success" as const,
        }));
        const historyOverlay = provider.overlayFor(key);
        if (historyOverlay) {
          messageInfos = withLiveAssistant(messageInfos, historyOverlay);
        }
        pendingHistoryRef.current = { key, messageInfos };
        applyPendingHistoryIfStoreReady();
      }).catch((error: unknown) => {
        if (cancelled) return;
        if (activeConversationKeyRef.current !== key) return;
        const info = chatTurnErrorFromUnknown(error);
        console.warn("conversation_history_load_failed", key, info.code, info.message);
        setHistoryError(info);
      });
    };
    load();
    if (!viewingChildDuringParentTurn) {
      return () => {
        cancelled = true;
      };
    }
    const timer = window.setInterval(load, 2000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [
    activeConversationKey,
    canFetchHistory,
    agentId,
    isRequesting,
    ownerStreamLive,
    viewingChildDuringParentTurn,
    onConversationTurnAgent,
    historyReloadNonce,
  ]);

  /**
   * Read the page of turns before the oldest shown and put it before the
   * thread. Not while a turn of this conversation is live (the store is
   * streaming), nor before its store is ready, nor twice at once.
   */
  const loadOlderHistory = useCallback(() => {
    const key = activeConversationKeyRef.current;
    const older = olderHistoryRef.current;
    if (!key || older.key !== key || !older.cursor || older.loading) return;
    if (storeReadyKeyRef.current !== key || isRequestingRef.current || provider.isActive(key)) return;
    const cursor = older.cursor;
    setOlderHistory({ key, cursor, loading: true, error: null });
    getConversation({ headers: buildHeaders(authRef.current) }, key, { cursor })
      .then((detail) => {
        const now = olderHistoryRef.current;
        if (activeConversationKeyRef.current !== key || now.key !== key || now.cursor !== cursor) return;
        if (storeReadyKeyRef.current !== key || isRequestingRef.current || provider.isActive(key)) {
          setOlderHistory({ key, cursor, loading: false, error: null });
          return;
        }
        const mapped = mapHistoryToMessages(detail?.history ?? [], agentId);
        const olderInfos = mapped.map((m, i) => ({
          id: `restored-${key}-before-${cursor}-${i}`,
          message: { ...m, status: "success" as const } as ChatMessage,
          status: "success" as const,
        }));
        const current = Array.isArray(messagesRef.current) ? messagesRef.current : [];
        setMessagesRef.current([...olderInfos, ...current] as Parameters<typeof setMessages>[0]);
        historyPagesRef.current.set(key, (historyPagesRef.current.get(key) ?? 1) + 1);
        setOlderHistory({ key, cursor: detail?.next_cursor ?? null, loading: false, error: null });
      })
      .catch((error: unknown) => {
        if (olderHistoryRef.current.key !== key) return;
        const info = chatTurnErrorFromUnknown(error);
        console.warn("conversation_older_history_load_failed", key, info.code, info.message);
        setOlderHistory({ key, cursor, loading: false, error: info });
      });
  }, [agentId, provider]);

  const activeOlderHistory =
    olderHistory.key === activeConversationKey ? olderHistory : { key: null, cursor: null, loading: false, error: null };

  useEffect(() => {
    if (!activeConversationKey || !canFetchHistory) {
      setConversationCostUsd(null);
      return;
    }
    let cancelled = false;
    const load = () => {
      getConversationCost({ headers: buildHeaders(authRef.current) }, activeConversationKey).then((cost) => {
        if (!cancelled && cost != null) setConversationCostUsd(cost);
      });
    };
    load();
    if (!isRequesting) {
      return () => {
        cancelled = true;
      };
    }
    const timer = window.setInterval(load, 3000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [activeConversationKey, canFetchHistory, isRequesting]);

  // Throttle message updates to 50ms to prevent jank during streaming
  const throttledMessages = useThrottle(messages, 50, storeReadyKey);
  const backgroundCalls = useMemo(() => backgroundCallCount(throttledMessages.map((info) => info.message)), [throttledMessages]);

  // ─────────────────────────────────────────────────────────────────────────────
  // METADATA EXTRACTION: Reasoning Chain
  // ─────────────────────────────────────────────────────────────────────────────

  // Extract reasoning steps and workflow steps from message metadata
  const { reasoningPanels, thinkingState } = useChatProcessing(
    throttledMessages,
    activeConversationKey,
    availableAgents,
    storeReadyKey
  );

  // ─────────────────────────────────────────────────────────────────────────────
  // IMAGE PREFETCHING: Load authenticated previews for attachments
  // ─────────────────────────────────────────────────────────────────────────────

  // Collect all image artifact IDs that need previews (memoized to prevent churn)
  const requiredImageIds = useMemo(() => {
    const ids = new Set<string>();
    for (const msgInfo of throttledMessages as any[]) {
      const msg = (msgInfo?.message || msgInfo) as any;
      const atts = (msg?.attachments || msg?.meta?.attachments) as AttachmentState[] | undefined;
      if (Array.isArray(atts)) {
        for (const a of atts) {
          if (a?.content_type?.startsWith("image/") && a.artifact_id) {
            ids.add(a.artifact_id);
          }
        }
      }
      // ADR-0113: assistant-generated media (e.g. images) surfaced on the turn end.
      const media = msg?.media as Array<any> | undefined;
      if (Array.isArray(media)) {
        for (const m of media) {
          const isImage =
            m?.media_type === "image" ||
            (typeof m?.mime_type === "string" && m.mime_type.startsWith("image/"));
          if (isImage && m?.artifact_id && !m?.url) {
            ids.add(m.artifact_id);
          }
        }
      }
      // ADR-0113: images referenced inline in assistant text as `![alt](artifact:<id>)`
      // must be prefetched so the markdown renderer can resolve them to blob URLs.
      const content = typeof msg?.content === "string" ? msg.content : "";
      if (content.includes("artifact:")) {
        const re = /artifact:([0-9a-fA-F-]{36})/g;
        let mm: RegExpExecArray | null;
        while ((mm = re.exec(content)) !== null) {
          ids.add(mm[1]);
        }
      }
    }
    return ids;
  }, [throttledMessages]);

  useEffect(() => {
    for (const id of requiredImageIds) {
      if (!imageBlobUrls.has(id)) {
        void ensureImagePreview(id);
      }
    }
  }, [requiredImageIds, ensureImagePreview, imageBlobUrls]);

  // ADR-0118: collect video artifact IDs (user attachments + assistant media)
  // that need a tokenized stream URL for <video> playback.
  const requiredVideoIds = useMemo(() => {
    const ids = new Set<string>();
    for (const msgInfo of throttledMessages as any[]) {
      const msg = (msgInfo?.message || msgInfo) as any;
      const atts = (msg?.attachments || msg?.meta?.attachments) as AttachmentState[] | undefined;
      if (Array.isArray(atts)) {
        for (const a of atts) {
          if (a?.content_type?.startsWith("video/") && a.artifact_id) {
            ids.add(a.artifact_id);
          }
        }
      }
      const media = msg?.media as Array<any> | undefined;
      if (Array.isArray(media)) {
        for (const m of media) {
          const isVideo =
            m?.media_type === "video" ||
            (typeof m?.mime_type === "string" && m.mime_type.startsWith("video/"));
          if (isVideo && m?.artifact_id && !m?.url) {
            ids.add(m.artifact_id);
          }
        }
      }
    }
    return ids;
  }, [throttledMessages]);

  useEffect(() => {
    for (const id of requiredVideoIds) {
      if (!videoStreamUrls.has(id)) {
        void ensureVideoSource(id);
      }
    }
  }, [requiredVideoIds, ensureVideoSource, videoStreamUrls]);

  // ─────────────────────────────────────────────────────────────────────────────
  // BUBBLE LIST: Transform messages into Ant Design X Bubble.List format
  // ─────────────────────────────────────────────────────────────────────────────

  /**
   * Transforms throttled messages into Bubble.List items for rendering.
   * Handles:
   * - User messages with optional attachments
   * - Assistant messages with markdown + mermaid rendering
   * - The lockbox card (Connect, Allow, Reconnect)
   * - Authorized service confirmations
   * - Loading/typing states during streaming
   */
  const bubbleListItems = useMemo(() => {
    // Retry is offered on the newest failed turn only.
    const retryableRowIndex = lastTurnFailed(throttledMessages as unknown[])
      ? (() => {
          for (let i = throttledMessages.length - 1; i >= 0; i -= 1) {
            const row = throttledMessages[i] as { message?: ChatMessage; role?: string };
            if ((row?.message || (row as ChatMessage))?.role === "assistant") return i;
          }
          return -1;
        })()
      : -1;
    return threadRows(throttledMessages as unknown[])
      .map(({ info, rowIndex }) => ({ msgInfo: info as any, rowIndex }))
      // A finished assistant row with nothing to show (tool-call placeholder) is hidden;
      // one that asks the user to connect an account keeps its card.
      .filter(({ msgInfo }: { msgInfo: any }) =>
        isAssistantRowShown(msgInfo.message || msgInfo, msgInfo.status))
      .flatMap(({ msgInfo, rowIndex }: { msgInfo: any; rowIndex: number }, idx: number): Array<{
        key: string; role: string; placement: "start" | "end";
        content: React.ReactNode;
        variant: "filled" | "outlined" | "shadow" | "borderless";
        loading: boolean; typing: any;
      }> => {
      const msg = msgInfo.message || msgInfo;

      // CRITICAL: Keys must be stable across renders.
      // Using Date.now() here would cause key changes every render, breaking React reconciliation.
      const messageId = msgInfo.id || msg.id || `${activeConversationKey}:${msg.role}:${idx}`;
      
      const authorizedInfo = authorizedMessages.get(messageId);
      const authRequired = msg.meta?.auth_required;
      let content: React.ReactNode;
      
      let attachmentsNode: React.ReactNode = null;
      if (msg.role === "user" && (msg.attachments || msg.meta?.attachments)) {
        const atts = (msg.attachments || msg.meta?.attachments) as AttachmentState[] | undefined;
        if (atts && atts.length > 0) {
          const fileCardItems = atts.map(att => {
            const blobUrl = imageBlobUrls.get(att.artifact_id);
            const effectiveAtt =
              att?.content_type?.startsWith("image/") && !blobUrl
                ? { ...att, status: "uploading" as const }
                : att;
            return inferFileCardProps(effectiveAtt as any, { imageSrc: blobUrl });
          });

          // ADR-0118: inline players for video attachments (tokenized stream
          // URLs preserve HTTP Range seek/scrub; blob URLs would not).
          const videoAtts = atts.filter((a) => a?.content_type?.startsWith("video/") && a.artifact_id);
          const videoPlayers = videoAtts
            .map((a) => {
              const src = videoStreamUrls.get(a.artifact_id);
              if (!src) return null;
              return (
                <video
                  key={`video:${a.artifact_id}`}
                  src={src}
                  controls
                  preload="metadata"
                  style={{
                    maxWidth: "100%",
                    maxHeight: 384,
                    borderRadius: 8,
                    display: "block",
                    background: "#000",
                    marginTop: 8,
                  }}
                />
              );
            })
            .filter(Boolean);

          attachmentsNode = (
            <div style={{ marginBottom: 8 }}>
              <FileCard.List items={fileCardItems as any} />
              {videoPlayers}
            </div>
          );
        }
      }
      
      // ADR-0113: assistant-generated media (e.g. images) rendered via the shared MediaRenderer.
      // Skip any artifact already referenced inline as `![alt](artifact:<id>)` in the text so
      // it isn't shown twice (the markdown renderer resolves those inline).
      const inlineArtifactIds = new Set<string>();
      if (msg.role === "assistant" && typeof msg.content === "string" && msg.content.includes("artifact:")) {
        const re = /artifact:([0-9a-fA-F-]{36})/g;
        let mm: RegExpExecArray | null;
        while ((mm = re.exec(msg.content)) !== null) inlineArtifactIds.add(mm[1]);
      }
      const surfacedMedia =
        msg.role === "assistant" && Array.isArray(msg.media)
          ? msg.media.filter((m: any) => !(m?.artifact_id && inlineArtifactIds.has(m.artifact_id)))
          : [];
      const citations: TurnCitation[] = msg.role === "assistant" && Array.isArray(msg.citations) ? msg.citations : [];
      const sourcesNode: React.ReactNode =
        citations.length > 0 ? (
          <TurnSources citations={citations} onOpen={openCitation} darkMode={darkMode} />
        ) : null;
      const mediaNode: React.ReactNode =
        surfacedMedia.length > 0 ? (
          <MediaRenderer
            media={surfacedMedia}
            resolveImageUrl={(id: string) => imageBlobUrls.get(id)}
            onRequestImage={ensureImagePreview}
            resolveVideoUrl={(id: string) => videoStreamUrls.get(id)}
            onRequestVideo={ensureVideoSource}
            darkMode={darkMode}
          />
        ) : null;

      // A tool call that could not use the person's lockbox entry: one action for its state, under what the agent said.
      const signInNode: React.ReactNode =
        (authorizedInfo || authRequired) && msg.role === "assistant" ? (
          <LockboxCard
            auth={authRequired ?? { service_id: authorizedInfo?.serviceId, display_name: authorizedInfo?.displayName }}
            signedIn={Boolean(authorizedInfo)}
            darkMode={darkMode}
            getHeaders={() => buildHeaders(authRef.current)}
            onSignIn={(endpoint, serviceId) => openOAuthPopup(endpoint, serviceId, messageId, conversationId)}
          />
        ) : null;

      if (signInNode && !showsReplyWithSignIn(msg)) {
        content = signInNode;
      } else {
        if (msg.role === "assistant") {
          const st = msgInfo.status ?? msg?.status;
          const turnError = turnErrorOf(msg);
          const errorNode = turnError ? (
            <TurnErrorNotice
              error={turnError}
              onRetry={rowIndex === retryableRowIndex ? retryLastTurn : undefined}
              retryLabel="Retry the last message"
              retryDisabled={isRequesting}
              style={{ marginTop: 8 }}
            />
          ) : null;
          const showContinue =
            isBudgetStopReason(msg?.meta?.stop_reason) &&
            st === "success" &&
            !isRequesting;
          const continueNode = showContinue ? (
            <div
              style={{
                marginTop: 12,
                padding: "10px 12px",
                background: darkMode ? "#111b26" : "#e6f4ff",
                border: `1px solid ${darkMode ? "#15325b" : "#91caff"}`,
                borderRadius: 8,
              }}
            >
              <div
                style={{
                  color: darkMode ? "#91caff" : "#0958d9",
                  marginBottom: 8,
                  fontSize: 13,
                }}
              >
                Turn budget exhausted ({String(msg.meta.stop_reason)}). Continue
                starts a new turn with a fresh budget.
              </div>
              <button
                type="button"
                className="ant-btn ant-btn-primary"
                onClick={continueAfterBudget}
                disabled={isRequesting}
              >
                Continue
              </button>
            </div>
          ) : null;
          const stoppedNode = isStoppedReply(msg?.meta) ? (
            <div className="assistant-turn-stopped">Stopped</div>
          ) : null;
          // A question a running call's MCP server asks the person: open while the turn runs.
          const openQuestions = st === "success" || st === "error"
            ? []
            : ((msg?.meta?.serverQuestions as ServerQuestion[]) || []);
          const questionsNode = openQuestions.length > 0 ? (
            <>
              {openQuestions.map((question) => (
                <ServerQuestionCard
                  key={question.askId}
                  question={question}
                  darkMode={darkMode}
                  getHeaders={() => buildHeaders(authRef.current)}
                />
              ))}
            </>
          ) : null;
          // A server the agent reached for that the organization has not installed: who can install it, and where.
          const missingServers = Object.values(
            (msg?.meta?.mcp_not_installed as Record<string, { display_name?: string; service_id?: string; gallery_url?: string }>) || {},
          );
          const notInstalledNode = missingServers.length > 0 ? (
            <div
              style={{
                marginTop: 12,
                padding: "10px 12px",
                background: darkMode ? "#2b2111" : "#fffbe6",
                border: `1px solid ${darkMode ? "#594214" : "#ffe58f"}`,
                borderRadius: 8,
                fontSize: 13,
              }}
            >
              {missingServers.map((m) => (
                <div key={m.service_id}>
                  {m.display_name || m.service_id} is not installed in your organization. An admin can install it
                  from{" "}
                  <a href={m.gallery_url || `${organizationBasePath("/manage", readTabOrganization())}/tools/mcp-servers`} target="_blank" rel="noreferrer">
                    Manage › MCP servers › Gallery
                  </a>
                  .
                </div>
              ))}
            </div>
          ) : null;
          // A call refused at the organization's seat budget: why, and who can raise it.
          const budgetFull = msg?.meta?.seat_budget_full as { message?: string } | undefined;
          const budgetFullNode = budgetFull?.message ? (
            <div
              style={{
                marginTop: 12,
                padding: "10px 12px",
                background: darkMode ? "#2b2111" : "#fffbe6",
                border: `1px solid ${darkMode ? "#594214" : "#ffe58f"}`,
                borderRadius: 8,
                fontSize: 13,
              }}
            >
              {budgetFull.message}.
            </div>
          ) : null;
          // The agent asks the person to keep a workspace running while they are away: one card per workspace.
          const keepOffers = Object.entries(
            (msg?.meta?.keep_awake_offer as Record<string, KeepAwakeOffer>) || {},
          );
          const keepRunningNode = keepOffers.length > 0 ? (
            <>
              {keepOffers.map(([key, offer]) => (
                <KeepRunningCard
                  key={key}
                  offer={offer}
                  darkMode={darkMode}
                  getHeaders={() => buildHeaders(authRef.current)}
                />
              ))}
            </>
          ) : null;
          const chatOffers = Object.values((msg?.meta?.conversation_offer as Record<string, ConversationOffer>) || {});
          const newChatNode = chatOffers.length > 0 ? (
            <>
              {chatOffers.map((offer) => (
                <NewChatCard
                  key={offer.offer_id}
                  offer={offer}
                  darkMode={darkMode}
                  made={startedChats[activeConversationKey]?.[offer.offer_id] ?? null}
                  onStart={(chosen, brief) => startNewChat(activeConversationKey, chosen, brief)}
                  onOpen={(id, title) => onOpenConversation?.(id, { title })}
                />
              ))}
            </>
          ) : null;
          const streamSlices = assistantTurnSlices(msg?.meta, availableAgents, agentId);
          const transcriptSlice = assistantTranscriptTurnSlice(msg, availableAgents);
          const turnSlices: AssistantTurnSlice[] =
            streamSlices.length > 0 ? streamSlices : (transcriptSlice ? [transcriptSlice] : []);
          const renderSliceMarkdown = (text: string) =>
            text
              ? renderMarkdownWithMermaid(text, darkMode, {
                  resolveImageUrl: (id: string) => imageBlobUrls.get(id),
                  onRequestImage: ensureImagePreview,
                })
              : null;
          const hasStreamedOutput = Boolean(
            String(msg.content || "").trim() ||
              hasAssistantThinkingMeta(msg?.meta) ||
              surfacedMedia.length > 0 ||
              (Array.isArray(msg?.meta?.spawn_children) && msg.meta.spawn_children.length > 0)
          );
          if (turnError && !hasStreamedOutput) {
            // Failed before the agent produced anything: the notice is the whole bubble.
            content = errorNode;
          } else if (turnSlices.length > 0) {
            const childSlices = turnSlices.filter((s) => !s.isPrimary);
            const primarySlice = turnSlices.find((s) => s.isPrimary) ?? turnSlices[turnSlices.length - 1];
            const spawnCards = spawnCardsForTurn(
              msg?.meta as Record<string, unknown> | undefined,
              activeConversationKey,
              childSlices
            );
            const speakers = peerSpeakerSlices(childSlices, spawnCards);
            content = (
              <div className="assistant-turn">
                {spawnCards.length > 0 ? (
                  <div className="assistant-turn-spawn-cards">
                    {spawnCards.map((card) => {
                      const thinking = spawnCardThinking(card, childSlices);
                      return (
                        <div key={card.child_conversation_id} className="assistant-turn-spawn-card">
                          <button
                            type="button"
                            className="assistant-turn-spawn-card-open"
                            onClick={() =>
                              onOpenConversation?.(card.child_conversation_id, {
                                title: card.title,
                                agentId: card.turn_agent_id || "core.subagent",
                              })
                            }
                          >
                            <div className="assistant-turn-spawn-card-title">
                              {buildAgentAvatar(
                                card.title,
                                card.agent_id || card.child_conversation_id
                              )}
                              <span>{card.title}</span>
                            </div>
                          </button>
                          <ThinkBlock {...thinking} />
                        </div>
                      );
                    })}
                  </div>
                ) : null}
                {speakers.length > 0 ? (
                  <div className="assistant-turn-speakers">
                    {speakers.map((speaker) => (
                      <div key={speaker.agentKey} className="assistant-turn-speaker">
                        <TurnHeader slice={speaker} />
                        {speaker.text ? (
                          <div className="assistant-turn-speaker-body">
                            {renderSliceMarkdown(speaker.text)}
                          </div>
                        ) : null}
                      </div>
                    ))}
                  </div>
                ) : null}
                <div className="assistant-turn-primary">
                  <TurnHeader slice={primarySlice} />
                  {renderSliceMarkdown(primarySlice.text)}
                  {mediaNode}
                  {sourcesNode}
                  {questionsNode}
                  {notInstalledNode}
                  {budgetFullNode}
                  {keepRunningNode}
                  {newChatNode}
                  {signInNode}
                  {continueNode}
                  {errorNode}
                  {stoppedNode}
                </div>
              </div>
            );
          } else {
            const singleText = (msg.content || "").trim();
            content = (
              <>
                {singleText
                  ? renderMarkdownWithMermaid(singleText, darkMode, {
                      resolveImageUrl: (id: string) => imageBlobUrls.get(id),
                      onRequestImage: ensureImagePreview,
                    })
                  : null}
                {mediaNode}
                {sourcesNode}
                {questionsNode}
                {notInstalledNode}
                {budgetFullNode}
                {keepRunningNode}
                {newChatNode}
                {signInNode}
                {continueNode}
                {errorNode}
                {stoppedNode}
              </>
            );
          }
        } else if (msg.meta?.brief) {
          content = (
            <div className="thread-brief">
              <div style={{ fontSize: 12, opacity: 0.6, marginBottom: 4 }}>Brief from the chat this was started from</div>
              {renderMarkdownWithMermaid(String(msg.content || ""), darkMode, {
                resolveImageUrl: (id: string) => imageBlobUrls.get(id),
                onRequestImage: ensureImagePreview,
              })}
            </div>
          );
        } else {
          content = (
            <>
              {attachmentsNode}
              {msg.content}
              {inboxNote(msg.meta?.inbox) ? <div className="thread-inbox-note">{inboxNote(msg.meta?.inbox)}</div> : null}
            </>
          );
        }
      }
      
      // Typing animation only works with plain string content.
      const failedTurn = msg.role === "assistant" && turnErrorOf(msg) != null;
      const canType = msgInfo.status === "updating" && !!msg.content && !failedTurn;

      return [{
        key: messageId,
        role: msg.role,
        // A brief is the other chat's notes, not the person's words: it sits with the replies.
        placement: msg.role === "user" && !msg.meta?.brief ? "end" : "start",
        content,
        variant: msg.meta?.brief ? "outlined" : msg.role === "user" ? "filled" : "borderless",
        loading:
          !failedTurn &&
          (msgInfo.status === "loading" ||
            (msgInfo.status === "updating" && !msg.content && !hasAssistantThinkingMeta(msg?.meta))),
        typing: canType ? { step: 30, interval: 30 } as any : undefined,
      }];
    });
  }, [
    throttledMessages,
    authorizedMessages,
    darkMode,
    imageBlobUrls,
    ensureImagePreview,
    videoStreamUrls,
    ensureVideoSource,
    openOAuthPopup,
    onOpenConversation,
    conversationId,
    activeConversationKey,
    availableAgents,
    agentId,
    isRequesting,
    continueAfterBudget,
    retryLastTurn,
    startedChats,
    startNewChat,
  ]);

  return {
    startedFrom: startedFroms[activeConversationKey] ?? null,
    messages: throttledMessages,
    storeMessages: messages as unknown[],
    bubbleListItems,
    onRequest: requestOnOwnerStore,
    sendWhileRunning,
    messageQueue: messageQueue.queue,
    backgroundCalls,
    sendQueuedNow,
    editQueued: messageQueue.edit,
    deleteQueued: messageQueue.remove,
    isRequesting,
    stopRequest,
    requestContext,
    reasoningPanels,
    thinkingState,
    continueAfterBudget,
    historyError,
    reloadHistory,
    followResumedTurn,
    /** True while turns before the oldest shown remain to be read */
    hasOlderHistory: Boolean(activeOlderHistory.cursor),
    loadingOlderHistory: activeOlderHistory.loading,
    olderHistoryError: activeOlderHistory.error,
    loadOlderHistory,
    retryLastTurn,
    conversationCostUsd,
    stoppedTurnCostUsd: stoppedTurnCosts.get(activeConversationKey) ?? null,
    storeReadyKey,
    inFlightConversationIds: live.inFlightIds,
  };
}

