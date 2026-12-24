/**
 * Motet Client - Schedules and Workflows API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     The signed-in person's own schedules and saved workflows: list their
 *     schedules (GET /api/v1/schedules?mine=true), pause, resume or delete
 *     one, list their saved workflows (GET /api/v1/workflows?mine=true),
 *     delete one, and share one with the project it was saved in or stop.
 *     A schedule that can still fire carries ``accounts``: what its runs
 *     need of the person's Lockbox, as the server decided it.
 *
 * Dependencies:
 *     - ./access: AccessSource and the one request sender (failures as MotetApiError)
 *
 * Usage:
 *     import { mySchedules, suspendSchedule, myWorkflows } from "@motet/client";
 *
 *     const { schedules } = await mySchedules(access);
 *     await suspendSchedule(access, schedules[0].schedule_id);
 *     const { registered_workflows } = await myWorkflows(access);
 */

import type { ScheduleAccount } from "./lockboxRules.ts";
import { apiJson, jsonHeaders, type AccessSource } from "./access.ts";

/** Where a schedule stands. */
export type ScheduleStatus = "active" | "paused" | "completed" | "cancelled" | "failed" | "expired";

/** One of the person's schedules as the listing sends it. */
export type MySchedule = {
  schedule_id: string;
  name: string | null;
  summary: string | null;
  command_type: string;
  schedule_type: "immediate" | "delayed" | "recurring" | string;
  status: ScheduleStatus | string;
  conversation_id: string | null;
  scheduled_at: string | null;
  next_execution_at: string | null;
  last_execution_at: string | null;
  execution_count: number;
  max_executions: number | null;
  recurring_until: string | null;
  cron_expression: string | null;
  interval_seconds: number | null;
  /** How often a recurring schedule fires, in the server's words; null for a one-time one (see ``scheduled_at``). */
  repeats?: string | null;
  consecutive_failures: number;
  last_error: string | null;
  /** Who made it: the one person who can allow its runs to use their accounts. */
  created_by?: string | null;
  /** The saved workflow it runs, for a workflow's schedule; null for any other. */
  workflow_id?: string | null;
  /**
   * What its runs need of the caller's accounts, decided by the server: for the caller's own schedules that can
   * still fire; empty for any other; null when the Lockbox could not be read.
   */
  accounts?: ScheduleAccount[] | null;
};

/** One of the person's saved workflows as the listing sends it. */
export type MyWorkflow = {
  workflow_id: string;
  name: string;
  description: string;
  step_count: number;
  /** The project it was saved in: the one a share shares it with. */
  project_id?: string | null;
  /** Whether everyone working in that project can run it; otherwise only its author can. */
  shared?: boolean;
};

const SCHEDULES = "/api/v1/schedules";

const WORKFLOWS = "/api/v1/workflows";

/** The person's own schedules, newest first. */
export function mySchedules(access: AccessSource): Promise<{ schedules: MySchedule[] }> {
  return apiJson(access, `${SCHEDULES}?mine=true&limit=100`);
}

function scheduleAction(access: AccessSource, id: string, action: "suspend" | "resume"): Promise<unknown> {
  return apiJson(access, `${SCHEDULES}/${encodeURIComponent(id)}/${action}`, { method: "POST" });
}

/** Pause one of the person's schedules. */
export const suspendSchedule = (access: AccessSource, id: string) => scheduleAction(access, id, "suspend");

/** Resume one of the person's paused schedules. */
export const resumeSchedule = (access: AccessSource, id: string) => scheduleAction(access, id, "resume");

/** Delete one of the person's schedules. */
export function deleteSchedule(access: AccessSource, id: string): Promise<unknown> {
  return apiJson(access, `${SCHEDULES}/${encodeURIComponent(id)}/delete`, { method: "DELETE" });
}

/** The workflows the person saved. */
export function myWorkflows(access: AccessSource): Promise<{ registered_workflows: MyWorkflow[] }> {
  return apiJson(access, `${WORKFLOWS}?mine=true`);
}

/** Delete one of the person's saved workflows. */
export function deleteWorkflow(access: AccessSource, id: string): Promise<unknown> {
  return apiJson(access, `${WORKFLOWS}/${encodeURIComponent(id)}`, { method: "DELETE" });
}

/** Share a saved workflow with the project it was saved in, or stop; refused when the project's setting says so. */
export function shareWorkflow(access: AccessSource, id: string, shared: boolean): Promise<unknown> {
  return apiJson(access, `${WORKFLOWS}/${encodeURIComponent(id)}/share`, {
    method: "POST",
    headers: jsonHeaders(),
    body: JSON.stringify({ shared }),
  });
}
