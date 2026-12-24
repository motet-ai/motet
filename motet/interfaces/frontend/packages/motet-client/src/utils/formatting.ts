/**
 * Motet Client - Execution Status Formatting
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Pure formatting functions for rendering execution status lines
 *     (workflow steps, tool executions, activity rows such as a model call)
 *     with consistent emoji-prefixed style.
 *     formatThinkingTitle names a finished thinking block by how long
 *     the agent thought; knownThinkingMs reads a stored ``thinking_ms``. countText words a count: "1 chat", "3 chats".
 *
 * Usage:
 *     import { formatExecutionStatusLine } from "@motet/client";
 *
 *     formatExecutionStatusLine("web_search", "completed", { durationMs: 320 })
 *     // → "✅ web_search completed (320ms)"
 *
 *     A stored or live tool row with a ``label`` reads as its activity
 *     line instead: "✅ Reading a web page (9.0s)".
 */

import type { ModelCallRow, StepLine, ToolSummaryRow } from "../types/index.ts";

export type { ModelCallRow, StepLine, ToolSummaryRow };

/** Positive loop iteration, or undefined when the value is missing or not a step. */
export function positiveLoopStep(value: unknown): number | undefined {
  const parsed = typeof value === "number" ? value : Number(value);
  if (Number.isFinite(parsed) && parsed > 0) return parsed;
  return undefined;
}

/**
 * The failure text worth showing after "X failed" on a status line: the
 * frame's message when its code is more specific than the generic
 * ``tool_failed`` / ``step_failed`` (whose message only repeats that).
 */
export function failureDetail(error: unknown, code: unknown): string | undefined {
  if (code === "tool_failed" || code === "step_failed") return undefined;
  return typeof error === "string" && error ? error : undefined;
}

/** A tool row's status as its line shows it: a running call the agent does not wait for is ``background``. */
export function toolRowStatus(row: { status?: string; background?: boolean }): string {
  return row.background && row.status === "running" ? "background" : row.status || "";
}

/** Format a status line for an execution event (workflow_step, tool execution, etc.). */
export function formatExecutionStatusLine(
  name: string,
  status: string,
  opts: { durationMs?: number; error?: string } = {}
): string | null {
  const durationStr = opts.durationMs ? ` (${opts.durationMs}ms)` : "";
  const errorStr = opts.error ? `: ${String(opts.error).slice(0, 50)}` : "";
  switch (status) {
    case "started":
    case "running":
      return `⚙️ Executing ${name}...`;
    case "completed":
    case "success":
      return `✅ ${name} completed${durationStr}`;
    case "failed":
    case "error":
      return `❌ ${name} failed${errorStr}${durationStr}`;
    case "auth_required":
      return `🔐 ${name} needs authorization`;
    case "background":
      return `⏳ ${name}: running in background`;
    case "no_result":
      return `⏹️ ${name}: no result${durationStr}`;
    default:
      return null;
  }
}

/** The rail line for one ``activity`` row: running (with its detail), done, failed, or stopped by the person. */
export function formatActivityLine(
  label: string,
  status: string,
  opts: { detail?: string; durationMs?: number; error?: string } = {}
): string | null {
  const name = (label || "").trim();
  if (!name) return null;
  const seconds = opts.durationMs != null ? ` (${(opts.durationMs / 1000).toFixed(1)}s)` : "";
  switch (status) {
    case "running":
      return opts.detail ? `⏳ ${name}: ${opts.detail}` : `⏳ ${name}…`;
    case "done":
      return `✅ ${name}${seconds}`;
    case "failed":
      return `❌ ${name} failed${opts.error ? `: ${String(opts.error).slice(0, 50)}` : ""}${seconds}`;
    case "stopped":
      return `⏹️ ${name}: stopped${seconds}`;
    default:
      return null;
  }
}

/** A tool row with a plain-word label reads like an activity row: running, done, failed, or waiting on sign-in. */
export function formatLabelledExecutionLine(
  label: string,
  status: string,
  opts: { durationMs?: number; error?: string } = {}
): string | null {
  switch (status) {
    case "started":
    case "running":
      return formatActivityLine(label, "running");
    case "completed":
    case "success":
      return formatActivityLine(label, "done", opts);
    case "failed":
    case "error":
      return formatActivityLine(label, "failed", opts);
    case "auth_required":
      return label.trim() ? `🔐 ${label.trim()} needs authorization` : null;
    case "background":
      return formatActivityLine(label, "running", { detail: "running in background" });
    case "no_result":
      return label.trim() ? `⏹️ ${label.trim()}: no result` : null;
    default:
      return null;
  }
}

/** True when a reasoning_step thought is loop conductor noise, not a tool line. */
export function isConductorSidebarThought(thought: string): boolean {
  const text = (thought || "").trim();
  if (!text) return false;
  if (/^Starting agentic loop iteration \d+$/.test(text)) return true;
  if (text.startsWith("LLM decided to use:")) return true;
  if (text === "LLM provided final response") return true;
  return false;
}

/** Status line plus its preview, or the output a command printed (shown in its own window), for one tool row. */
export function toolSummaryStatusLines(row: ToolSummaryRow): StepLine[] {
  const name = row.tool_name || "unknown tool";
  const durationMs =
    typeof row.duration_ms === "number" && row.duration_ms > 0 ? row.duration_ms : undefined;
  // A failed row's preview is the server's fixed "The tool 'X' failed.":
  // the status line already says that, so it is not repeated.
  // A labelled tool reads as it did live ("Reading a web page (9.0s)").
  const label = (row.label || "").trim();
  const line = label
    ? formatLabelledExecutionLine(label, row.status || "success", { durationMs })
    : formatExecutionStatusLine(name, row.status || "success", { durationMs });
  const base = line || `${name} ${row.status || ""}`.trim();
  if (!base) return [];
  const hint = label ? toolHint(label, row.tool_name) : {};
  if (row.output && row.status !== "error" && row.status !== "failed") {
    return [{ text: base, output: row.output, ...hint }];
  }
  if (row.preview && row.status !== "error" && row.status !== "failed") {
    return [{ text: `${base}\n${row.preview}`, ...hint }];
  }
  return [{ text: base, ...hint }];
}

/**
 * Group stored tool summaries into sidebar Step N buckets.
 * Uses the loop iteration when present; otherwise one step per tool.
 */
export function groupToolSummariesIntoSteps(
  summaries: ToolSummaryRow[] | undefined
): Array<{ step: number; lines: StepLine[] }> {
  if (!summaries?.length) return [];
  const byStep = new Map<number, StepLine[]>();
  summaries.forEach((row, index) => {
    const step = positiveLoopStep(row.step) ?? index + 1;
    const prev = byStep.get(step) || [];
    byStep.set(step, [...prev, ...toolSummaryStatusLines(row)]);
  });
  return [...byStep.entries()]
    .sort((a, b) => a[0] - b[0])
    .map(([step, lines]) => ({ step, lines }));
}

/** Map live SSE toolExecutions onto the same row shape GET history stores; a workflow step's own call is left out (its step's row stands for it). */
export function toolExecutionsToSummaries(
  executions:
    | Array<{
        toolName?: string;
        label?: string;
        workflowStepId?: string;
        background?: boolean;
        status?: string;
        preview?: string;
        durationMs?: number;
        error?: string;
        step?: number;
        output?: string;
      }>
    | undefined
): ToolSummaryRow[] {
  if (!executions?.length) return [];
  return executions.filter((row) => !row.workflowStepId).map((row) => {
    const step = positiveLoopStep(row.step);
    return {
      tool_name: row.toolName || "unknown tool",
      ...(row.label ? { label: row.label } : {}),
      status: toolRowStatus(row) || "success",
      preview: row.preview || row.error,
      ...(row.output ? { output: row.output } : {}),
      duration_ms: row.durationMs,
      ...(step != null ? { step } : {}),
    };
  });
}

/** The one key a workflow step's frames share: its workflow and step (``started`` → ``completed``). */
export function workflowStepKey(step: { workflow_id?: string; step_id?: string; step_name?: string; trace_id?: string }): string {
  return `${step.workflow_id || ""}:${step.step_id || step.step_name || step.trace_id || "workflow"}`;
}

/** A model call line's hover: the word "model" shows the model's name. */
export function modelHint(model: unknown): Pick<StepLine, "hint"> {
  const name = typeof model === "string" ? model.trim() : "";
  return name ? { hint: { term: "model", title: name } } : {};
}

/** A labelled tool's line shows the tool's name on hover over the label; a line with no label already names it. */
export function toolHint(label: unknown, toolName: unknown): Pick<StepLine, "hint"> {
  const term = typeof label === "string" ? label.trim() : "";
  const title = typeof toolName === "string" ? toolName.trim() : "";
  return term && title ? { hint: { term, title } } : {};
}

/** Stored model calls from a history row or spawn card; anything without a label is dropped. */
export function asModelCalls(raw: unknown): ModelCallRow[] {
  if (!Array.isArray(raw)) return [];
  return raw.filter((row): row is ModelCallRow => !!row && typeof row === "object" && typeof row.label === "string" && !!row.label);
}

/**
 * Put stored model calls into their steps, each ahead of the step's tools
 * (a round's model call comes before the tools it asks for), with the line
 * the live ``activity`` row showed.
 */
function withModelCallSteps(
  steps: Array<{ step: number; lines: StepLine[] }>,
  modelCalls: ModelCallRow[] | undefined,
): Array<{ step: number; lines: StepLine[] }> {
  if (!modelCalls?.length) return steps;
  const byStep = new Map(steps.map((s) => [s.step, s.lines]));
  const calls = new Map<number, StepLine[]>();
  for (const call of modelCalls) {
    const text = formatActivityLine(call.label, call.status, { durationMs: call.duration_ms });
    if (!text) continue;
    const step = positiveLoopStep(call.step) ?? 1;
    calls.set(step, [...(calls.get(step) || []), { text, ...modelHint(call.model) }]);
  }
  for (const [step, lines] of calls) byStep.set(step, [...lines, ...(byStep.get(step) || [])]);
  return [...byStep.entries()].sort((a, b) => a[0] - b[0]).map(([step, lines]) => ({ step, lines }));
}

/**
 * Sidebar steps for one agent slice. Prefer persisted toolSummaries;
 * otherwise group live toolExecutions by stamped loop step. Stored model
 * calls (``modelCalls``) go into their steps the way they read live.
 */
export function stepsFromAgentStreamSlice(slice: {
  modelCalls?: ModelCallRow[];
  toolSummaries?: ToolSummaryRow[];
  toolExecutions?: Array<{
    toolName?: string;
    label?: string;
    background?: boolean;
    status?: string;
    preview?: string;
    durationMs?: number;
    error?: string;
    step?: number;
    output?: string;
  }>;
}): Array<{ step: number; lines: StepLine[] }> {
  const steps = slice.toolSummaries?.length
    ? groupToolSummariesIntoSteps(slice.toolSummaries)
    : groupToolSummariesIntoSteps(toolExecutionsToSummaries(slice.toolExecutions));
  return withModelCallSteps(steps, slice.modelCalls);
}

/**
 * Title for a finished thinking block: "Thought for 12s", "Thought for 1m 5s",
 * or "Done thinking" when the time is unknown.
 */
export function formatThinkingTitle(thinkingMs: unknown): string {
  if (typeof thinkingMs !== "number" || !Number.isFinite(thinkingMs) || thinkingMs < 0) return "Done thinking";
  const seconds = Math.max(1, Math.round(thinkingMs / 1000));
  if (seconds < 60) return `Thought for ${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  return rest ? `Thought for ${minutes}m ${rest}s` : `Thought for ${minutes}m`;
}

/** Stored thinking time in milliseconds, or undefined when it was not recorded. */
export function knownThinkingMs(value: unknown): number | undefined {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) return undefined;
  return value;
}

/** A count and its noun: "1 chat", "3 chats", "0 chats"; ``many`` for an irregular plural. */
export function countText(n: number, one: string, many: string = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** Priced USD amount, or null when unknown (not free). */
export function knownCostUsd(value: unknown): number | null {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) return null;
  return value;
}

/**
 * A dollar amount: four decimals under a cent ($0.0064), where a reply's cost usually is,
 * two from a cent up ($0.42, $3.18), and $0.00 for zero. Null when the value is not a
 * finite number. Spend totals use it; a single model call's cost and per-token prices
 * keep their own precision.
 */
export function formatUsd(value: unknown): string | null {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  if (value === 0) return "$0.00";
  return Math.abs(value) < 0.01 ? `$${value.toFixed(4)}` : `$${value.toFixed(2)}`;
}

/** Format a priced estimate (formatUsd), or null when cost should stay hidden (unknown or zero). */
export function formatCostUsd(value: unknown): string | null {
  const amount = knownCostUsd(value);
  if (amount == null) return null;
  return formatUsd(amount);
}

/** Sum priced agent costs without treating missing values as zero. */
export function sumKnownCostUsd(values: unknown[]): number | null {
  let total = 0;
  let saw = false;
  for (const value of values) {
    const amount = knownCostUsd(value);
    if (amount == null) continue;
    total += amount;
    saw = true;
  }
  return saw ? total : null;
}
