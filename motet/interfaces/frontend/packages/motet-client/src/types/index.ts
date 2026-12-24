/**
 * Motet Client - Stream and Request Types
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     The shapes of what the chat stream carries and what the reducer keeps
 *     on a message: a parsed stream frame, an agent's slice of a turn
 *     (thinking, text, tool rows, activity rows), reasoning and workflow
 *     steps, spawn-child cards, a question an MCP server asks, the request
 *     overrides a turn may carry, and an approval request.
 *
 * Dependencies:
 *     - None (types-only module, one constant)
 *
 * Usage:
 *     import type { SSEvent, AgentStreamSlice, ServerQuestion } from "@motet/client";
 */

// ─────────────────────────────────────────────────────────────────────────────
// EVENT TYPES
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Parsed Server-Sent Event from SSE streams.
 */
export type SSEvent = {
  /** Event type name (e.g., "message", "event_bus") */
  event: string;
  /** Parsed event payload (JSON object or raw string) */
  data: any;
  /** The frame's ``id:`` line (its task stream entry id), when the server sent one. */
  id?: string;
};

// ─────────────────────────────────────────────────────────────────────────────
// SSE PROTOCOL TYPES — Backend event contract shapes
// ─────────────────────────────────────────────────────────────────────────────

/** Qualified registry id from SSE; default bucket when absent. */
export const DEFAULT_STREAM_AGENT_KEY = "__default__";

/** Reasoning step event from ReAct-style reasoning. */
export type ReasoningStepEvent = {
  kind?: string;
  task_id?: string;
  trace_id?: string;
  source?: string;
  strategy?: string;
  step?: number;
  thought?: string;
  action?: string | null;
  observation?: string | null;
};

/** Workflow step event from workflow execution. */
export type WorkflowStepEvent = {
  kind?: string;
  task_id?: string;
  trace_id?: string;
  source?: string;
  workflow_id?: string;
  workflow_name?: string;
  step_id?: string;
  step_name?: string;
  command_type?: string;
  status?: string;
  duration_ms?: number;
  /** User-safe message when status is ``failed``. */
  error?: string;
  /** Stable failure code (``step_failed``, ``timeout``, ...). */
  code?: string;
  retryable?: boolean;
  retry_after_seconds?: number | null;
  /** Reference that finds the full error in the server logs. */
  error_ref?: string | null;
  timestamp?: string;
};

/** One model call stored with a turn, as its live ``activity`` row read (sidebar Step N). */
export type ModelCallRow = {
  /** The row's label (``Calling the model``). */
  label: string;
  /** ``done`` or ``failed``. */
  status: string;
  /** Loop round the call ran in. */
  step?: number;
  duration_ms?: number;
  /** The model that answered. */
  model?: string;
};

/** Short tool row stored for conversation reload (sidebar Step N). */
export type ToolSummaryRow = {
  tool_name: string;
  /** The tool's plain-word row label, as its live ``tool_execution_started`` frame carried it. */
  label?: string;
  /** ``success``, ``error``, ``auth_required``, or ``no_result``: a background call the turn ended without. */
  status: string;
  /** Public error code of a failed call (tool_failed, timeout, ...) */
  code?: string;
  preview?: string;
  step?: number;
  duration_ms?: number;
  /** The end of what a command printed (stdout, then stderr), kept with the call for reload. */
  output?: string;
  /** The new-chat card this call showed (``core.start_conversation``), kept for reload. */
  conversation_offer?: ConversationOffer;
};

/** A card offering a new chat on one topic of a conversation; the person's click creates it. */
export type ConversationOffer = {
  /** Pass to ``startConversationFrom``; one card creates one chat */
  offer_id: string;
  title: string;
  /** What the new chat starts from, written by the agent */
  brief: string;
  /** ``discuss`` opens the chat for the person to write in; ``do`` also sends the brief as their message */
  mode: "discuss" | "do";
};

/** One line under a step in the reasoning panel: its text and, for a command, the output it printed. */
export type StepLine = {
  text: string;
  /**
   * Words in ``text`` that show more on hover: ``model`` on a model call shows the model's name, and a
   * labelled tool's label shows the tool's name.
   */
  hint?: { term: string; title: string };
  output?: string;
  /** Earlier output was dropped to keep the window bounded. */
  outputClipped?: boolean;
};

/** Card pointer from a parent turn to an isolated spawn-child conversation. */
export type SpawnChildCard = {
  child_conversation_id: string;
  agent_id?: string;
  turn_agent_id?: string;
  title: string;
  preview?: string;
  cost_usd?: number;
  thinking_text?: string;
  /** How long the child thought, in milliseconds (with thinking_text) */
  thinking_ms?: number;
  /** The child's model calls (parent-rail reload) */
  model_calls?: ModelCallRow[];
  tool_summaries?: ToolSummaryRow[];
};

/** One field of a question an MCP server asks the person (a flat form: text, a number or a yes/no). */
export type ServerQuestionField = {
  type?: "string" | "number" | "integer" | "boolean";
  title?: string;
  description?: string;
  enum?: Array<string | number>;
  default?: string | number | boolean;
};

/** A question the running call's MCP server asks the person (``tool_question`` frames), open until closed. */
export type ServerQuestion = {
  askId: string;
  toolCallId: string;
  toolName: string;
  serverId: string;
  /** The server's own words. */
  message: string;
  schema: { properties?: Record<string, ServerQuestionField>; required?: string[] };
  /** Unix seconds after which the server is told nobody answered. */
  expiresAt: number;
};

/** One ``activity`` frame's row: a step such as a model call, updated in place until it ends. */
export type ActivityRow = {
  activityId: string;
  label: string;
  /** ``running``, ``done`` or ``failed``; ``stopped`` when the turn was stopped while it ran. */
  status: string;
  /** ``motet`` for Motet's own steps, or a bundle's id. */
  source?: string;
  /** More about a running step (``Preparing core.code_shell``). */
  detail?: string;
  /** The model a model call resolved, once known. */
  model?: string;
  durationMs?: number;
  /** Loop round the row belongs to. */
  step?: number;
  /** User-safe failure message, stable code and log reference on a failed row. */
  error?: string;
  errorCode?: string;
  errorRef?: string;
};

/** Per-agent payload merged in chat message meta.agentStreams (task-stream attribution). */
export type AgentStreamSlice = {
  contentText?: string;
  contentComplete?: boolean;
  thinkingText?: string;
  thinkingComplete?: boolean;
  /** Milliseconds this agent spent thinking (live: closed segments; reload: the stored time). */
  thinkingMs?: number;
  /** Model calls restored from history (live turns draw them from ``activities``). */
  modelCalls?: ModelCallRow[];
  /** When the open thinking segment started (``Date.now()``); absent between model calls. */
  thinkingSegmentStartedAt?: number;
  /** Every ``reasoning_step`` frame this turn, in order (none is dropped between renders). */
  reasoningSteps?: ReasoningStepEvent[];
  /** Every workflow step's latest ``workflow_step`` frame, one per step (``workflowStepKey``). */
  workflowSteps?: WorkflowStepEvent[];
  toolExecutions?: Array<{
    toolName?: string;
    /** The tool's plain-word row label from ``tool_execution_started``; absent when the tool has none. */
    label?: string;
    /** Set when a workflow step ran this call; the step's own row shows it. */
    workflowStepId?: string;
    toolCallId?: string;
    /** The agent does not wait for the call: it runs until its result, or the turn's end (status ``no_result``). */
    background?: boolean;
    status?: string;
    preview?: string;
    durationMs?: number;
    /** User-safe failure message from the tool frame. */
    error?: string;
    /** Stable failure code (``tool_failed``, ``timeout``, ...). */
    errorCode?: string;
    /** Reference that finds the full error in the server logs. */
    errorRef?: string;
    startedAt?: number;
    completedAt?: number;
    /** Loop iteration when the tool started; used to rebuild Step N after a conversation switch. */
    step?: number;
    /** The call's live output so far (``tool_output`` frames), its last ``LIVE_OUTPUT_KEEP_CHARS``. */
    output?: string;
    /** Earlier live output was dropped past ``LIVE_OUTPUT_KEEP_CHARS``. */
    outputClipped?: boolean;
    /** The live output stopped at the server's cap; the result carries the rest. */
    outputTruncated?: boolean;
  }>;
  /** Rows of what the turn is doing that have no tool card (``activity`` frames), by ``activityId``. */
  activities?: ActivityRow[];
  /** Latest loop iteration from reasoning_step; copied onto new toolExecutions. */
  currentStep?: number;
  toolSummaries?: ToolSummaryRow[];
  /** Priced loop estimate for this agent; omitted when unknown. */
  costUsd?: number;
  turn?: unknown;
  thinkingState?: string | null;
  [key: string]: unknown;
};

/** One right-sidebar column: steps and cost for a single agent id. */
export type AgentReasoningPanel = {
  agentKey: string;
  /** Short id segment (e.g. `default` for `core.default`) when no registry name */
  displayLabel: string;
  /** Human-readable name from agent registry (`display_name`) when available */
  agentName: string;
  /** Items for reasoning chain display */
  thoughtChainItems: unknown[];
  thinkingText: string | null;
  thinkingComplete: boolean;
  /** True when this agent has started thinking; the rail does not show the text. */
  thinkingStarted?: boolean;
  /** True while this agent is still thinking; rail shows a spinner, not the text. */
  thinkingActive?: boolean;
  /** Priced estimate for this agent; omitted when unknown. */
  costUsd?: number | null;
};

// ─────────────────────────────────────────────────────────────────────────────
// REQUEST OVERRIDE TYPES
// ─────────────────────────────────────────────────────────────────────────────

export type { Overrides, ReasoningEffort } from "./overrides.ts";
export type { ApprovalCall, ApprovalDetail, ApprovalShell, ApprovalStatus, ApprovalView } from "./approvals.ts";
