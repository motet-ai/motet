/**
 * Motet - Ops Dashboard - Machine checks API
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     Calls for the organization's machine checks (``/api/v1/checks``):
 *     each check's mode and the settings by scope (list, set, remove) and
 *     what the checks found (flags, metadata only). A refusal (403, 404,
 *     422) is raised as an ``HttpError`` carrying the API's message.
 *
 *     The shapes and the pure rules are in ``checksRules.ts``, re-exported
 *     here.
 *
 * Usage:
 *     const { checks, settings } = await fetchCheckSettings(scope);
 *     await setCheck(scope, { check: "secrets", mode: "block" });
 *
 * Notes:
 *     - Settings take the Manage scope's organization; flags also its project.
 */
import { getAuthHeaders, readHttpError } from "./http";
import { organizationScope, scopedUrl } from "./scope";
import type { Scope } from "../hooks/useScope";
import type { CheckMode, CheckName, CheckSetting, CheckSettingsList, FlagList } from "./checksRules";

export * from "./checksRules";

const BASE = "/api/v1/checks";

async function call<T>(url: string, method = "GET", body?: unknown): Promise<T> {
  const response = await fetch(url, {
    method,
    headers: body === undefined ? getAuthHeaders() : { ...getAuthHeaders(), "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json() as Promise<T>;
}

export function fetchCheckSettings(scope: Scope): Promise<CheckSettingsList> {
  return call(scopedUrl(`${BASE}/settings`, organizationScope(scope)));
}

export function setCheck(
  scope: Scope,
  body: { check: CheckName; mode: CheckMode; project_id?: string | null; agent_id?: string | null },
): Promise<CheckSetting> {
  return call(scopedUrl(`${BASE}/settings`, organizationScope(scope)), "PUT", body);
}

export function removeCheckSetting(scope: Scope, settingId: string): Promise<CheckSetting> {
  return call(scopedUrl(`${BASE}/settings/${encodeURIComponent(settingId)}`, organizationScope(scope)), "DELETE");
}

/** What the checks found, newest first (the organization's for an admin). */
export function fetchFlags(scope: Scope, before?: string | null, limit = 50): Promise<FlagList> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (before) params.set("before", before);
  const url = scopedUrl(`${BASE}/flags`, scope);
  return call(`${url}${url.includes("?") ? "&" : "?"}${params.toString()}`);
}
