/**
 * Motet Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Everything an app needs to put Motet's agents in its own pages, with
 *     no UI framework: how requests reach the API (``bearerAccess`` for an
 *     app that signs its people in itself), a chat turn as a stream of
 *     events with its reattach and Stop (``ChatTurns``), the reducer that
 *     turns those events into what a page shows (``LiveTurnRegistry``,
 *     ``reduceChatEvent``), conversations and their cost, the person's
 *     accounts and the popup a sign-in runs in, the approvals and the
 *     questions a turn asks the person, and the agents they can talk to.
 *
 * Dependencies:
 *     - ``fetch``, ``ReadableStream`` and Web Crypto, as browsers and Node 20+
 *       have them; nothing else
 *
 * Usage:
 *     import { ChatTurns, bearerAccess, listConversations } from "@motet/client";
 *
 *     const access = bearerAccess({ baseUrl: "https://motet.example.com", getToken: () => session.idToken() });
 *     const turns = new ChatTurns({ access });
 *     turns.liveTurns.subscribe(() => render(turns.liveTurns.get(conversationId)));
 *     await turns.run({ conversation_id: conversationId, messages: [{ role: "user", content: "Hello" }] });
 *     const conversations = await listConversations(access);
 *
 * Notes:
 *     - Every call takes the access first and throws ``MotetApiError`` on a
 *       failure: a message a person can read, a code and a retry hint
 */

export {
  CHAT_PATH,
  apiFetch,
  apiJson,
  apiOrigin,
  apiUrl,
  bearerAccess,
  jsonHeaders,
  resolveAccess,
  taskPath,
} from "./api/access.ts";
export type { AccessSource, ApiAccess, BearerAccessOptions } from "./api/access.ts";
export { ChatTurns } from "./utils/chatTurns.ts";
export type { ChatTurnsOptions, FollowTurnOptions, RunTurnOptions } from "./utils/chatTurns.ts";
export { ChatSession } from "./utils/chatSession.ts";
export type { ChatSessionOptions, ChatSessionState, ChatTurnSettings, SendOptions, SendOutcome } from "./utils/chatSession.ts";
export { joinedMessagesOf, replyParts } from "./utils/joinedMessages.ts";
export type { InboxMark, JoinedMessage, ReplyMark } from "./utils/joinedMessages.ts";
export { DEFAULT_STREAM_AGENT_KEY } from "./types/index.ts";
export type {
  ActivityRow,
  AgentReasoningPanel,
  AgentStreamSlice,
  ConversationOffer,
  ReasoningStepEvent,
  SSEvent,
  ServerQuestion,
  ServerQuestionField,
  SpawnChildCard,
  StepLine,
  ToolSummaryRow,
  WorkflowStepEvent,
} from "./types/index.ts";
export type { Overrides, ReasoningEffort } from "./types/overrides.ts";
export type {
  ApprovalCall,
  ApprovalDetail,
  ApprovalShell,
  ApprovalStatus,
  ApprovalSummary,
  ApprovalView,
} from "./types/approvals.ts";
export {
  GENERIC_ERROR_MESSAGE,
  MotetApiError,
  NETWORK_ERROR_MESSAGE,
  STREAM_LOST_MESSAGE,
  chatTurnErrorFrom,
  chatTurnErrorFromUnknown,
  isChatTurnError,
  motetApiErrorFromResponse,
  networkError,
  parseRetryAfter,
  retryAfterHint,
  streamLostError,
} from "./api/errors.ts";
export type { ChatTurnError } from "./api/errors.ts";
export {
  BUDGET_STOP_REASONS,
  CONTINUE_AFTER_BUDGET_USER_MESSAGE,
  LIVE_OUTPUT_KEEP_CHARS,
  STOPPED_CHAT_EVENT,
  asTurnCitations,
  backgroundCallCount,
  chatErrorOutput,
  isBudgetStopReason,
  isLinkCitation,
  reduceChatEvent,
  streamAgentKeyFromData,
  turnErrorOf,
  withAgentStream,
} from "./api/chat.ts";
export type {
  ChatInput,
  ChatMessage,
  ChatOutput,
  FileCitation,
  LinkCitation,
  MediaPart,
  ReduceResult,
  TurnCitation,
} from "./api/chat.ts";
export { consumeChatSse, parseSseBuffer } from "./utils/chatSse.ts";
export { REATTACH_DELAYS_MS, TURN_TERMINAL_EVENTS, deliverChatMessage, followTaskTurn, streamChatTurn, taskIdOf } from "./utils/chatStream.ts";
export type { ChatStreamOutcome, DeliveredMessage, FollowTaskTurnOptions, ReattachInfo, StreamChatTurnOptions } from "./utils/chatStream.ts";
export {
  LiveTurnRegistry,
  chatOutputConversationId,
  isRenderableLiveMessage,
  shouldClearLiveTurn,
  shouldKeepLiveStreamOverHistory,
  tagChatOutputConversation,
} from "./utils/liveTurns.ts";
export type { LiveTurn } from "./utils/liveTurns.ts";
export {
  asSpawnChildCards,
  assistantTranscriptTurnSlice,
  assistantTurnSlices,
  groupTranscriptAssistantTurns,
  peerSpeakerSlices,
  projectLiveSpawnChildMessage,
  resolveDisplayedLiveMessage,
  resolvePrimaryAgentKey,
  resolveTranscriptPrimaryAgentKey,
  spawnAgentKeyForChildConversation,
  spawnCardsForTurn,
} from "./utils/assistantTurn.ts";
export type { AssistantTurnSlice, TranscriptHistoryMessage } from "./utils/assistantTurn.ts";
export {
  isSpawnAgentId,
  resolveAgentDisplayName,
  shortAgentLabel,
  spawnAgentOrdinal,
} from "./utils/agents.ts";
export type { AgentRegistryEntry } from "./utils/agents.ts";
export {
  countText,
  failureDetail,
  formatActivityLine,
  formatCostUsd,
  formatExecutionStatusLine,
  formatLabelledExecutionLine,
  formatThinkingTitle,
  formatUsd,
  groupToolSummariesIntoSteps,
  isConductorSidebarThought,
  knownCostUsd,
  knownThinkingMs,
  modelHint,
  toolHint,
  positiveLoopStep,
  stepsFromAgentStreamSlice,
  sumKnownCostUsd,
  toolExecutionsToSummaries,
  toolRowStatus,
  toolSummaryStatusLines,
  workflowStepKey,
} from "./utils/formatting.ts";
export {
  asHistorySent,
  cachedPercent,
  describeHistorySent,
  latestHistorySent,
  shortTokens,
} from "./utils/historySent.ts";
export type { HistorySent } from "./utils/historySent.ts";
export { isAlwaysOnThinkingModel, treatsThinkingAsAlwaysOn } from "./utils/thinking.ts";
export { CORE_NAMESPACE, namespaceFromQualifiedName, qualifyWithCoreNamespace } from "./utils/namespacing.ts";
export {
  CONVERSATION_NOT_FOUND_CODE,
  CONVERSATION_PAGE_TURNS,
  deleteConversation,
  deleteQueuedMessage,
  editQueuedMessage,
  getConversation,
  getConversationPages,
  getConversationQueue,
  listConversations,
  mapHistoryToMessages,
  sendQueuedMessage,
  startConversationFrom,
  updateConversationTitle,
} from "./api/conversations.ts";
export type {
  ConversationDetailResponse,
  ConversationHistoryAttachment,
  ConversationHistoryItem,
  ConversationItem,
  ConversationListResponse,
  ConversationPageParams,
  ConversationQueue,
  ConversationSummary,
  DeleteConversationOptions,
  ListConversationsParams,
  QueueHold,
  QueuedConversationMessage,
  SentQueuedMessage,
  ConversationStartedChat,
  ConversationStartedFrom,
  StartConversationRequest,
  StartConversationResponse,
} from "./api/conversations.ts";
export {
  getConversationCost,
  getConversationCostSummary,
  getPeopleCost,
  settleStoppedTurnCost,
  turnCostFromSummaries,
} from "./api/cost.ts";
export type {
  ConversationCostResponse, ConversationCostSummary, PeopleCostQuery, PeopleCostResponse, PersonCost,
} from "./api/cost.ts";
export {
  acceptsSignIn,
  connectInPopup,
  entryState,
  forgetUse,
  listEntries,
  listLockbox,
  onLockboxChange,
  refreshEntry,
  removeEntry,
  saveToken,
  setUse,
  showEntry,
} from "./api/lockbox.ts";
export type {
  AccessLevel,
  EntryKind,
  EntryState,
  LockboxAsker,
  LockboxEntry,
  LockboxEntryDetail,
  LockboxInstallation,
  LockboxNarrowing,
  LockboxReplacedEntry,
  LockboxUse,
  OrganizationServer,
} from "./api/lockbox.ts";
// What the Lockbox screens and the thread's account card say and decide: every name the module exports.
export * from "./api/lockboxRules.ts";
export {
  answerVerifierRequest,
  newVerifier,
  openPopupWindow,
  popupTicketPath,
  signInThroughPopup,
  verifierHash,
} from "./api/oauthPopup.ts";
export {
  approvalDetail,
  callsOf,
  commandsOf,
  decideApproval,
  decidedSince,
  myApprovals,
  resumedTasks,
  summaryLineText,
  approvalLine,
  youDecide,
} from "./api/approvals.ts";
export type { WaitingCall, WaitingCommand } from "./api/approvals.ts";
export { ApprovalWatcher } from "./utils/approvalWatcher.ts";
export type {
  ApprovalDecision, ApprovalItem, ApprovalWatcherOptions, ApprovalWatcherState,
} from "./utils/approvalWatcher.ts";
export {
  answerContent,
  answerProblem,
  answerQuestion,
  questionFields,
  startingAnswer,
} from "./api/serverQuestions.ts";
export type { AnswerValue, AnswerValues, QuestionField } from "./api/serverQuestions.ts";
export { listAgents } from "./api/agents.ts";
export type { AgentListing } from "./api/agents.ts";
export {
  deleteAllFiles, deleteChatFiles, deleteFile, downloadFile, fileDownloadPath, filePreview, listFiles, personName,
  shareFile, uploadFile, videoPlayback,
} from "./api/files.ts";
export type {
  BulkDeleteResponse, ChatFile, ChatFileSource, FileShareResponse, FileSharing, PersonFile, PersonFilesResponse,
  PrincipalLabel, UploadedFile, VideoPlayback,
} from "./api/files.ts";
export { openFileInNewTab } from "./api/openFile.ts";
export type { OpenFileOptions } from "./api/openFile.ts";
export { createFact, forgetFact, listFacts, setConversationExtraction, updateFact } from "./api/memoryFacts.ts";
export type {
  ConversationExtractionResponse, Fact, FactCreateRequest, FactForgetResponse, FactKind, FactListResponse, FactSource,
  FactUpdateRequest, FactWriteResponse, InstructionState,
} from "./api/memoryFacts.ts";
export { CONVERSATION_SEARCH_LIMIT, searchConversations } from "./api/conversationSearch.ts";
export type {
  ConversationOlderSearch, ConversationPassage, ConversationSearchResponse, ConversationSearchResult,
} from "./api/conversationSearch.ts";
export {
  attachWorkspace, conversationKeepAwake, conversationWorkspaces, createOwnWorkspace, deleteOwnWorkspace,
  detachWorkspace, keepRunning, ownWorkspaces, resetOwnWorkspace, resetWorkspace, stopKeepingRunning,
  updateOwnWorkspace,
} from "./api/workspaces.ts";
export type {
  ConversationWorkspace, KeepAwakeEnded, KeepAwakeOffer, KeepAwakeSetting, OwnWorkspace, OwnWorkspaceChange,
  OwnWorkspaces, WorkspacePreview,
} from "./api/workspaces.ts";
export {
  closePreview, conversationPreviews, openPreview, previewLaunch, previewStatus, wakePreview,
} from "./api/previews.ts";
export type { Preview } from "./api/previews.ts";
export {
  deleteSchedule, deleteWorkflow, mySchedules, myWorkflows, resumeSchedule, shareWorkflow, suspendSchedule,
} from "./api/automations.ts";
export type { MySchedule, MyWorkflow, ScheduleStatus } from "./api/automations.ts";
export {
  mySupportRequests, previewSupport, sharableFiles, shareWithSupport, sharedTurns, withdrawSupportRequest,
} from "./api/support.ts";
export type {
  SupportPreview, SupportRequest, SupportScope, SupportShareBody, TurnFile, TurnPreview,
} from "./api/support.ts";
export { listMyDevices } from "./api/devices.ts";
export type { MyDevice } from "./api/devices.ts";
export { getPrivacyNotice } from "./api/privacy.ts";
export type { NoticeTag, PrivacyNotice } from "./api/privacy.ts";
