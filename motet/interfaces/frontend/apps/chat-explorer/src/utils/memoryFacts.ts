/**
 * Motet - Chat Explorer - Memory Panel Helpers
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     Pure helpers behind the Memory panel: the plain-words label for where
 *     a fact came from (a bundle's project fact names the bundle), which facts still need the person's confirmation,
 *     the order the panel lists facts in (pinned first, then newest), the
 *     facts held for the person to check (they contradict a current fact),
 *     the organization's facts (read-only for the person), whether every
 *     chat follows an instruction, the history list
 *     of replaced facts, the older versions a forget also removes, and
 *     focusing an edit box with the cursor after its text. No React and no
 *     fetch, so they run under ``node --test``.
 *
 * Dependencies:
 *     - @motet/client: the Fact shape
 *
 * Usage:
 *     import { currentFacts, factSourceLabel, olderVersions } from "../utils/memoryFacts";
 *
 *     const shown = currentFacts(facts);
 *     const label = factSourceLabel(shown[0].source); // "You told me"
 *     const alsoRemoved = olderVersions(shown[0], facts);
 *
 * Notes:
 *     - Facts the person stated, confirmed, or their organization wrote are
 *       used as true; inferred facts and facts taken from a tool's result
 *       are offered for confirmation. A bundle's project fact is the
 *       organization's (read-only) and is shown with the bundle's name.
 *     - An instruction is marked by whether every chat follows it
 *       (``instructionMark``, from the server's ``every_turn``); one I
 *       inferred is followed once the person confirms it.
 *     - ``olderVersions`` follows ``supersedes`` transitively, as the server
 *       does when it forgets a fact, over the facts the panel has loaded.
 */

import type { Fact, FactKind, FactSource } from "@motet/client";

const SOURCE_LABELS: Record<FactSource, string> = {
  user_stated: "You told me",
  user_confirmed: "You confirmed",
  admin: "Your organization",
  bundle: "An app in your organization",
  inferred: "I inferred this",
  tool_result: "From a tool I used",
};

const KIND_LABELS: Record<FactKind, string> = {
  preference: "Preference",
  profile: "About you",
  instruction: "Instruction",
  plan: "Plan",
  event: "Event",
  knowledge: "Note",
};

/** Where a fact came from, in the person's words. */
export function factSourceLabel(source: string): string {
  return SOURCE_LABELS[source as FactSource] ?? "Saved";
}

/** Where a fact came from, naming the bundle for a bundle's project fact ("From acme-crm, for this project"). */
export function factOriginLabel(fact: Pick<Fact, "source" | "bundle_id">): string {
  if (fact.source === "bundle" && fact.bundle_id) return `From ${fact.bundle_id}, for this project`;
  return factSourceLabel(fact.source);
}

/** What a fact is about, in the person's words. */
export function factKindLabel(kind: string): string {
  return KIND_LABELS[kind as FactKind] ?? "Note";
}

/** True when the person has not stated or confirmed the fact (and no admin wrote it). */
export function isUnconfirmed(fact: Pick<Fact, "source">): boolean {
  return fact.source === "inferred" || fact.source === "tool_result";
}

/** A tag saying whether every chat follows an instruction, with its explanation on hover. */
export type InstructionMark = { label: string; color: "success" | "warning" | "default"; tip: string };

/**
 * Whether every chat follows ``fact``: "Every chat", or "Not applied" with why. Null for a fact
 * that is not a current instruction, and for an unconfirmed one (``confirmToApplyHint`` says what to do).
 */
export function instructionMark(fact: Pick<Fact, "every_turn">): InstructionMark | null {
  switch (fact.every_turn) {
    case "applied":
      return { label: "Every chat", color: "success", tip: "I follow this in every chat." };
    case "over_limit":
      return {
        label: "Not applied",
        color: "warning",
        tip: "You have more instructions than fit in a chat, so I follow the newest. Forget one you no longer need to bring this back.",
      };
    case "off":
      return {
        label: "Not applied",
        color: "default",
        tip: "Your organization's memory settings don't use instructions here.",
      };
    default:
      return null;
  }
}

/** For an instruction I inferred: what confirming it does. Null otherwise. */
export function confirmToApplyHint(fact: Pick<Fact, "every_turn">): string | null {
  return fact.every_turn === "unconfirmed" ? "Confirm it and I'll follow it in every chat." : null;
}

/** How many of ``facts`` are instructions left out of every chat because there are more than fit. */
export function instructionsOverLimit(facts: readonly Pick<Fact, "every_turn">[]): number {
  return facts.filter((f) => f.every_turn === "over_limit").length;
}

/** True for a fact a newer one replaced. */
export function isReplaced(fact: Pick<Fact, "status">): boolean {
  return fact.status === "superseded";
}

/** True for a fact held for the person to check: it contradicts something they told me. */
export function isHeld(fact: Pick<Fact, "status">): boolean {
  return fact.status === "held";
}

/** True for a fact the person's organization wrote for the whole project: shown, not editable by the person. */
export function isOrganizations(fact: Pick<Fact, "owner">): boolean {
  return fact.owner === "organization";
}

/** Facts held for the person to check, newest first. */
export function heldFacts(facts: readonly Fact[]): Fact[] {
  return facts.filter(isHeld).sort((a, b) => time(b.created_at) - time(a.created_at));
}

/** The facts a held fact contradicts, among ``facts``. */
export function conflictsOf(fact: Pick<Fact, "conflicts_with">, facts: readonly Fact[]): Fact[] {
  const ids = new Set(fact.conflicts_with);
  return facts.filter((f) => ids.has(f.id));
}

function time(value: string | null | undefined): number {
  if (!value) return 0;
  const t = Date.parse(value);
  return Number.isNaN(t) ? 0 : t;
}

/** When a replaced fact stopped being used. */
export function replacedAt(fact: Pick<Fact, "valid_to">): string | null {
  return fact.valid_to ?? null;
}

/** The person's current facts (not held, not the organization's): pinned first, then newest first. */
export function currentFacts(facts: readonly Fact[]): Fact[] {
  return facts
    .filter((f) => !isReplaced(f) && !isHeld(f) && !isOrganizations(f))
    .sort((a, b) => Number(b.pinned) - Number(a.pinned) || time(b.created_at) - time(a.created_at));
}

/** The organization's current facts, newest first. */
export function organizationFacts(facts: readonly Fact[]): Fact[] {
  return facts
    .filter((f) => isOrganizations(f) && !isReplaced(f))
    .sort((a, b) => time(b.created_at) - time(a.created_at));
}

/** Replaced facts, most recently replaced first. */
export function replacedFacts(facts: readonly Fact[]): Fact[] {
  return facts
    .filter(isReplaced)
    .sort((a, b) => time(replacedAt(b)) - time(replacedAt(a)) || time(b.created_at) - time(a.created_at));
}

/** The older facts ``fact`` replaced, transitively, among ``facts``: forgetting it removes them too. */
export function olderVersions(fact: Pick<Fact, "id" | "supersedes">, facts: readonly Fact[]): Fact[] {
  const byId = new Map(facts.map((f) => [f.id, f]));
  const seen = new Set<string>([fact.id]);
  const queue = [...fact.supersedes];
  const found: Fact[] = [];
  while (queue.length) {
    const id = queue.shift() as string;
    if (seen.has(id)) continue;
    seen.add(id);
    const older = byId.get(id);
    if (!older) continue;
    found.push(older);
    queue.push(...older.supersedes);
  }
  return found;
}

/** An edit box that can take focus with the cursor placed (antd's Input and TextArea refs). */
export type FocusableBox = {
  focus: (options?: { cursor?: "start" | "end" | "all"; preventScroll?: boolean }) => void;
};

/** Focus an edit box with the cursor after its text, so typing continues it. False when there is no box. */
export function focusAtEnd(box: FocusableBox | null | undefined): boolean {
  if (!box) return false;
  box.focus({ cursor: "end", preventScroll: true });
  return true;
}

/** A date for the panel: "12 Oct 2026, 14:05" in the browser's locale. */
export function formatFactDate(value: string | null | undefined, locale?: string): string {
  const t = time(value);
  if (!t) return "";
  return new Date(t).toLocaleString(locale, {
    day: "numeric",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

/** "1 older version" / "3 older versions". */
export function olderVersionsPhrase(count: number): string {
  return `${count} older version${count === 1 ? "" : "s"}`;
}
