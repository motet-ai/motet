/**
 * Motet - Ops Dashboard - Activity Time Range
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     The one time range Activity's tabs share (Runs, Logs, Audit, Agent
 *     actions), kept apart from React so it is unit-tested. It lives in the
 *     URL: ``range`` (1h, 24h, 7d, 30d or all) or, from a link, ``since``
 *     and ``until``. With neither, a tab opens on its own default (Logs on
 *     the last hour, the rest on 24 hours). Each page asks for its own
 *     bounds: Logs reads at most 7 days, and "any time" on Runs reaches
 *     back as far as the record goes (the list stops at its newest 200).
 *     ``rangeId`` names a range for query keys: a preset keeps its name as
 *     the clock moves, so a page refetches (and keeps what it loaded) only
 *     when the range changes; its bounds are taken when the page fetches.
 *
 * Dependencies:
 *     - none (pure TypeScript)
 *
 * Usage:
 *     const range = activityRange(searchParams, Date.now());
 *     const { since, until } = runsBounds(range);
 */

export type RangeKey = "1h" | "24h" | "7d" | "30d" | "all";

export const RANGES: { key: RangeKey; label: string; seconds?: number }[] = [
  { key: "1h", label: "Last hour", seconds: 3600 },
  { key: "24h", label: "Last 24 hours", seconds: 86400 },
  { key: "7d", label: "Last 7 days", seconds: 7 * 86400 },
  { key: "30d", label: "Last 30 days", seconds: 30 * 86400 },
  { key: "all", label: "Any time" },
];

/** A tab's range when the URL names none. */
const TAB_DEFAULTS: Record<string, RangeKey> = { "/activity/logs": "1h" };

export function rangeFallback(tabPath: string | null): RangeKey {
  return (tabPath && TAB_DEFAULTS[tabPath]) || "24h";
}

/** The URL parameters that carry the range from one Activity tab to the next. */
export const RANGE_PARAMS = ["range", "since", "until"] as const;

const LOGS_MAX_SECONDS = 7 * 86400;
const EPOCH = new Date(0).toISOString();

export interface ActivityRange {
  /** A preset, or ``link`` for since / until a link gave. */
  key: RangeKey | "link";
  label: string;
  /** ISO start; absent for any time. */
  since?: string;
  /** ISO end; absent for now. */
  until?: string;
}

/** The range ``params`` name, as of ``now`` (rounded to the minute so it stays put between renders). */
export function activityRange(params: URLSearchParams, now: number, fallback: RangeKey = "24h"): ActivityRange {
  const since = params.get("since");
  const until = params.get("until");
  if (since || until) {
    return { key: "link", label: "From the link", since: since || undefined, until: until || undefined };
  }
  const minute = Math.floor(now / 60_000) * 60_000;
  const preset = RANGES.find((r) => r.key === params.get("range")) ?? RANGES.find((r) => r.key === fallback)!;
  return {
    key: preset.key,
    label: preset.label,
    since: preset.seconds ? new Date(minute - preset.seconds * 1000).toISOString() : undefined,
  };
}

/** A range's name for query keys: the preset, or the link's bounds. */
export function rangeId(range: ActivityRange): string {
  return range.key === "link" ? `link:${range.since ?? ""}:${range.until ?? ""}` : range.key;
}

/** Runs: any time reaches back to the start of the record. */
export function runsBounds(range: ActivityRange): { since: string; until?: string } {
  return { since: range.since ?? EPOCH, until: range.until };
}

/** Logs read at most 7 days back from the range's end; ``clamped`` says the range was wider. */
export function logsBounds(range: ActivityRange, now: number): { since: string; until?: string; clamped: boolean } {
  const end = range.until ? Date.parse(range.until) : now;
  const earliest = end - LOGS_MAX_SECONDS * 1000;
  const start = range.since ? Date.parse(range.since) : -Infinity;
  // A preset counts back from the rounded minute, so allow that minute.
  if (start >= earliest - 60_000) return { since: range.since as string, until: range.until, clamped: false };
  return { since: new Date(earliest).toISOString(), until: range.until, clamped: true };
}

/** ``search``'s range parameters only, to carry onto another Activity tab. */
export function rangeParams(search: string | URLSearchParams): URLSearchParams {
  const from = new URLSearchParams(search);
  const out = new URLSearchParams();
  for (const name of RANGE_PARAMS) {
    const value = from.get(name);
    if (value) out.set(name, value);
  }
  return out;
}
