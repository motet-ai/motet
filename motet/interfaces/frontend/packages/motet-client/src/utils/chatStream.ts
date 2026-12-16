/**
 * Motet Client - Chat Turn Stream
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     Runs one chat turn's stream to its end: ``POST /api/v1/chat`` with
 *     ``Accept: text/event-stream``, every frame to ``onEvent``, and, when
 *     the connection drops before a terminal frame (``end``, ``error``,
 *     ``suspended``), reattaches to the turn through
 *     ``GET /api/v1/tasks/{task_id}/events`` with ``Last-Event-ID`` set to
 *     the last frame id seen, so the reply keeps rendering from where it
 *     stopped. A dropped connection never stops the turn on the server, so
 *     sending the request again would start a second turn; reattaching is
 *     the only way to keep showing this one.
 *
 *     Reattach attempts wait ``REATTACH_DELAYS_MS`` between them (about a
 *     minute in all). A refused request that is not a connection failure
 *     (non-2xx before the stream) is delivered as an ``error`` frame at
 *     once. When every attempt fails, or the task is gone (404), the turn
 *     is reported with a ``stream_lost`` error frame, which is not
 *     retryable; the finished reply is in the conversation's history.
 *
 * Dependencies:
 *     - ./chatSse: consumeChatSse (frames with their ``id``)
 *     - ../api/chat: chatErrorOutput (synthetic error frames)
 *     - ../api/errors: motetApiErrorFromResponse, networkError, streamLostError
 *     - ../api/access: the chat and task paths, and the one request sender
 *
 * Usage:
 *     const outcome = await streamChatTurn({
 *       access: { headers: { Authorization: `Bearer ${jwt}` } },
 *       body: request,
 *       signal: controller.signal,
 *       onEvent: (evt) => turns.applyChunk(cid, evt),
 *       onReplayFromStart: () => turns.start(cid),
 *     });
 *
 * Notes:
 *     - The task id comes from the first frame that carries ``task_id``
 *       (``task_created``, the chat stream's first frame). A stream that
 *       drops before one is a retryable ``network_error``: nothing to
 *       reattach to.
 *     - Without a frame id (dropped before the first frame with one), the
 *       reattach replays from the start of the task stream; the caller's
 *       ``onReplayFromStart`` resets its message so frames are not applied
 *       twice.
 *     - Aborting the signal (Stop, or a newer request) ends everything
 *       quietly: no frame is delivered after it.
 */

import { chatErrorOutput, type ChatInput, type ChatOutput } from "../api/chat.ts";
import { motetApiErrorFromResponse, networkError, streamLostError } from "../api/errors.ts";
import { consumeChatSse } from "./chatSse.ts";
import { CHAT_PATH, apiFetch, resolveAccess, taskPath, type AccessSource } from "../api/access.ts";

/** A frame from the stream or a synthetic error frame, with its id when the server sent one. */
type Frame = ChatOutput & { id?: string };

/** Waits before each reattach attempt; after the last one fails the turn is reported lost. */
export const REATTACH_DELAYS_MS: readonly number[] = [1000, 2000, 4000, 8000, 15000, 30000];

/** Frame names after which a turn's stream is complete. */
export const TURN_TERMINAL_EVENTS: ReadonlySet<string> = new Set(["end", "error", "suspended"]);

/** How the stream ended: a terminal frame, an abort, or lost after every reattach failed. */
export type ChatStreamOutcome = "ended" | "aborted" | "lost";

export type ReattachInfo = {
  /** 1 for the first reattach attempt. */
  attempt: number;
  taskId: string;
  /** The frame id the reattach resumes after, when one was seen. */
  lastEntryId?: string;
};

export type StreamChatTurnOptions = {
  /**
   * How the requests reach the API. A function is asked before the chat
   * request and before every reattach, so a token renewed while the turn
   * runs is the one a reattach presents.
   */
  access: AccessSource;
  /** The turn to run; it is always asked for as a stream. */
  body: ChatInput;
  signal: AbortSignal;
  /** Every frame, in order, from the first connection and any reattach. */
  onEvent: (event: ChatOutput) => void;
  /** Called before a reattach replays the stream from its start (no frame id was seen). */
  onReplayFromStart?: () => void;
  /** Called before each reattach attempt. */
  onReattach?: (info: ReattachInfo) => void;
  sleep?: (ms: number, signal: AbortSignal) => Promise<void>;
  reattachDelaysMs?: readonly number[];
};

/** The ``task_id`` a frame carries, or "". */
export function taskIdOf(event: ChatOutput | undefined): string {
  const data = event?.data;
  if (!data || typeof data !== "object") return "";
  const taskId = (data as { task_id?: unknown }).task_id;
  return typeof taskId === "string" ? taskId.trim() : "";
}

function entryIdOf(event: Frame): string {
  return typeof event.id === "string" ? event.id.trim() : "";
}

function abortableSleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    if (signal.aborted) {
      resolve();
      return;
    }
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      resolve();
    };
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

/** A reattach is a GET: it carries no body, so no content type either. */
function withoutContentType(headers: Record<string, string>): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [key, value] of Object.entries(headers)) {
    if (key.toLowerCase() !== "content-type") out[key] = value;
  }
  return out;
}

export async function streamChatTurn(opts: StreamChatTurnOptions): Promise<ChatStreamOutcome> {
  const sleep = opts.sleep ?? abortableSleep;
  const delays = opts.reattachDelaysMs ?? REATTACH_DELAYS_MS;
  const { signal } = opts;
  let taskId = "";
  let lastEntryId = "";
  let terminal = false;

  const deliver = (event: Frame): void => {
    if (signal.aborted) return;
    const entryId = entryIdOf(event);
    if (entryId) lastEntryId = entryId;
    if (!taskId) taskId = taskIdOf(event);
    if (TURN_TERMINAL_EVENTS.has(String(event.event || "").trim())) terminal = true;
    opts.onEvent(event);
  };
  const settled = (): ChatStreamOutcome | null => (signal.aborted ? "aborted" : terminal ? "ended" : null);

  try {
    const res = await apiFetch(opts.access, CHAT_PATH, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify({ ...opts.body, stream: true }),
      signal,
    });
    if (!res.ok) {
      // Refused before streaming: the API's message is the turn error.
      const apiError = await motetApiErrorFromResponse(res);
      deliver(chatErrorOutput(apiError.info));
      return settled() ?? "ended";
    }
    await consumeChatSse(res, deliver, signal);
  } catch {
    // A connection failure: handled below like a stream that closed early.
  }
  const first = settled();
  if (first) return first;
  if (!taskId) {
    // Nothing to reattach to: the turn may never have started, so a resend is safe.
    deliver(chatErrorOutput(networkError()));
    return settled() ?? "ended";
  }

  for (let attempt = 0; attempt < delays.length; attempt += 1) {
    await sleep(delays[attempt], signal);
    if (signal.aborted) return "aborted";
    opts.onReattach?.({ attempt: attempt + 1, taskId, ...(lastEntryId ? { lastEntryId } : {}) });
    try {
      const access = await resolveAccess(opts.access);
      const res = await apiFetch({ ...access, headers: withoutContentType(access.headers) }, `${taskPath(taskId)}/events`, {
        method: "GET",
        headers: {
          Accept: "text/event-stream",
          ...(lastEntryId ? { "Last-Event-ID": lastEntryId } : {}),
        },
        signal,
      });
      if (res.status === 404) break; // the task is gone: its hour passed, or it was never registered
      if (res.ok) {
        if (!lastEntryId) opts.onReplayFromStart?.();
        await consumeChatSse(res, deliver, signal);
      }
    } catch {
      // Still unreachable: wait and try again.
    }
    const done = settled();
    if (done) return done;
  }
  if (signal.aborted) return "aborted";
  deliver(chatErrorOutput(streamLostError(taskId)));
  return "lost";
}
