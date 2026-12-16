/**
 * Motet Client - History Sent
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     How much of the conversation a turn's model was sent, in plain words.
 *     The runtime puts a ``history_sent`` record on a turn's ``end`` frame and
 *     on the assistant item of a reloaded conversation: the history's tokens,
 *     the history size and the limit that set it, the earlier turns sent and
 *     the earliest ones left out, and the prompt and cached tokens of the
 *     turn's model calls. asHistorySent reads one,
 *     latestHistorySent finds the newest assistant message's
 *     (``meta.historySent``); describeHistorySent words
 *     it as one short line and a few lines of detail for a hover.
 *
 *     The short line gives what was sent and leaves the history size out
 *     until it matters: it reads "of 80k" only once the history is within
 *     a fifth of the size (HISTORY_NEAR_SHARE) or the earliest turns were
 *     left out. The hover always gives the size and what set it.
 *
 * Usage:
 *     const record = asHistorySent(data.history_sent);
 *     const text = record ? describeHistorySent(record) : null;
 *     // text.summary → "History 24k tokens · 98% cached"
 *     //                "History 71k of 80k tokens · 98% cached" (near the size)
 *     // text.details → ["Sent to the model: the agent's instructions and 12 earlier turns, ...", ...]
 *
 * Notes:
 *     - Cached share is cache_read_tokens / prompt_tokens; it is left out when
 *       the provider reported no cache reads at all.
 *     - Token counts of the history are estimates (characters / 4).
 */

export type HistorySent = {
  /** Estimated tokens of the history sent, the agent's instructions included */
  tokens: number;
  /** The turn's history size in tokens */
  size?: number;
  /** The limit that set the size (setting, ceiling, context_window, price_step, ...) */
  limited_by?: string;
  /** Earlier turns sent with this one */
  turns_sent?: number;
  /** Earliest turns not sent */
  turns_left_out?: number;
  /** Prompt tokens of the turn's model calls, cached ones included */
  prompt_tokens?: number;
  /** Of prompt_tokens, those read from the provider's cache */
  cache_read_tokens?: number;
};

const COUNT_KEYS = ["size", "turns_sent", "turns_left_out", "prompt_tokens", "cache_read_tokens"] as const;

function count(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? Math.round(value) : undefined;
}

/** A history-sent record from a frame or a history item, or null when it has no token count. */
export function asHistorySent(value: unknown): HistorySent | null {
  if (!value || typeof value !== "object") return null;
  const raw = value as Record<string, unknown>;
  const tokens = count(raw.tokens);
  if (tokens == null) return null;
  const record: HistorySent = { tokens };
  for (const key of COUNT_KEYS) {
    const n = count(raw[key]);
    if (n != null) record[key] = n;
  }
  if (typeof raw.limited_by === "string" && raw.limited_by.trim()) record.limited_by = raw.limited_by.trim();
  return record;
}

/** The newest assistant message's record, or null when that message has none (a turn still running). */
export function latestHistorySent(
  rows: Array<{ role?: string; meta?: unknown; message?: { role?: string; meta?: unknown } }>,
): HistorySent | null {
  for (let i = rows.length - 1; i >= 0; i -= 1) {
    const msg = rows[i]?.message ?? rows[i];
    if (msg?.role !== "assistant") continue;
    const meta = msg.meta as { historySent?: unknown } | undefined;
    return asHistorySent(meta?.historySent);
  }
  return null;
}

/** Tokens in short: 900, 2.4k, 24k, 100k, 1.2M. */
export function shortTokens(value: number): string {
  if (value < 1000) return String(value);
  if (value < 10_000) return `${(value / 1000).toFixed(1).replace(/\.0$/, "")}k`;
  if (value < 1_000_000) return `${Math.round(value / 1000)}k`;
  return `${(value / 1_000_000).toFixed(1).replace(/\.0$/, "")}M`;
}

/** The history's share of its size from which the short line names the size. */
export const HISTORY_NEAR_SHARE = 0.8;

const LIMIT_WORDS: Record<string, string> = {
  setting: "the history setting, the agent's or else the organization's",
  ceiling: "the organization's history ceiling",
  context_window: "half the model's context window",
  context_window_unknown: "the size for a model whose context window is not known",
  price_step: "the prompt size where the model's price goes up",
  max_prompt_tokens: "half the reply's prompt-token limit",
  max_cost_usd: "half the reply's cost limit, at this model's price",
};

/** The share of the prompt read from cache, in whole percent, or null when nothing reported cache reads. */
export function cachedPercent(record: HistorySent): number | null {
  if (record.cache_read_tokens == null || !record.prompt_tokens) return null;
  return Math.min(100, Math.round((record.cache_read_tokens / record.prompt_tokens) * 100));
}

function turnsWord(n: number): string {
  return n === 1 ? "turn" : "turns";
}

/**
 * One short line for beside the reply's cost, and lines of detail for a hover.
 *
 * The line names the history size only when the history is near it or turns were left out; the
 * hover says what was sent, whether anything was left out, where the size is and what set it.
 */
export function describeHistorySent(record: HistorySent): { summary: string; details: string[] } {
  const leftOut = record.turns_left_out ?? 0;
  const nearSize = !!record.size && (leftOut > 0 || record.tokens >= record.size * HISTORY_NEAR_SHARE);
  const parts = [
    nearSize && record.size
      ? `History ${shortTokens(record.tokens)} of ${shortTokens(record.size)} tokens`
      : `History ${shortTokens(record.tokens)} tokens`,
  ];
  const cached = cachedPercent(record);
  if (cached != null) parts.push(`${cached}% cached`);
  if (leftOut > 0) parts.push(leftOut === 1 ? "earliest turn not sent" : `earliest ${leftOut} turns not sent`);

  const fmt = (n: number) => n.toLocaleString("en-US");
  const earlier =
    record.turns_sent == null
      ? "the earlier turns"
      : record.turns_sent === 0
        ? "no earlier turns"
        : `${fmt(record.turns_sent)} earlier ${turnsWord(record.turns_sent)}`;
  const details = [
    `Sent to the model: the agent's instructions and ${earlier}, ${fmt(record.tokens)} tokens (estimated)`,
    leftOut > 0
      ? `Earliest ${turnsWord(leftOut)} not sent: ${fmt(leftOut)} (the agent does not see them this reply)`
      : "No earlier turns left out",
  ];
  if (record.size) {
    const setBy = record.limited_by ? ` (set by ${LIMIT_WORDS[record.limited_by] ?? record.limited_by})` : "";
    details.push(`The oldest turns are left out past ${fmt(record.size)} tokens${setBy}`);
  }
  if (record.prompt_tokens != null) {
    details.push(
      cached != null
        ? `Prompt tokens this reply, all model calls: ${fmt(record.prompt_tokens)}, ${fmt(record.cache_read_tokens ?? 0)} read from cache (${cached}%)`
        : `Prompt tokens this reply, all model calls: ${fmt(record.prompt_tokens)}`,
    );
  }
  return { summary: parts.join(" · "), details };
}
