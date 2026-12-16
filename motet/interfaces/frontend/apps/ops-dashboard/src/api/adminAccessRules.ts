/**
 * Motet - Ops Dashboard - Admin access rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-29
 *
 * Description:
 *     The pure rules Manage uses when an admin reads, exports, forgets or
 *     deletes another person's private files and memories, and for the
 *     organization's cases:
 *
 *     - The organization's ``admin_data_access`` setting (``with_reason`` or
 *       ``off``): its label, the one line the Privacy page shows for it,
 *       what each mode means for admins and members (in the change dialog),
 *       and what the confirmation says when an admin changes it.
 *     - The shape of a case (``CaseView``) and of the case list, a case's
 *       status, who it covers in words, the Audit links to what was done
 *       under it, and the checks on the Open case form. A case has an
 *       access part, a diagnostics part (record every command in its scope
 *       for 1 to 168 hours; allowed under ``off``) or both.
 *     - ``coveringCase``: the open case of the caller's own that covers a
 *       person (only a case's holder reads under it).
 *     - ``accessNeed``: what one action on a person's item needs: nothing
 *       (the caller's own item, or a file shared with the project), the
 *       covering case, a reason, or nothing possible (the setting is off);
 *       ``reasonReady`` and ``accessBody`` turn that and the typed reason into
 *       whether the action may go and the request body it sends.
 *     - ``refusalCode`` / ``needAfterRefusal``: the API's refusal of an
 *       admin action carries a code (``reason_needed``: a case or a reason
 *       is needed; ``admin_access_off``: the setting is off). The dialog
 *       branches on the code, never on the message: after
 *       ``reason_needed`` it asks for a reason (the case it offered may
 *       have ended), after ``admin_access_off`` it says the setting is off.
 *
 *     No network here, so ``adminAccessRules.test.ts`` runs under plain
 *     Node; the calls are in ``cases.ts``, which re-exports this module.
 *
 * Usage:
 *     const need = accessNeed({ owned: false, shared: false, setting, covering: coveringCase(cases) });
 *     if (reasonReady(need, reason)) await openPersonFile(scope, id, accessBody(need, reason));
 *
 * Notes:
 *     - The API decides every read; these rules only choose what the dialog
 *       asks for, so an admin is not asked for a reason the API would not
 *       need, nor offered an action it would refuse.
 *     - Reason bounds match the API (5 to 500 characters after trimming).
 */
import { scopedPath } from "./scope";
import type { PrincipalLabels } from "./principals";
import type { Scope } from "../hooks/useScope";

/** The organization's admin data access setting. */
export type AdminDataAccess = "with_reason" | "off";

export const ADMIN_DATA_ACCESS_MODES: AdminDataAccess[] = ["with_reason", "off"];

/** A reason the API accepts for one read, a case or a setting change. */
export const ACCESS_REASON_MIN = 5;
export const ACCESS_REASON_MAX = 500;

export const CASE_DEFAULT_DAYS = 7;
export const CASE_MAX_DAYS = 30;
export const CASE_NAME_MAX = 120;
export const DIAGNOSTICS_DEFAULT_HOURS = 24;
export const DIAGNOSTICS_MAX_HOURS = 168;

interface ModeText {
  label: string;
  /** The mode in one line, for the page. */
  summary: string;
  /** What admins can do under the mode. */
  admins: string;
  /** What members are told under the mode. */
  members: string;
}

/** The codes the API puts on a refused admin action (403), next to its ``detail``. */
export const REASON_NEEDED = "reason_needed";
export const ADMIN_ACCESS_OFF = "admin_access_off";
export type RefusalCode = typeof REASON_NEEDED | typeof ADMIN_ACCESS_OFF;

const MODE_TEXT: Record<AdminDataAccess, ModeText> = {
  with_reason: {
    label: "Inside a case or with a reason",
    summary: "Admins open people's files, memories and conversations only inside a case or with a reason.",
    admins:
      "Admins, platform staff included, see that people's private files, memories and conversations exist " +
      "(a file's name, kind, size and date; a fact's kind, source and dates) but not what they say. They open " +
      "one inside a case that covers the person, or by giving a reason for that one read. Every read is " +
      "recorded in Audit before anything is shown.",
    members:
      "Members are told their admins can search and open their files and conversations and read their " +
      "memories, inside a case or with a reason, and that each time is recorded.",
  },
  off: {
    label: "Off",
    summary: "Only the person reads their files, memories and conversations; admins see totals.",
    admins:
      "Nobody but the person reads their private files, memories or conversations. Admins, platform staff " +
      "included, see per-person totals only, with no names or titles; no case can be opened, and open cases " +
      "give no access. Files shared with a project stay readable by the project.",
    members: "Members are told their admins cannot open their files or conversations or read their memories.",
  },
};

/** The setting as the API sent it; anything but ``off`` reads as the default, ``with_reason``. */
export function parseAdminDataAccess(value?: string | null): AdminDataAccess {
  return value === "off" ? "off" : "with_reason";
}

export function adminDataAccessLabel(value?: string | null): string {
  return MODE_TEXT[parseAdminDataAccess(value)].label;
}

export function adminDataAccessText(value?: string | null): ModeText {
  return MODE_TEXT[parseAdminDataAccess(value)];
}

/** What the confirmation says before ``from`` changes to ``to``. */
export function settingChangeWarning(from: AdminDataAccess, to: AdminDataAccess): string {
  const recorded =
    "The change is recorded in Audit with your reason, and members see the new mode in Chat Explorer's " +
    "Files and Memory panels.";
  if (from === to) return "Nothing changes.";
  if (to === "off") {
    return (
      "Admins and platform staff will no longer be able to open anyone's private files or conversations or " +
      "read their memories, inside a case or not, and listings show per-person totals only. Open cases stop " +
      "giving access. Deleting all of a person's data stays possible. " + recorded
    );
  }
  return (
    "Admins and platform staff will again be able to search and open people's private files and " +
    "conversations and read their memories inside a case or with a reason, each read recorded. " + recorded
  );
}

/** A trimmed reason the API accepts (5 to 500 characters). */
export function reasonValid(reason: string): boolean {
  const length = reason.trim().length;
  return length >= ACCESS_REASON_MIN && length <= ACCESS_REASON_MAX;
}

// ---------------------------------------------------------------------------
// Cases
// ---------------------------------------------------------------------------

/** One case as the API returns it (``CaseView``). */
export interface CaseView {
  case_id: string;
  name: string;
  reason: string;
  holder_id: string;
  people: string[];
  project_id?: string | null;
  starts_at: string;
  ends_at?: string | null;
  ended_at?: string | null;
  open: boolean;
  yours: boolean;
  /** Whether the case has an access part (false for a diagnostics-only case). */
  access?: boolean;
  diagnostics?: DiagnosticsPart | null;
}

/** A case's diagnostics part: where it records every command, and until when. */
export interface DiagnosticsPart {
  grant_id: string;
  project_id?: string | null;
  starts_at: string;
  ends_at?: string | null;
  ended_at?: string | null;
  open: boolean;
}

export interface CaseList {
  cases: CaseView[];
  tenant_id: string;
  admin_data_access: string;
  principals: PrincipalLabels;
}

export interface CaseOpenRequest {
  name: string;
  reason: string;
  people?: string[];
  project_id?: string;
  days: number;
  access?: boolean;
  diagnostics_hours?: number;
}

export type CaseStatus = "open" | "closed" | "ended";

/** Open; closed early by an admin; or past its end date. */
export function caseStatus(c: Pick<CaseView, "open" | "ended_at">): CaseStatus {
  if (c.open) return "open";
  return c.ended_at ? "closed" : "ended";
}

/** Where a diagnostics part records, in words. */
export function diagnosticsScope(part: Pick<DiagnosticsPart, "project_id">): string {
  return part.project_id ? `Every command in project ${part.project_id}` : "Every command in the organization";
}

/** A diagnostics part's state: recording, ended early, or past its end. */
export function diagnosticsStatus(part: Pick<DiagnosticsPart, "open" | "ended_at">): "recording" | "ended" | "expired" {
  if (part.open) return "recording";
  return part.ended_at ? "ended" : "expired";
}

/** Who a case covers, in words: the people's names (``nameOf`` an id), or everyone in a project. */
export function caseCoverage(c: Pick<CaseView, "people" | "project_id">, nameOf: (id: string) => string): string {
  if (c.people.length) return c.people.map(nameOf).join(", ");
  return c.project_id ? `Everyone in project ${c.project_id}` : "No one";
}

/** The open case of the caller's own that covers the person, if any: the API reads under the holder's case only. */
export function coveringCase(cases?: CaseView[] | null): CaseView | null {
  return (cases ?? []).find((c) => c.open && c.yours) ?? null;
}

/** Audit's "Access to people's data" view filtered to what was read under a case. */
export function caseAuditPath(scope: Scope, caseId: string): string {
  return scopedPath("/activity/audit", scope, { view: "access", grantId: caseId });
}

/** Audit's full record filtered to a case: its opening, renewals and close, and every read under it. */
export function caseRecordPath(scope: Scope, caseId: string): string {
  return scopedPath("/activity/audit", scope, { grantId: caseId });
}

export interface CaseFormValues {
  name?: string;
  reason?: string;
  covers?: "people" | "project";
  people?: string[];
  projectId?: string | null;
  days?: number | null;
  /** Open an access part (default true). */
  access?: boolean;
  /** Also record diagnostics for this many hours (none when unset). */
  diagnosticsHours?: number | null;
}

/** Why the Open case form cannot be sent yet, or null when it can. */
export function caseFormProblem(values: CaseFormValues): string | null {
  const name = (values.name ?? "").trim();
  if (!name || name.length > CASE_NAME_MAX) return `Name the case (1 to ${CASE_NAME_MAX} characters)`;
  if (!reasonValid(values.reason ?? "")) {
    return `Give a reason of ${ACCESS_REASON_MIN} to ${ACCESS_REASON_MAX} characters`;
  }
  if (values.covers === "project") {
    if (!values.projectId) return "Choose a project in the header to cover everyone in it";
  } else if (!(values.people ?? []).length) {
    return "Choose the people the case covers";
  }
  const days = values.days ?? CASE_DEFAULT_DAYS;
  if (!Number.isInteger(days) || days < 1 || days > CASE_MAX_DAYS) return `A case lasts 1 to ${CASE_MAX_DAYS} days`;
  const hours = values.diagnosticsHours;
  if (values.access === false && hours == null) return "Choose access, diagnostics or both";
  if (hours != null && (!Number.isInteger(hours) || hours < 1 || hours > DIAGNOSTICS_MAX_HOURS)) {
    return `Diagnostics lasts 1 to ${DIAGNOSTICS_MAX_HOURS} hours`;
  }
  return null;
}

/** The request body for a valid Open case form. */
export function caseOpenBody(values: CaseFormValues): CaseOpenRequest {
  const base = {
    name: (values.name ?? "").trim(),
    reason: (values.reason ?? "").trim(),
    days: values.days ?? CASE_DEFAULT_DAYS,
    access: values.access !== false,
    ...(values.diagnosticsHours != null ? { diagnostics_hours: values.diagnosticsHours } : {}),
  };
  return values.covers === "project"
    ? { ...base, project_id: values.projectId ?? undefined }
    : { ...base, people: values.people ?? [] };
}

// ---------------------------------------------------------------------------
// What one action needs
// ---------------------------------------------------------------------------

/**
 * What an admin's action on one person's item needs:
 * - ``none``: the caller's own item, or a file shared with the project (no reason asked)
 * - ``case``: an open case of the caller's covers the person; the action is recorded under it
 * - ``reason``: a reason of 5 to 500 characters for this one action
 * - ``off``: the organization's setting is off; the API refuses it
 */
export type AccessNeed =
  | { kind: "none"; why: "owner" | "shared" }
  | { kind: "case"; case: CaseView }
  | { kind: "reason" }
  | { kind: "off" };

export interface AccessNeedInput {
  /** The caller's own item. */
  owned?: boolean;
  /** A file shared with the project the admin acts in. */
  shared?: boolean;
  setting?: string | null;
  covering?: CaseView | null;
}

export function accessNeed({ owned, shared, setting, covering }: AccessNeedInput): AccessNeed {
  if (owned) return { kind: "none", why: "owner" };
  if (shared) return { kind: "none", why: "shared" };
  if (parseAdminDataAccess(setting) === "off") return { kind: "off" };
  if (covering) return { kind: "case", case: covering };
  return { kind: "reason" };
}

/** Whether the action may be sent with this reason. */
export function reasonReady(need: AccessNeed, reason: string): boolean {
  if (need.kind === "off") return false;
  return need.kind === "reason" ? reasonValid(reason) : true;
}

/** The request body for the action: the reason only when one is needed. */
export function accessBody(need: AccessNeed, reason: string): { reason?: string } {
  return need.kind === "reason" ? { reason: reason.trim() } : {};
}

/** The refusal code of a failed call (an ``HttpError`` with status 403 and one of the two codes), else null. */
export function refusalCode(error: unknown): RefusalCode | null {
  const failure = error as { status?: unknown; code?: unknown } | null;
  if (!failure || failure.status !== 403) return null;
  return failure.code === REASON_NEEDED || failure.code === ADMIN_ACCESS_OFF ? failure.code : null;
}

/**
 * What the dialog asks for after the API refused the action: the setting is off (``admin_access_off``), or a
 * reason (``reason_needed``: the case it offered no longer covers the person). Without a refusal, ``need``.
 */
export function needAfterRefusal(need: AccessNeed, refusal: RefusalCode | null): AccessNeed {
  if (refusal === ADMIN_ACCESS_OFF) return { kind: "off" };
  if (refusal === REASON_NEEDED && need.kind !== "off") return { kind: "reason" };
  return need;
}
