/**
 * Motet Client - Cost API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     Typed client for conversation cost rollups on /api/v1/cost, and the
 *     cost of a turn the user stopped. A stopped turn's stream is closed
 *     before its ``end`` event (which carries the turn cost), so the cost is
 *     the conversation rollup after the stop minus the rollup when the turn
 *     was sent. The rollup includes calls not yet ingested, so the stopped
 *     call's estimated usage shows up within a few seconds.
 *
 *     ``getPeopleCost`` reads what each person cost over a range of UTC
 *     days (GET /api/v1/cost/people), for an application's backend holding
 *     a service account of the scope ``cost``: a user's own token is
 *     refused it.
 *
 * Dependencies:
 *     - utils/formatting: knownCostUsd
 *     - ./access: AccessSource and the one request sender
 *
 * Usage:
 *     import { getConversationCost, getConversationCostSummary, settleStoppedTurnCost } from "@motet/client";
 *     const baseline = await getConversationCostSummary(access, cid);
 *     const turnCost = await settleStoppedTurnCost({
 *       baseline,
 *       fetchSummary: () => getConversationCostSummary(access, cid),
 *     });
 *     // On your backend, with a ``cost`` service account's token:
 *     const page = await getPeopleCost(access, { from: "2026-12-01", to: "2026-12-31", provider: "portal" });
 */

import { knownCostUsd } from "../utils/formatting.ts";
import { apiFetch, apiJson, type AccessSource } from "./access.ts";

export type ConversationCostResponse = {
  conversation_id: string;
  event_count: number;
  cost_usd?: number | null;
  include_children?: boolean;
};

/** Model calls recorded for a conversation and their priced total (null when unknown). */
export type ConversationCostSummary = {
  eventCount: number;
  costUsd: number | null;
};

/**
 * Conversation rollup (call count + priced total), or null when the request fails.
 */
export async function getConversationCostSummary(
  access: AccessSource,
  conversationId: string
): Promise<ConversationCostSummary | null> {
  const cid = (conversationId || "").trim();
  if (!cid) return null;
  try {
    const r = await apiFetch(access, `/api/v1/cost/conversation/${encodeURIComponent(cid)}`);
    if (!r.ok) return null;
    const data = (await r.json()) as ConversationCostResponse;
    return {
      eventCount: Number(data.event_count) || 0,
      costUsd: knownCostUsd(data.cost_usd),
    };
  } catch {
    return null;
  }
}

/**
 * Priced conversation rollup, or null when unknown (not free).
 */
export async function getConversationCost(
  access: AccessSource,
  conversationId: string
): Promise<number | null> {
  const summary = await getConversationCostSummary(access, conversationId);
  return summary ? summary.costUsd : null;
}

/** What one person's model calls cost over the days asked for. */
export type PersonCost = {
  /** The person's id (``idp:<provider>:<subject>`` for a user of your sign-in); ``anonymous`` sums calls without one. */
  principal_id: string;
  cost_usd: number;
  requests: number;
  /** Calls with no price: counted in ``requests``, not in ``cost_usd``. */
  unpriced_requests: number;
  total_tokens: number;
};

export type PeopleCostResponse = {
  tenant_id: string;
  from: string;
  to: string;
  people: PersonCost[];
  /** Everyone matched, on every page. */
  total_people: number;
  total_cost_usd: number;
  total_requests: number;
  total_tokens: number;
  next_cursor: string | null;
};

export type PeopleCostQuery = {
  /** First UTC day, ``YYYY-MM-DD``; today when left out. */
  from?: string;
  /** Last UTC day, included; the first day when left out. At most 31 days a call. */
  to?: string;
  /** Only the people this identity provider signed in. */
  provider?: string;
  /** Only this person. */
  principalId?: string;
  /** People a page, 500 at most (100 when left out). */
  limit?: number;
  /** ``next_cursor`` of the previous page. */
  cursor?: string;
};

/**
 * What each person cost over a range of UTC days, a page at a time, by person id.
 * For a backend: the token is a service account's (scope ``cost``), never a user's.
 */
export function getPeopleCost(access: AccessSource, query: PeopleCostQuery = {}): Promise<PeopleCostResponse> {
  const params = new URLSearchParams();
  if (query.from) params.set("from", query.from);
  if (query.to) params.set("to", query.to);
  if (query.provider) params.set("provider", query.provider);
  if (query.principalId) params.set("principal_id", query.principalId);
  if (query.limit != null) params.set("limit", String(query.limit));
  if (query.cursor) params.set("cursor", query.cursor);
  const search = params.toString();
  return apiJson<PeopleCostResponse>(access, `/api/v1/cost/people${search ? `?${search}` : ""}`);
}

/** Cost of one turn from the rollups before and after it, or null when unknown. */
export function turnCostFromSummaries(
  baseline: ConversationCostSummary | null,
  after: ConversationCostSummary | null
): number | null {
  if (!baseline || !after || after.costUsd == null) return null;
  if (after.eventCount <= baseline.eventCount) return null;
  // A conversation with no calls yet has no priced total; it starts at zero.
  const before = baseline.costUsd ?? (baseline.eventCount === 0 ? 0 : null);
  if (before == null) return null;
  return Math.max(0, after.costUsd - before);
}

/**
 * Wait for a stopped turn's calls to reach the rollup, then return the turn
 * cost. Polls until the call count is above the baseline and unchanged
 * between two polls, or until ``maxPolls`` runs out (then the last priced
 * delta, or null).
 */
export async function settleStoppedTurnCost(options: {
  baseline: ConversationCostSummary | null;
  fetchSummary: () => Promise<ConversationCostSummary | null>;
  /** Called with each rollup so the conversation total can follow along. */
  onSummary?: (summary: ConversationCostSummary) => void;
  intervalMs?: number;
  maxPolls?: number;
  sleep?: (ms: number) => Promise<void>;
  isCancelled?: () => boolean;
}): Promise<number | null> {
  const intervalMs = options.intervalMs ?? 1500;
  const maxPolls = options.maxPolls ?? 12;
  const sleep = options.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)));
  let previous: ConversationCostSummary | null = null;
  let latest: number | null = null;
  for (let poll = 0; poll < maxPolls; poll += 1) {
    await sleep(intervalMs);
    if (options.isCancelled?.()) return null;
    const summary = await options.fetchSummary();
    if (!summary) continue;
    options.onSummary?.(summary);
    const cost = turnCostFromSummaries(options.baseline, summary);
    if (cost != null) {
      latest = cost;
      if (previous && previous.eventCount === summary.eventCount) return cost;
    }
    previous = summary;
  }
  return latest;
}
