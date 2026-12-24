/**
 * Motet Client - Chat API Protocol
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     Framework-agnostic protocol types and SSE event reducer for the
 *     Motet /api/v1/chat endpoint. Any frontend (React, Vue, plain JS)
 *     can use these types and the reducer to implement a Motet chat client.
 *
 *     The reducer handles all standard Motet SSE event types:
 *       task_created, token, thinking, usage, workflow_step, reasoning_step,
 *       conversation_analyzed, turn, end, auth_required, mcp_not_installed,
 *       seat_budget_full, keep_awake_offer, conversation_offer, error, tool_execution_started,
 *       tool_execution_completed, tool_execution_failed, tool_output,
 *       tool_question, activity, steered, steer_taken, suspended.
 *     ``steered`` and ``steer_taken`` are messages sent to the conversation
 *       while the turn ran, kept on ``meta.joined`` with the place in the
 *       reply where the agent read each (``replyParts`` shows them there).
 *     ``next_task_id`` on ``end`` or ``suspended`` names the turn that
 *       starts next in the conversation: kept as ``meta.nextTaskId``. The
 *       messages this turn had not read are that turn's, and leave this one.
 *     ``conversation_offer`` is the agent offering a new chat on one topic
 *     (``meta.conversation_offer``, one card per offer_id).
 *     ``keep_awake_offer`` is the agent asking the person to keep a
 *       workspace running while they are away: kept on the message's
 *       ``meta.keep_awake_offer``, one card per workspace
 *       (``bundle_id/skill_name``), the latest ask for each.
 *     ``activity`` is one row of what the turn is doing that has no tool
 *     card (a model call): the agent's ``activities`` keep one row per
 *     ``activity_id``, replaced as it goes from running (with an optional
 *     ``detail``) to done or failed.
 *     ``tool_question`` is a question the running call's MCP server asks
 *     the person: kept on the message's ``meta.serverQuestions`` until a
 *     frame closes it.
 *     ``tool_output`` is a running call's live output: its text is added to
 *     that call's ``output`` (the last ``LIVE_OUTPUT_KEEP_CHARS`` kept, and
 *     ``outputClipped`` once older output was dropped), a
 *     ``skipped`` count first as a "… N bytes skipped …" line, and
 *     ``truncated`` sets ``outputTruncated``.
 *     ``end`` with a ``history_sent`` record (how much of the conversation
 *     the turn's model was sent) puts it on the message's ``meta.historySent``.
 *     ``task_created`` is the stream's first frame; it stores the turn's
 *     ``taskId`` on the message (Stop and reattach use it) and leaves the
 *     status alone.
 *     A failed turn (``error``, or ``end`` with
 *     ``stop_reason=error``) sets status error and stores a normalized
 *     ``ChatTurnError`` on ``meta.error``. Streamed content is kept as-is and
 *     the failure text never becomes assistant content, so UIs render the
 *     failure as a notice instead of the agent's reply. ``end`` with
 *     ``stop_reason=cancelled`` is a stopped turn: status success, partial
 *     content kept, no error, and a step still running (a model call's
 *     activity row) marked ``stopped``.
 *
 *     A tool call a workflow step runs (``workflow_step_id`` on its started
 *     frame) keeps that as ``workflowStepId``; the step's own row stands for it.
 *
 *     ``reasoning_step`` frames are kept in order (``reasoningSteps``) and each
 *     workflow step's latest frame by step (``workflowSteps``), so no step
 *     frame is lost between two reads of the message.
 *
 *     ``stopped`` is a client-side event a UI feeds in when the user stops a
 *     turn (the stream is closed, so no ``end`` arrives). It ends the message
 *     as success with ``meta.stopped``, clears ``meta.thinkingState``,
 *     marks every agent slice's thinking and content complete, and marks
 *     a step still running ``stopped``.
 *
 *     ``thinking`` frames time each agent's thinking: a model call's first
 *     open frame starts a segment and its ``is_complete`` frame (or a stop
 *     or suspend) adds it to the slice's ``thinkingMs``; when that frame
 *     carries the server's ``thinking_ms`` (timed from the request) it is
 *     used instead. Time spent in tools between model calls is not counted. A later model call's thinking
 *     joins the slice's ``thinkingText`` after a blank line.
 *
 *     Tool frames match their call by ``tool_call_id``. A failed call (``tool_execution_failed``, or completed with
 *     status ``error``) keeps the frame's user-safe ``error``, its ``code``
 *     as ``errorCode`` and ``error_ref`` as ``errorRef``; completed with
 *     status ``auth_required`` is stored as that status.
 *
 *     Budget-stop Continue (issue #188): ``end.stop_reason`` of
 *     ``max_iterations`` / ``max_model_calls`` is stored on message meta so
 *     UIs can offer an explicit Continue action (``continue_after_budget``).
 *
 * Dependencies:
 *     - ./errors: ChatTurnError normalization for error frames
 *
 * Usage:
 *     import {
 *       type ChatMessage, type ChatInput, type ChatOutput,
 *       reduceChatEvent,
 *     } from "@motet/client";
 *
 *     const msg = reduceChatEvent(currentMessage, { event: "token", data: { t: "Hello" } });
 *     const failure = turnErrorOf(msg.message); // ChatTurnError | null
 */

import {
  type AgentStreamSlice,
  DEFAULT_STREAM_AGENT_KEY, type ActivityRow, type ServerQuestion, type SpawnChildCard, type WorkflowStepEvent,
} from "../types/index.ts";
import { asSpawnChildCards } from "../utils/assistantTurn.ts";
import { withSteerTaken, withSteered, withoutUnread } from "../utils/joinedMessages.ts";
import { asHistorySent } from "../utils/historySent.ts";
import { knownCostUsd, knownThinkingMs, positiveLoopStep, workflowStepKey } from "../utils/formatting.ts";
import { chatTurnErrorFrom, isChatTurnError, type ChatTurnError } from "./errors.ts";

function eventCostUsd(data: unknown): number | undefined {
  if (!data || typeof data !== "object") return undefined;
  const amount = knownCostUsd((data as { cost_usd?: unknown }).cost_usd);
  return amount ?? undefined;
}

function withRunningCost(
  prev: Record<string, unknown>,
  data: unknown,
): Record<string, unknown> {
  const costUsd = eventCostUsd(data);
  return costUsd != null ? { ...prev, costUsd } : prev;
}

// ─────────────────────────────────────────────────────────────────────────────
// PROTOCOL TYPES
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Canonical media part. Produced by the backend for
 * artifact-backed media such as generated images. Mirrors the serialized
 * `MediaPart` (exclude_none) shape from the runtime.
 */
export type MediaPart = {
  /** Always "media" for canonical media parts. */
  type?: string;
  /** "image" | "audio" | "video" | "file". */
  media_type?: string;
  /** MIME type, e.g. "image/png". */
  mime_type?: string;
  /** Stored artifact id; fetch bytes via /api/v1/artifacts/{id}/preview. */
  artifact_id?: string;
  /** Optional direct URL (when not artifact-backed). */
  url?: string;
  /** Optional filename / alt text for accessibility. */
  filename?: string;
  alt?: string;
};

/**
 * A place in the person's files that the turn's file tools showed the model
 * (``core.search_artifacts``, ``core.artifact_read``), carried on the turn's
 * ``end`` frame and on conversation history. ``cited`` marks the places the
 * reply names; show those as the reply's sources.
 */
export type FileCitation = {
  /** Number within the turn, in the order the model first saw it ("S1"). */
  citation_id: string;
  kind: "file";
  artifact_id: string;
  /** The file's name. */
  file: string;
  page?: number;
  section?: string;
  /** The passage's sentences that best match the search and the reply. */
  snippet?: string;
  /** Display label: file, page and section. */
  label: string;
  tool_name?: string;
  /** Where to download the file's bytes (needs the session's auth). */
  api_path: string;
  cited: boolean;
  /** Another person's file shared with the project. */
  project_file?: boolean;
};

/**
 * A web page or record the turn's tools showed the model: a ``core.web_search``
 * result, a bundle tool's ``sources`` entry or an MCP tool's resource link.
 * It has a ``url`` (http or https) or only a ``record_id`` in the tool's own system.
 */
export type LinkCitation = {
  citation_id: string;
  kind: "link";
  /** The link's title, plain text. */
  title: string;
  url?: string;
  record_id?: string;
  /** Who returned it: core.web_search, the bundle, or the MCP server. */
  source?: string;
  page?: number;
  snippet?: string;
  /** Display label: title and page. */
  label: string;
  tool_name?: string;
  cited: boolean;
};

/** A source the turn's tools showed the model: a file place or a link. */
export type TurnCitation = FileCitation | LinkCitation;

/** Whether a citation is a link (a web page or a record), not a file place. */
export function isLinkCitation(citation: TurnCitation): citation is LinkCitation {
  return citation.kind === "link";
}

/** The citations of a frame or history row, keeping only well-formed ones. */
export function asTurnCitations(value: unknown): TurnCitation[] {
  if (!Array.isArray(value)) return [];
  return value.filter((c): c is TurnCitation => {
    if (!c || typeof c !== "object" || typeof c.citation_id !== "string") return false;
    if (c.kind === "link") {
      return typeof c.title === "string" && (typeof c.url === "string" || typeof c.record_id === "string");
    }
    return c.kind === "file" && typeof c.artifact_id === "string" && typeof c.api_path === "string";
  });
}

/**
 * Chat message in a Motet conversation.
 * Used for both user input and assistant responses.
 */
export type ChatMessage = {
  id?: string;
  role: "user" | "assistant" | "system" | "tool";
  content: string;
  status?: "local" | "loading" | "updating" | "success" | "error";
  taskId?: string;
  meta?: Record<string, any>;
  attachments?: Array<{
    artifact_id: string;
    filename: string;
    content_type: string;
    bytes: number;
  }>;
  /** Assistant-generated media (e.g. images) surfaced on the turn end. */
  media?: MediaPart[];
  /** Places in the person's files the turn's file tools showed the model. */
  citations?: TurnCitation[];
  /** The conversations a person's message mentions, by id. */
  mentions?: string[];
};

/** Client-side event name for a turn the user stopped. */
/** How much of a running tool call's live output a message keeps: the last this many characters. */
export const LIVE_OUTPUT_KEEP_CHARS = 64 * 1024;

export const STOPPED_CHAT_EVENT = "stopped";

/** A tool execution with ``text`` added to its live output, the last ``LIVE_OUTPUT_KEEP_CHARS`` kept. */
function withLiveOutput(execution: any, text: string, truncated: boolean): any {
  const output = String(execution.output || "") + text;
  const clipped = output.length > LIVE_OUTPUT_KEEP_CHARS;
  return {
    ...execution,
    output: clipped ? output.slice(-LIVE_OUTPUT_KEEP_CHARS) : output,
    ...(clipped || execution.outputClipped ? { outputClipped: true } : {}),
    ...(truncated ? { outputTruncated: true } : {}),
  };
}

/** Typed Continue user message after a budget stop (issue #188). */
export const CONTINUE_AFTER_BUDGET_USER_MESSAGE =
  "Continue working on this task.";

/** ``stop_reason`` values that should offer an explicit Continue affordance. */
export const BUDGET_STOP_REASONS = new Set([
  "max_iterations",
  "max_model_calls",
]);

export function isBudgetStopReason(stopReason: unknown): boolean {
  return (
    typeof stopReason === "string" && BUDGET_STOP_REASONS.has(stopReason)
  );
}

/** The turn failure stored on a message by ``reduceChatEvent``, or null. */
export function turnErrorOf(message: Pick<ChatMessage, "meta"> | null | undefined): ChatTurnError | null {
  const err = message?.meta?.error;
  return isChatTurnError(err) ? err : null;
}

/** The task of the turn that starts next in the conversation, on a turn's last frame; "" when none does. */
function nextTaskIdOf(data: unknown): string {
  const id = data && typeof data === "object" ? (data as { next_task_id?: unknown }).next_task_id : undefined;
  return typeof id === "string" ? id.trim() : "";
}

/** Synthetic SSE ``error`` frame for a failure that happened outside the stream. */
export function chatErrorOutput(error: ChatTurnError): ChatOutput {
  return {
    event: "error",
    data: {
      error: error.message,
      message: error.message,
      code: error.code,
      retryable: error.retryable,
      retry_after_seconds: error.retryAfterSeconds,
      ...(error.status != null ? { status: error.status } : {}),
      ...(error.taskId ? { task_id: error.taskId } : {}),
      ...(error.agentId ? { agent_id: error.agentId } : {}),
    },
  };
}

/**
 * Request payload for /api/v1/chat.
 */
export type ChatInput = {
  messages: Array<{
    role: string;
    content: string;
    attachments?: Array<{
      artifact_id: string;
      filename: string;
      content_type: string;
      bytes: number;
    }>;
  }>;
  overrides?: Record<string, any>;
  conversation_id?: string;
  agent_id?: string;
  surface_id?: string;
  /**
   * Other conversations of the person's that the message mentions. For this turn the agent may ask their agents
   * without a confirmation, and they read the message. At most 5.
   */
  mentions?: Array<{ conversation_id: string }>;
  /** A new turn with a fresh budget, after one that stopped at its limit of steps or model calls. */
  continue_after_budget?: boolean;
  /** Per-turn options: ``mode`` (auto, no_tools, agentic), ``page_context``, ``max_tools``. */
  context?: Record<string, unknown>;
  /**
   * What a message does while a turn of its conversation runs. Without it the message joins that turn.
   * ``queue`` waits for its own turn, ``interrupt`` stops the running turn first, ``refuse`` fails (409).
   */
  if_running?: "interrupt" | "refuse" | "queue";
};

/**
 * Single parsed SSE event from the chat stream.
 */
export type ChatOutput = {
  event?: string;
  data?: any;
};

// ─────────────────────────────────────────────────────────────────────────────
// HELPERS
// ─────────────────────────────────────────────────────────────────────────────

/** Positive loop iteration from an SSE payload or a previous slice. */
export function loopStepFromUnknown(data: unknown, fallback?: number): number | undefined {
  if (data && typeof data === "object") {
    const fromPayload = positiveLoopStep((data as { step?: unknown }).step);
    if (fromPayload != null) return fromPayload;
  }
  return positiveLoopStep(fallback);
}

/**
 * Resolve the per-agent stream key from an SSE event payload.
 * Falls back to DEFAULT_STREAM_AGENT_KEY when no agent_id is present.
 */
export function streamAgentKeyFromData(data: unknown): string {
  if (
    data &&
    typeof data === "object" &&
    typeof (data as { agent_id?: string }).agent_id === "string"
  ) {
    const id = (data as { agent_id: string }).agent_id.trim();
    if (id.length > 0) return id;
  }
  return DEFAULT_STREAM_AGENT_KEY;
}

/**
 * Keep a step frame on its agent slice. A client reads the slice at most
 * every few tens of milliseconds, so a frame must not replace the one before
 * it: ``reasoning_step`` frames are appended, and a ``workflow_step`` frame
 * replaces only its own step's (``workflowStepKey``), so a fast step's
 * ``completed`` survives the next step's ``started``.
 */
function stepFrameFields(event: string, prev: Record<string, any>, data: any): Record<string, any> {
  if (event === "reasoning_step") return { reasoningSteps: [...(prev.reasoningSteps || []), data] };
  if (event !== "workflow_step") return { [event]: data };
  const key = workflowStepKey(data || {});
  const steps: WorkflowStepEvent[] = prev.workflowSteps || [];
  const at = steps.findIndex((step) => workflowStepKey(step) === key);
  return { workflowSteps: at >= 0 ? steps.map((step, i) => (i === at ? data : step)) : [...steps, data] };
}

/**
 * Add one thinking frame's timing to an agent slice. A model call's first
 * open frame starts a segment (``thinkingSegmentStartedAt``) and its
 * ``is_complete`` frame (or the turn stopping) closes it into
 * ``thinkingMs``, so tool time between model calls is not counted. A
 * closing frame that carries the server's ``thinking_ms`` (``measuredMs``)
 * adds that instead: the server times from the request, before any
 * thinking text arrives.
 */
export function withThinkingTime(
  prev: Record<string, any>,
  closes: boolean,
  now: number,
  measuredMs?: number,
): Record<string, any> {
  const startedAt = prev.thinkingSegmentStartedAt;
  if (!closes) {
    return typeof startedAt === "number" ? prev : { ...prev, thinkingSegmentStartedAt: now };
  }
  const segment = measuredMs ?? (typeof startedAt === "number" ? Math.max(0, now - startedAt) : null);
  if (segment == null) return prev;
  const next: Record<string, any> = {
    ...prev,
    thinkingMs: (typeof prev.thinkingMs === "number" ? prev.thinkingMs : 0) + segment,
  };
  delete next.thinkingSegmentStartedAt;
  return next;
}

/**
 * Immutably update one agent's slice inside meta.agentStreams.
 * Returns the resolved agent key and the fully-constructed meta object.
 */
/** A slice's activity rows with every row still running marked ``stopped`` (the turn will not end them). */
function stopRunningActivities(slice: Record<string, unknown>): { activities?: ActivityRow[] } {
  const rows = slice.activities as ActivityRow[] | undefined;
  if (!Array.isArray(rows)) return {};
  return { activities: rows.map((row) => (row.status === "running" ? { ...row, status: "stopped", detail: undefined } : row)) };
}

/** ``streams`` with every background call still out marked ``no_result``: the turn ended, so nothing reads its result. */
function endBackgroundCalls(streams: Record<string, Record<string, unknown>>): Record<string, Record<string, unknown>> {
  return Object.fromEntries(Object.entries(streams).map(([aid, slice]) => {
    const rows = slice.toolExecutions as AgentStreamSlice["toolExecutions"];
    if (!rows?.some((row) => row.background && row.status === "running")) return [aid, slice];
    return [aid, { ...slice, toolExecutions: rows.map((row) =>
      row.background && row.status === "running" ? { ...row, status: "no_result" } : row) }];
  }));
}

/** How many calls the agent started without waiting are still out, over ``messages``. */
export function backgroundCallCount(messages: ReadonlyArray<{ meta?: Record<string, any> } | undefined>): number {
  let count = 0;
  for (const message of messages) {
    for (const slice of Object.values((message?.meta?.agentStreams || {}) as Record<string, AgentStreamSlice>)) {
      count += (slice?.toolExecutions || []).filter((row) => row.background && row.status === "running").length;
    }
  }
  return count;
}

/**
 * Every agent stream of a turn that stopped or suspended, marked finished:
 * thinking and content complete, an open thinking segment added to
 * ``thinkingMs``. ``{ agentStreams }`` to spread into the message meta, or
 * nothing when the turn had no streams. With ``stopped`` a step still
 * running (an activity row) is marked ``stopped``.
 */
function closeAgentStreams(
  meta: Record<string, any>,
  stopped = false,
): { agentStreams?: Record<string, Record<string, unknown>> } {
  const streams = (meta.agentStreams || {}) as Record<string, Record<string, unknown>>;
  const now = Date.now();
  const closed: Record<string, Record<string, unknown>> = {};
  for (const [aid, slice] of Object.entries(streams)) {
    closed[aid] = {
      ...withThinkingTime(slice, true, now),
      thinkingComplete: true,
      contentComplete: true,
      thinkingState: null,
      ...(stopped ? stopRunningActivities(slice) : {}),
    };
  }
  if (Object.keys(closed).length === 0) return {};
  return { agentStreams: stopped ? endBackgroundCalls(closed) : closed };
}

export function withAgentStream(
  base: ChatMessage,
  data: unknown,
  updater: (prevSlice: Record<string, any>) => Record<string, any>,
): { aid: string; meta: Record<string, any> } {
  const aid = streamAgentKeyFromData(data);
  const prevRoot = base.meta || {};
  const streams = { ...(prevRoot.agentStreams || {}) };
  streams[aid] = updater({ ...(streams[aid] || {}) });
  return { aid, meta: attachSpawnChildConversationIds({ ...prevRoot, agentStreams: streams }) };
}

/** Copy ``child_conversation_id`` from spawn cards onto the matching agent stream. */
export function attachSpawnChildConversationIds(meta: Record<string, any>): Record<string, any> {
  const cards = asSpawnChildCards(meta.spawn_children);
  if (!cards.length) return meta;
  const streams = { ...(meta.agentStreams || {}) };
  let changed = false;
  for (const card of cards) {
    const aid = String(card.agent_id || "").trim();
    if (!aid) continue;
    const prev = streams[aid] || {};
    if (prev.childConversationId === card.child_conversation_id) continue;
    streams[aid] = { ...prev, childConversationId: card.child_conversation_id };
    changed = true;
  }
  return changed ? { ...meta, agentStreams: streams } : meta;
}

/** A turn's cards with those a frame brings: a known sub-agent's card is updated in place, a new one is added. */
function mergeSpawnChildCards(shown: unknown, brought: unknown): SpawnChildCard[] {
  const cards = new Map(asSpawnChildCards(shown).map((card) => [card.child_conversation_id, card]));
  for (const card of asSpawnChildCards(brought)) {
    cards.set(card.child_conversation_id, { ...cards.get(card.child_conversation_id), ...card });
  }
  return [...cards.values()];
}

// ─────────────────────────────────────────────────────────────────────────────
// SSE EVENT REDUCER
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Result of reducing a single SSE event against the current message state.
 */
export type ReduceResult = {
  message: ChatMessage;
  /** Resolved agent key for this event (useful for debug logging). */
  agentKey: string;
};

/**
 * Framework-agnostic reducer that applies a single SSE event to a ChatMessage.
 *
 * Given the current message state and a parsed SSE chunk, returns the updated
 * message. This encodes the canonical Motet SSE protocol so any UI framework
 * can consume the chat stream without reimplementing event handling.
 */
export function reduceChatEvent(
  originMessage: ChatMessage | undefined,
  chunk: ChatOutput | undefined,
): ReduceResult {
  const base: ChatMessage = originMessage || {
    role: "assistant",
    content: "",
  };

  if (!chunk) {
    return { message: { ...base, status: "success" }, agentKey: DEFAULT_STREAM_AGENT_KEY };
  }

  let { event, data } = chunk;

  event = typeof event === "string" ? event.trim() : event;

  if (typeof data === "string") {
    data = data.trim();
    try {
      data = JSON.parse(data);
    } catch {
      // keep as string
    }
  }

  switch (event) {
    case "task_created": {
      // The turn's first frame: its task id, for Stop and for reattaching
      // after a dropped connection. The bubble stays as it was (loading).
      const taskId =
        data && typeof data === "object" && typeof (data as { task_id?: unknown }).task_id === "string"
          ? (data as { task_id: string }).task_id.trim()
          : "";
      return {
        message: taskId ? { ...base, taskId } : base,
        agentKey: DEFAULT_STREAM_AGENT_KEY,
      };
    }

    case "steered":
      return { message: withSteered(base, data), agentKey: streamAgentKeyFromData(data) };

    case "steer_taken":
      return { message: withSteerTaken(base, data), agentKey: streamAgentKeyFromData(data) };

    case "token": {
      const tok = typeof data === "string" ? data : data?.t ?? "";
      const newContent = `${base.content || ""}${tok}`;
      const { aid, meta } = withAgentStream(base, data, (prev) => ({
        ...prev,
        contentText: `${prev.contentText || ""}${String(tok || "")}`,
      }));
      return {
        message: { ...base, content: newContent, meta, status: "updating" },
        agentKey: aid,
      };
    }

    case "thinking": {
      const text = typeof data === "object" ? data?.text ?? "" : "";
      const isComplete =
        typeof data === "object" ? data?.is_complete ?? false : false;
      const measuredMs = typeof data === "object" ? knownThinkingMs(data?.thinking_ms) : undefined;
      const now = Date.now();
      const { aid, meta } = withAgentStream(base, data, (prev) => {
        const delta = typeof text === "string" ? text : String(text);
        const before = prev.thinkingText ?? "";
        // A later model call's thinking starts a new paragraph, as in the stored trace.
        const newCall = typeof prev.thinkingSegmentStartedAt !== "number" && !!before && !!delta;
        return {
          ...withThinkingTime(prev, !!isComplete, now, measuredMs),
          thinkingText: before + (newCall ? "\n\n" : "") + delta,
          thinkingComplete: isComplete,
        };
      });
      return {
        message: { ...base, meta, status: "updating" },
        agentKey: aid,
      };
    }

    case "usage": {
      const { aid, meta } = withAgentStream(base, data, (prev) =>
        withRunningCost(prev, data),
      );
      return {
        message: { ...base, meta, status: "updating" },
        agentKey: aid,
      };
    }

    case "workflow_step":
    case "reasoning_step":
    case "conversation_analyzed": {
      const { aid, meta } = withAgentStream(base, data, (prev) => {
        const currentStep = loopStepFromUnknown(data, prev.currentStep);
        return {
          ...prev,
          ...stepFrameFields(event, prev, data),
          ...(currentStep != null ? { currentStep } : {}),
        };
      });
      const spawnChildren =
        data && typeof data === "object" && Array.isArray((data as { spawn_children?: unknown }).spawn_children)
          ? (data as { spawn_children: unknown[] }).spawn_children
          : [];
      const nextMeta = spawnChildren.length
        ? attachSpawnChildConversationIds({ ...meta, spawn_children: mergeSpawnChildCards(meta.spawn_children, spawnChildren) })
        : meta;
      return {
        message: {
          ...base,
          meta: nextMeta,
          status: "updating",
        },
        agentKey: aid,
      };
    }

    case "turn": {
      const state = typeof data === "object" ? data?.state : null;
      const { aid, meta } = withAgentStream(base, data, (prev) => ({
        ...prev,
        turn: data,
        thinkingState: state,
      }));
      return {
        message: {
          ...base,
          meta: { ...meta, thinkingState: state },
          status: "updating",
        },
        agentKey: aid,
      };
    }

    case "end":
    case "agent_turn_complete": {
      const endContent =
        typeof data === "object"
          ? data?.content ||
            data?.final_content ||
            data?.final_response ||
            data?.response ||
            ""
          : "";
      const stopReason =
        typeof data === "object" && typeof data?.stop_reason === "string"
          ? data.stop_reason
          : undefined;
      // A stopped turn (stop_reason "cancelled") is not a failure.
      const failed = stopReason === "error";
      // agent_turn_complete is one agent finishing inside the turn: its
      // failure stays on that agent's slice. Only ``end`` fails the turn.
      const isError = event === "end" ? base.status === "error" || failed : base.status === "error";
      // The error frame before this end carried the failure; keep whatever
      // was streamed before it.
      const sliceError: ChatTurnError | null = failed
        ? (event === "end" ? turnErrorOf(base) : null) ??
          chatTurnErrorFrom(typeof data === "object" ? data : undefined)
        : null;
      const turnError: ChatTurnError | null = isError
        ? turnErrorOf(base) ?? sliceError
        : null;
      const nextContent = isError || failed
        ? String(base.content || "")
        : base.content && base.content.length > 0
          ? base.content
          : String(endContent || "");
      const { aid, meta } = withAgentStream(base, data, (prev) => ({
        ...withRunningCost(prev, data),
        contentText: failed || isError
          ? String(prev.contentText || "")
          : prev.contentText && prev.contentText.length > 0
            ? prev.contentText
            : String(endContent || prev.contentText || ""),
        contentComplete: true,
        ...(sliceError || turnError ? { error: sliceError || turnError } : {}),
      }));
      // Surface assistant-generated media (e.g. images) carried on `end`.
      const endMedia =
        typeof data === "object" && Array.isArray(data?.media)
          ? (data.media as MediaPart[]).filter(
              (m) => m && (m.artifact_id || m.url),
            )
          : undefined;
      const endCitations = typeof data === "object" ? asTurnCitations(data?.citations) : [];
      // How much of the conversation the turn's model was sent: the turn's own record is on ``end``.
      const historySent = event === "end" && typeof data === "object" ? asHistorySent(data?.history_sent) : null;
      return {
        message: {
          ...base,
          content: nextContent,
          status: isError ? "error" : event === "end" ? "success" : "updating",
          taskId: data?.task_id || base.taskId,
          media: endMedia && endMedia.length > 0 ? endMedia : base.media,
          citations: endCitations.length > 0 ? endCitations : base.citations,
          meta: {
            ...(event === "end" && nextTaskIdOf(data) ? withoutUnread(meta) : meta),
            ...(event === "end" && nextTaskIdOf(data) ? { nextTaskId: nextTaskIdOf(data) } : {}),
            ...(event === "end" && meta.agentStreams ? { agentStreams: endBackgroundCalls(meta.agentStreams) } : {}),
            ...(event === "end" && stopReason === "cancelled" ? closeAgentStreams(meta, true) : {}),
            thinkingState: event === "end" ? null : meta.thinkingState,
            ...(historySent ? { historySent } : {}),
            ...(stopReason ? { stop_reason: stopReason } : {}),
            ...(turnError ? { error: turnError } : {}),
          },
        },
        agentKey: aid,
      };
    }

    case "suspended": {
      // The turn waits: for an approver (``approval``) or for the caller to run handed-back calls.
      // It is not loading any more; show what it said (an approval's notice) and keep the approval.
      const prevMeta = (base.meta || {}) as Record<string, any>;
      const said = typeof data === "object" ? String(data?.content || "") : "";
      const approval = typeof data === "object" && data?.approval && typeof data.approval === "object" ? data.approval : null;
      return {
        message: {
          ...base,
          content: base.content && base.content.length > 0 ? base.content : said,
          status: base.status === "error" ? "error" : "success",
          taskId: (typeof data === "object" && data?.task_id) || base.taskId,
          meta: {
            ...(nextTaskIdOf(data) ? withoutUnread(prevMeta) : prevMeta),
            ...(nextTaskIdOf(data) ? { nextTaskId: nextTaskIdOf(data) } : {}),
            ...closeAgentStreams(prevMeta),
            thinkingState: null,
            suspended: true,
            ...(approval ? { approval } : {}),
          },
        },
        agentKey: DEFAULT_STREAM_AGENT_KEY,
      };
    }

    case STOPPED_CHAT_EVENT: {
      const prevMeta = (base.meta || {}) as Record<string, any>;
      return {
        message: {
          ...base,
          status: base.status === "error" ? "error" : "success",
          meta: {
            ...prevMeta,
            ...closeAgentStreams(prevMeta, true),
            thinkingState: null,
            stopped: true,
          },
        },
        agentKey: DEFAULT_STREAM_AGENT_KEY,
      };
    }

    case "auth_required": {
      return {
        message: {
          ...base,
          status: "error",
          meta: { ...(base.meta || {}), auth_required: data },
        },
        agentKey: DEFAULT_STREAM_AGENT_KEY,
      };
    }

    case "tool_question": {
      // A question the running call's MCP server asks the person: shown until it is answered or closed.
      const askId = data?.ask_id ? String(data.ask_id) : "";
      if (!askId) return { message: { ...base, status: "updating" }, agentKey: DEFAULT_STREAM_AGENT_KEY };
      const open = ((base.meta?.serverQuestions as ServerQuestion[]) || []).filter((q) => q.askId !== askId);
      if (!data?.closed) {
        open.push({
          askId,
          toolCallId: String(data?.tool_call_id || ""),
          toolName: String(data?.tool_name || ""),
          serverId: String(data?.server_id || ""),
          message: String(data?.message || ""),
          schema: (data?.schema as ServerQuestion["schema"]) || {},
          expiresAt: typeof data?.expires_at === "number" ? data.expires_at : 0,
        });
      }
      return {
        message: { ...base, status: "updating", meta: { ...(base.meta || {}), serverQuestions: open } },
        agentKey: DEFAULT_STREAM_AGENT_KEY,
      };
    }

    case "mcp_not_installed": {
      // A server the organization has not installed: the turn goes on, and the message carries a notice per server.
      const missing = { ...((base.meta?.mcp_not_installed as Record<string, unknown>) || {}) };
      if (data?.service_id) missing[String(data.service_id)] = data;
      return {
        message: { ...base, meta: { ...(base.meta || {}), mcp_not_installed: missing } },
        agentKey: DEFAULT_STREAM_AGENT_KEY,
      };
    }

    case "seat_budget_full": {
      // A call refused at the organization's seat budget: the turn goes on, and the message carries the notice.
      return {
        message: { ...base, meta: { ...(base.meta || {}), seat_budget_full: data || {} } },
        agentKey: DEFAULT_STREAM_AGENT_KEY,
      };
    }

    case "conversation_offer": {
      // The agent offers a new chat on one topic: the turn goes on, and the message carries one card per offer.
      const offers = { ...((base.meta?.conversation_offer as Record<string, unknown>) || {}) };
      if (data?.offer_id) offers[String(data.offer_id)] = data;
      return {
        message: { ...base, meta: { ...(base.meta || {}), conversation_offer: offers } },
        agentKey: DEFAULT_STREAM_AGENT_KEY,
      };
    }

    case "keep_awake_offer": {
      // The agent asks the person to keep a workspace running: the turn goes on, and the message carries one card per
      // workspace (the latest ask for each).
      const offers = { ...((base.meta?.keep_awake_offer as Record<string, unknown>) || {}) };
      if (data?.conversation_id) offers[`${data.bundle_id || ""}/${data.skill_name || ""}`] = data;
      return {
        message: { ...base, meta: { ...(base.meta || {}), keep_awake_offer: offers } },
        agentKey: DEFAULT_STREAM_AGENT_KEY,
      };
    }

    case "error": {
      // The failure goes on meta.error, never on content: whatever the
      // agent streamed before the failure stays, and the UI shows the
      // error as a notice rather than as the agent's reply.
      const turnError = chatTurnErrorFrom(data);
      const aid = streamAgentKeyFromData(data);
      const prevRoot = base.meta || {};
      const streams = prevRoot.agentStreams as Record<string, Record<string, any>> | undefined;
      const nextMeta: Record<string, any> = { ...prevRoot, error: turnError, thinkingState: null };
      if (streams && streams[aid]) {
        nextMeta.agentStreams = {
          ...streams,
          [aid]: { ...streams[aid], error: turnError, contentComplete: true },
        };
      }
      return {
        message: {
          ...base,
          content: String(base.content || ""),
          status: "error",
          taskId: turnError.taskId || base.taskId,
          meta: nextMeta,
        },
        agentKey: aid,
      };
    }

    case "tool_execution_started": {
      const toolName = data?.tool_name || "unknown";
      const label = typeof data?.label === "string" && data.label.trim() ? data.label.trim() : undefined;
      const workflowStepId = typeof data?.workflow_step_id === "string" && data.workflow_step_id ? data.workflow_step_id : undefined;
      const toolCallId = data?.tool_call_id;
      const { aid, meta } = withAgentStream(base, data, (prev) => {
        const step = loopStepFromUnknown(data, prev.currentStep);
        return {
          ...prev,
          toolExecutions: [
            ...(prev.toolExecutions || []),
            {
              toolName,
              ...(label ? { label } : {}),
              ...(workflowStepId ? { workflowStepId } : {}),
              toolCallId,
              ...(data?.background === true ? { background: true } : {}),
              status: "running",
              startedAt: Date.now(),
              ...(step != null ? { step } : {}),
            },
          ],
        };
      });
      return {
        message: { ...base, meta, status: "updating" },
        agentKey: aid,
      };
    }

    case "tool_output": {
      // A running call's live output; the result still arrives on completion.
      const toolCallId = data?.tool_call_id;
      const skipped = typeof data?.skipped === "number" && data.skipped > 0 ? data.skipped : 0;
      // Output the server dropped to keep the view current shows as a gap marker.
      const text =
        (skipped ? `\n… ${skipped} bytes skipped …\n` : "") + (typeof data?.text === "string" ? data.text : "");
      const { aid, meta } = withAgentStream(base, data, (prev) => ({
        ...prev,
        toolExecutions: (prev.toolExecutions || []).map((t: any) =>
          t.toolCallId === toolCallId ? withLiveOutput(t, text, Boolean(data?.truncated)) : t,
        ),
      }));
      return {
        message: { ...base, meta, status: "updating" },
        agentKey: aid,
      };
    }

    case "activity": {
      // A step without a tool card (a model call): one row per activity_id, replaced as it changes.
      const activityId = data?.activity_id;
      if (!activityId) return { message: { ...base, status: "updating" }, agentKey: DEFAULT_STREAM_AGENT_KEY };
      const { aid, meta } = withAgentStream(base, data, (prev) => {
        const rows: ActivityRow[] = prev.activities || [];
        const existing = rows.find((row) => row.activityId === activityId);
        const step = loopStepFromUnknown({ step: data?.round }, existing?.step ?? prev.currentStep);
        const row: ActivityRow = {
          ...(existing || {}),
          activityId,
          label: String(data?.label || existing?.label || ""),
          status: String(data?.status || "running"),
          source: data?.source ?? existing?.source,
          // A finished row drops the running detail; a running update keeps the last one it had.
          detail: data?.status === "running" ? (data?.detail ?? existing?.detail) : undefined,
          model: data?.model ?? existing?.model,
          durationMs: data?.duration_ms ?? existing?.durationMs,
          ...(step != null ? { step } : {}),
          ...(data?.status === "failed"
            ? { error: data?.error, errorCode: data?.code, errorRef: data?.error_ref ?? undefined }
            : {}),
        };
        return {
          ...prev,
          activities: existing
            ? rows.map((r) => (r.activityId === activityId ? row : r))
            : [...rows, row],
        };
      });
      return {
        message: { ...base, meta, status: "updating" },
        agentKey: aid,
      };
    }

    case "tool_execution_completed":
    case "tool_execution_failed": {
      // A failure frame carries a user-safe ``error``, ``code`` and
      // ``error_ref`` (never the exception text). Completed with status
      // ``auth_required`` waits on the user; an ``auth_required`` frame follows.
      const toolCallId = data?.tool_call_id;
      const status =
        event === "tool_execution_failed"
          ? "failed"
          : data?.status === "success"
            ? "completed"
            : data?.status === "auth_required"
              ? "auth_required"
              : "error";
      const failed = status === "failed" || status === "error";
      const update = {
        status,
        durationMs: data?.duration_ms,
        completedAt: Date.now(),
        ...(event === "tool_execution_completed" ? { preview: data?.preview } : {}),
        ...(failed
          ? { error: data?.error, errorCode: data?.code, errorRef: data?.error_ref ?? undefined }
          : {}),
      };
      const { aid, meta } = withAgentStream(base, data, (prev) => ({
        ...prev,
        toolExecutions: (prev.toolExecutions || []).map((t: any) =>
          t.status === "running" && t.toolCallId === toolCallId ? { ...t, ...update }
            : t,
        ),
      }));
      return {
        message: { ...base, meta, status: "updating" },
        agentKey: aid,
      };
    }

    default: {
      return {
        message: { ...base, status: "updating" },
        agentKey: DEFAULT_STREAM_AGENT_KEY,
      };
    }
  }
}
