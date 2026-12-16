/**
 * Motet Client - API Error Contract
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     One normalized error shape for chat turns and HTTP calls. The API sends
 *     failures in two forms:
 *       - SSE ``error`` frame on /api/v1/chat:
 *         ``{error, message, code, retryable, retry_after_seconds, task_id?, agent_id?}``
 *       - non-2xx JSON body: ``{detail, code, retryable, retry_after_seconds}``
 *         plus a ``Retry-After`` header when retryable.
 *     Bodies that carry only ``{detail}`` or ``{error}`` (or a bare string)
 *     are read too. ``chatTurnErrorFrom`` turns any of these into a
 *     ``ChatTurnError`` with a user-safe message. ``MotetApiError`` is the
 *     Error thrown by the shared API clients so callers can show the same
 *     message, code, and retry hint.
 *
 * Dependencies:
 *     - None (framework-agnostic; uses fetch Response only)
 *
 * Usage:
 *     import { chatTurnErrorFrom, motetApiErrorFromResponse } from "@motet/client";
 *
 *     const res = await fetch("/api/v1/agents", { headers });
 *     if (!res.ok) throw await motetApiErrorFromResponse(res);
 *
 *     const turnError = chatTurnErrorFrom(sseEvent.data);
 *     if (turnError.retryable) showRetry(turnError.retryAfterSeconds);
 *
 * Notes:
 *     - Raw response text is never used as the message (it may be HTML or a
 *       stack trace); a status-based message is used instead.
 *     - A fetch TypeError (offline, DNS, CORS) maps to ``network_error``,
 *       retryable.
 */

/** Normalized failure for a chat turn or an API call. */
export type ChatTurnError = {
  /** Machine code from the API (e.g. ``tenant_waking``, ``unavailable``). */
  code: string;
  /** User-safe message to show as-is. */
  message: string;
  /** True when sending the same request again may succeed. */
  retryable: boolean;
  /** Seconds to wait before retrying, when the API gave one. */
  retryAfterSeconds: number | null;
  /** HTTP status when the error came from a non-2xx response. */
  status?: number;
  /** Task that failed, when the stream named one. */
  taskId?: string;
  /** Agent that failed, when the stream named one. */
  agentId?: string;
};

/** Message used when the API gave nothing readable. */
export const GENERIC_ERROR_MESSAGE = "Something went wrong. Try again.";

/** Message for a request that never reached the API. */
export const NETWORK_ERROR_MESSAGE =
  "Could not reach the server. Check your connection and try again.";

/** Message when a turn's stream dropped and could not be reattached. */
export const STREAM_LOST_MESSAGE =
  "Lost the connection to this reply. The turn is still running on the server; reload to see it when it finishes.";

/** A retryable failure for a request that never reached the API (or a stream that closed before the turn began). */
export function networkError(): ChatTurnError {
  return { code: "network_error", message: NETWORK_ERROR_MESSAGE, retryable: true, retryAfterSeconds: null };
}

/**
 * The failure shown when a turn's stream dropped and every reattach failed.
 * Not retryable: sending the message again would start a second turn while
 * this one is still running; the finished reply is in the history.
 */
export function streamLostError(taskId?: string): ChatTurnError {
  return {
    code: "stream_lost",
    message: STREAM_LOST_MESSAGE,
    retryable: false,
    retryAfterSeconds: null,
    ...(taskId ? { taskId } : {}),
  };
}

/** Codes that are worth retrying when the API does not say. */
const RETRYABLE_CODES = new Set([
  "tenant_waking",
  "no_worker_available",
  "service_recovering",
  "timeout",
  "unavailable",
  "network_error",
]);

const RETRYABLE_STATUSES = new Set([408, 429, 502, 503, 504]);

function nonEmptyString(value: unknown): string | undefined {
  if (typeof value !== "string") return undefined;
  const trimmed = value.trim();
  return trimmed ? trimmed : undefined;
}

function codeForStatus(status: number | undefined): string | undefined {
  if (status == null) return undefined;
  if (status === 401) return "unauthorized";
  if (status === 403) return "access_denied";
  if (status === 404) return "not_found";
  if (status === 408 || status === 504) return "timeout";
  if (status === 429) return "rate_limited";
  if (status === 502 || status === 503) return "unavailable";
  if (status >= 500) return "internal_error";
  return "request_failed";
}

function messageForStatus(status: number | undefined): string | undefined {
  if (status == null) return undefined;
  if (status === 401) return "Your session has expired. Sign in again.";
  if (status === 403) return "You do not have access to this.";
  if (status === 404) return "Not found.";
  if (status === 429) return "Too many requests. Try again shortly.";
  if (status === 408 || status === 502 || status === 503 || status === 504) {
    return "The service is unavailable right now. Try again shortly.";
  }
  if (status >= 500) return "Something went wrong on the server. Try again.";
  return undefined;
}

/** Whole seconds from a ``Retry-After`` header (delta-seconds or HTTP date). */
export function parseRetryAfter(header: string | null | undefined, now: number = Date.now()): number | null {
  const raw = nonEmptyString(header);
  if (!raw) return null;
  if (/^\d+$/.test(raw)) return Number.parseInt(raw, 10);
  const at = Date.parse(raw);
  if (Number.isNaN(at)) return null;
  return Math.max(0, Math.ceil((at - now) / 1000));
}

function retryAfterFromValue(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value) && value >= 0) {
    return Math.round(value);
  }
  if (typeof value === "string" && /^\d+$/.test(value.trim())) {
    return Number.parseInt(value.trim(), 10);
  }
  return null;
}

/**
 * Normalize an SSE ``error`` payload, a non-2xx JSON body, or a bare string
 * into a ``ChatTurnError``.
 *
 * Message order: ``message``, ``error`` (string or ``{message}``), ``detail``
 * (string or ``{message}``), then ``opts.fallbackMessage``, then a
 * status-based message, then ``GENERIC_ERROR_MESSAGE``.
 */
export function chatTurnErrorFrom(
  data: unknown,
  opts: {
    status?: number;
    retryAfterHeader?: string | null;
    fallbackMessage?: string;
    fallbackCode?: string;
  } = {},
): ChatTurnError {
  const row =
    data && typeof data === "object" ? (data as Record<string, unknown>) : ({} as Record<string, unknown>);
  const nested = (value: unknown): string | undefined =>
    nonEmptyString(value) ??
    (value && typeof value === "object"
      ? nonEmptyString((value as { message?: unknown }).message)
      : undefined);

  const message =
    nonEmptyString(data) ??
    nonEmptyString(row.message) ??
    nested(row.error) ??
    nested(row.detail) ??
    nonEmptyString(opts.fallbackMessage) ??
    messageForStatus(opts.status) ??
    GENERIC_ERROR_MESSAGE;

  const code =
    nonEmptyString(row.code) ??
    nonEmptyString(opts.fallbackCode) ??
    codeForStatus(opts.status) ??
    "turn_failed";

  const retryable =
    typeof row.retryable === "boolean"
      ? row.retryable
      : RETRYABLE_CODES.has(code) || (opts.status != null && RETRYABLE_STATUSES.has(opts.status));

  const retryAfterSeconds =
    retryAfterFromValue(row.retry_after_seconds) ??
    retryAfterFromValue(row.retryAfterSeconds) ??
    parseRetryAfter(opts.retryAfterHeader);

  const status =
    opts.status ?? (typeof row.status === "number" && Number.isFinite(row.status) ? row.status : undefined);
  const taskId = nonEmptyString(row.task_id) ?? nonEmptyString(row.taskId);
  const agentId = nonEmptyString(row.agent_id) ?? nonEmptyString(row.agentId);

  return {
    code,
    message,
    retryable,
    retryAfterSeconds,
    ...(status != null ? { status } : {}),
    ...(taskId ? { taskId } : {}),
    ...(agentId ? { agentId } : {}),
  };
}

/** True when ``value`` already has the normalized ``ChatTurnError`` shape. */
export function isChatTurnError(value: unknown): value is ChatTurnError {
  if (!value || typeof value !== "object") return false;
  const row = value as Record<string, unknown>;
  return (
    typeof row.code === "string" &&
    typeof row.message === "string" &&
    typeof row.retryable === "boolean" &&
    (row.retryAfterSeconds === null || typeof row.retryAfterSeconds === "number")
  );
}

/** Error thrown by the shared API clients for a non-2xx response or a network failure. */
export class MotetApiError extends Error {
  readonly info: ChatTurnError;

  constructor(info: ChatTurnError) {
    super(info.message);
    this.name = "MotetApiError";
    this.info = info;
  }

  get status(): number | undefined {
    return this.info.status;
  }

  get code(): string {
    return this.info.code;
  }

  get retryable(): boolean {
    return this.info.retryable;
  }

  get retryAfterSeconds(): number | null {
    return this.info.retryAfterSeconds;
  }
}

/** Read a non-2xx response body (JSON or not) into a ``MotetApiError``. */
export async function motetApiErrorFromResponse(response: Response): Promise<MotetApiError> {
  let body: unknown = undefined;
  try {
    const text = await response.text();
    if (text.trim()) {
      try {
        body = JSON.parse(text);
      } catch {
        body = undefined;
      }
    }
  } catch {
    body = undefined;
  }
  return new MotetApiError(
    chatTurnErrorFrom(body, {
      status: response.status,
      retryAfterHeader: response.headers?.get?.("Retry-After") ?? null,
    }),
  );
}

/**
 * Normalize anything caught around a fetch: a ``MotetApiError`` keeps its
 * info; a fetch ``TypeError`` is a retryable ``network_error``; other errors
 * use their message.
 */
export function chatTurnErrorFromUnknown(error: unknown): ChatTurnError {
  if (error instanceof MotetApiError) return error.info;
  if (isChatTurnError(error)) return error;
  if (error instanceof TypeError) return networkError();
  if (error instanceof Error) {
    return chatTurnErrorFrom({ message: error.message });
  }
  return chatTurnErrorFrom(error);
}

/** "Try again in N seconds." when the error carries a wait, else "". */
export function retryAfterHint(error: Pick<ChatTurnError, "retryable" | "retryAfterSeconds">): string {
  const wait = error.retryAfterSeconds;
  if (!error.retryable || wait == null || wait <= 0) return "";
  return `Try again in ${wait} second${wait === 1 ? "" : "s"}.`;
}
