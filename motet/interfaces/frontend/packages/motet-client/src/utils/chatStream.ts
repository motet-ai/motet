/**
 * Motet Client - Chat Turn Stream
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-19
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
 *     ``followTaskTurn`` shows a turn this page did not send: a turn an
 *     approval resumed runs as its own task, so it reads that task's stream
 *     from the start through the same events path, and reattaches the same
 *     way after a drop. It delivers only the task's own frames: when it
 *     cannot reach the stream, or the task is gone, it ends ``lost`` and
 *     the caller reads the reply from the conversation's history instead.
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
 *     const followed = await followTaskTurn({ access, taskId: resumeTaskId, signal, onEvent });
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
import { MotetApiError, chatTurnErrorFrom, motetApiErrorFromResponse, networkError, streamLostError } from "../api/errors.ts";
import { consumeChatSse } from "./chatSse.ts";
import { CHAT_PATH, apiFetch, resolveAccess, taskPath, type AccessSource } from "../api/access.ts";

/** A frame from the stream or a synthetic error frame, with its id when the server sent one. */
type Frame = ChatOutput & { id?: string };

/** Waits before each reattach attempt; after the last one fails the turn is reported lost. */
export const REATTACH_DELAYS_MS: readonly number[] = [1000, 2000, 4000, 8000, 15000, 30000];

/** Frame names after which a turn's stream is complete. */
export const TURN_TERMINAL_EVENTS: ReadonlySet<string> = new Set(["end", "error", "suspended"]);

/** A followed task's stream is complete after these too: a task that is not a turn ends with ``task_end``. */
const FOLLOW_TERMINAL_EVENTS: ReadonlySet<string> = new Set([...TURN_TERMINAL_EVENTS, "task_end"]);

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

/** What a stream has seen so far: the task, the last frame id, whether a terminal frame arrived. */
type StreamState = { taskId: string; lastEntryId: string; terminal: boolean };

/** Hands each frame on (none after an abort) and keeps the stream's state. */
function frameDeliverer(
  state: StreamState,
  signal: AbortSignal,
  onEvent: (event: ChatOutput) => void,
  terminals: ReadonlySet<string>,
): (event: Frame) => void {
  return (event) => {
    if (signal.aborted) return;
    const entryId = entryIdOf(event);
    if (entryId) state.lastEntryId = entryId;
    if (!state.taskId) state.taskId = taskIdOf(event);
    if (terminals.has(String(event.event || "").trim())) state.terminal = true;
    onEvent(event);
  };
}

/**
 * Read ``state.taskId``'s stream after ``state.lastEntryId`` (from its start
 * without one), waiting ``delays[i]`` before attempt ``i`` while it drops
 * before a terminal frame. True once a terminal frame arrived; false when
 * every attempt failed or the task is gone (404).
 */
async function attachToTask(opts: {
  access: AccessSource;
  state: StreamState;
  signal: AbortSignal;
  deliver: (event: Frame) => void;
  delays: readonly number[];
  sleep: (ms: number, signal: AbortSignal) => Promise<void>;
  onReplayFromStart?: () => void;
  onAttempt?: (attempt: number) => void;
}): Promise<boolean> {
  const { state, signal } = opts;
  for (let attempt = 0; attempt < opts.delays.length; attempt += 1) {
    if (opts.delays[attempt] > 0) await opts.sleep(opts.delays[attempt], signal);
    if (signal.aborted) return false;
    opts.onAttempt?.(attempt + 1);
    try {
      const access = await resolveAccess(opts.access);
      const res = await apiFetch({ ...access, headers: withoutContentType(access.headers) }, `${taskPath(state.taskId)}/events`, {
        method: "GET",
        headers: {
          Accept: "text/event-stream",
          ...(state.lastEntryId ? { "Last-Event-ID": state.lastEntryId } : {}),
        },
        signal,
      });
      if (res.status === 404) return false; // the task is gone: its hour passed, or it was never registered
      if (res.ok) {
        if (!state.lastEntryId) opts.onReplayFromStart?.();
        await consumeChatSse(res, opts.deliver, signal);
      }
    } catch {
      // Still unreachable: wait and try again.
    }
    if (state.terminal || signal.aborted) return state.terminal;
  }
  return false;
}

export async function streamChatTurn(opts: StreamChatTurnOptions): Promise<ChatStreamOutcome> {
  const sleep = opts.sleep ?? abortableSleep;
  const delays = opts.reattachDelaysMs ?? REATTACH_DELAYS_MS;
  const { signal } = opts;
  const state: StreamState = { taskId: "", lastEntryId: "", terminal: false };
  const deliver = frameDeliverer(state, signal, opts.onEvent, TURN_TERMINAL_EVENTS);
  const settled = (): ChatStreamOutcome | null => (signal.aborted ? "aborted" : state.terminal ? "ended" : null);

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
  if (!state.taskId) {
    // Nothing to reattach to: the turn may never have started, so a resend is safe.
    deliver(chatErrorOutput(networkError()));
    return settled() ?? "ended";
  }

  await attachToTask({
    access: opts.access,
    state,
    signal,
    deliver,
    delays,
    sleep,
    onReplayFromStart: opts.onReplayFromStart,
    onAttempt: (attempt) =>
      opts.onReattach?.({ attempt, taskId: state.taskId, ...(state.lastEntryId ? { lastEntryId: state.lastEntryId } : {}) }),
  });
  const done = settled();
  if (done) return done;
  deliver(chatErrorOutput(streamLostError(state.taskId)));
  return "lost";
}

/** What became of a message sent to a conversation that has a turn running. */
export type DeliveredMessage =
  /** The turn ``taskId`` reads it: the running one, or the next when that one is storing its reply. */
  | { outcome: "joined"; taskId: string; messageId: string; notApplied: string[] }
  /** It waits for its own turn, ``place`` in the queue (1 is next). */
  | { outcome: "queued"; messageId: string; place: number }
  /** Nothing ran any more: it started the turn ``taskId``. */
  | { outcome: "started"; taskId: string };

/**
 * Send a message to a conversation whose running turn the caller already
 * reads. The answer's first frame says what became of the message; the
 * frames after it are the running turn's own, so the response is closed
 * there. Throws ``MotetApiError`` when the message was not taken.
 */
export async function deliverChatMessage(opts: { access: AccessSource; body: ChatInput }): Promise<DeliveredMessage> {
  const reading = new AbortController();
  let first: ChatOutput | undefined;
  try {
    const res = await apiFetch(opts.access, CHAT_PATH, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify({ ...opts.body, stream: true }),
      signal: reading.signal,
    });
    if (!res.ok) throw await motetApiErrorFromResponse(res);
    if (res.status === 202) {
      const body = await res.json();
      return { outcome: "queued", messageId: String(body.message_id || ""), place: Number(body.place) || 1 };
    }
    await consumeChatSse(res, (event) => {
      first ??= event;
      reading.abort();
    }, reading.signal);
  } catch (error) {
    // Closing the response after its first frame ends the read with an abort.
    if (!first) throw error instanceof MotetApiError ? error : new MotetApiError(networkError());
  }
  const taskId = taskIdOf(first);
  if (first?.event === "steered" && taskId) {
    return {
      outcome: "joined", taskId, messageId: String(first.data?.message_id || ""),
      notApplied: Array.isArray(first.data?.not_applied) ? first.data.not_applied.map(String) : [],
    };
  }
  if (first?.event === "task_created" && taskId) return { outcome: "started", taskId };
  throw new MotetApiError(first?.event === "error" ? chatTurnErrorFrom(first.data) : networkError());
}

export type FollowTaskTurnOptions = {
  /** How the requests reach the API; a function is asked before every attempt. */
  access: AccessSource;
  /** The task to show: a turn this page did not send (an approval's resumed turn). */
  taskId: string;
  signal: AbortSignal;
  /** The task's own frames, in order; nothing synthetic. */
  onEvent: (event: ChatOutput) => void;
  /** Called before the stream is read from its start again (no frame id was seen). */
  onReplayFromStart?: () => void;
  sleep?: (ms: number, signal: AbortSignal) => Promise<void>;
  reattachDelaysMs?: readonly number[];
};

/**
 * Show a task's turn from the start of its stream to its terminal frame,
 * reattaching after a drop. ``ended`` once a terminal frame arrived,
 * ``aborted`` when the signal ended it, ``lost`` when the stream could not
 * be read (the reply is then in the conversation's history).
 */
export async function followTaskTurn(opts: FollowTaskTurnOptions): Promise<ChatStreamOutcome> {
  const { signal } = opts;
  const taskId = String(opts.taskId || "").trim();
  if (!taskId) return "lost";
  const state: StreamState = { taskId, lastEntryId: "", terminal: false };
  const ended = await attachToTask({
    access: opts.access,
    state,
    signal,
    deliver: frameDeliverer(state, signal, opts.onEvent, FOLLOW_TERMINAL_EVENTS),
    // The first read is at once; after a drop it waits like a chat turn's reattach.
    delays: [0, ...(opts.reattachDelaysMs ?? REATTACH_DELAYS_MS)],
    sleep: opts.sleep ?? abortableSleep,
    onReplayFromStart: opts.onReplayFromStart,
  });
  if (signal.aborted) return "aborted";
  return ended ? "ended" : "lost";
}
