/**
 * Motet Client - Chat Turns
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-21
 *
 * Description:
 *     Runs chat turns: one stream per conversation, each reduced into its
 *     own message in a ``LiveTurnRegistry``. A turn in one conversation
 *     never aborts or overwrites another's; starting a second turn in the
 *     same conversation closes the first one's stream.
 *
 *     ``run`` sends the chat request and follows the turn to its end
 *     through ``streamChatTurn``, so a dropped connection is reattached and
 *     every failure (a refused request, a lost connection, a failed turn)
 *     arrives as one ``error`` event the reducer keeps on the message's
 *     ``meta.error``.
 *
 *     ``follow`` shows a turn this page did not send, such as the turn an
 *     approval resumed under its own task: it reads that task's stream into
 *     the conversation's slot, continuing the reply it is given, and ends
 *     ``lost`` (showing nothing more) when the stream cannot be read, so
 *     the caller reads the conversation's history instead.
 *
 *     ``deliver`` sends a message while a turn runs: it joins that turn
 *     (whose stream then shows it), waits in the queue, or, when the turn
 *     had just ended, starts one of its own. ``nextTaskId`` names the turn
 *     that starts after the one that ended, for ``follow``.
 *
 *     ``stop`` is the Stop button: it asks the server to cancel the turn's
 *     task, marks the reply as stopped (the text it had is kept), then
 *     closes the stream. The explicit cancel matters because a browser may
 *     keep reading an aborted response, so the server can miss the
 *     disconnect. The task id comes from the stream's first frame, so Stop
 *     works from the first moment of a turn.
 *
 * Dependencies:
 *     - ./chatStream: streamChatTurn (the chat request and its reattach), followTaskTurn (another task's turn)
 *     - ./liveTurns: LiveTurnRegistry (one reduced message per conversation)
 *     - ../api/access: how the requests reach the API
 *
 * Usage:
 *     const turns = new ChatTurns({ access: () => ({ baseUrl, headers: { Authorization: `Bearer ${token()}` } }) });
 *     const stopListening = turns.liveTurns.subscribe(() => render(turns.liveTurns.get("conv-1")?.message));
 *     await turns.run({ conversation_id: "conv-1", agent_id: "core.default",
 *                       messages: [{ role: "user", content: "Hello" }] });
 *     turns.stop("conv-1");   // the Stop button
 *     await turns.follow("conv-1", resumeTaskId, { from: pausedReply });
 *
 * Notes:
 *     - ``deliver`` hands each event to the caller in place of the
 *       registry, for a UI library that keeps its own message store and
 *       reduces the event there
 *     - A request must name its ``conversation_id``: the registry, Stop and
 *       the conversation's history are all keyed by it
 */

import type { ChatInput, ChatMessage, ChatOutput } from "../api/chat.ts";
import { STOPPED_CHAT_EVENT } from "../api/chat.ts";
import { apiFetch, jsonHeaders, taskPath, type AccessSource } from "../api/access.ts";
import {
  deliverChatMessage, followTaskTurn, streamChatTurn, taskIdOf,
  type ChatStreamOutcome, type DeliveredMessage, type ReattachInfo,
} from "./chatStream.ts";
import { LiveTurnRegistry, tagChatOutputConversation } from "./liveTurns.ts";

export type ChatTurnsOptions = {
  /** How requests reach the API. A function is asked before each request, so a renewed token is used. */
  access: AccessSource;
  /** The registry the turns reduce into; a new one when not given. */
  liveTurns?: LiveTurnRegistry;
  /** Told before each reattach to a turn whose connection dropped. */
  onReattach?: (conversationId: string, info: ReattachInfo) => void;
};

export type RunTurnOptions = {
  /** This turn's own access, when it differs from the runner's. */
  access?: AccessSource;
  /** Receives each event, tagged with its conversation, in place of the registry; the receiver reduces it. */
  deliver?: (event: ChatOutput) => void;
};

export type FollowTurnOptions = {
  /** This follow's own access, when it differs from the runner's. */
  access?: AccessSource;
  /** The reply the turn continues; its frames reduce into it. A new reply when not given. */
  from?: ChatMessage;
};

type RunningTurn = {
  controller: AbortController;
  access: AccessSource;
  taskId: string;
  deliver: (event: ChatOutput) => void;
};

function conversationOf(value: unknown): string {
  return String(value || "").trim();
}

export class ChatTurns {
  readonly liveTurns: LiveTurnRegistry;
  /** How the runner's requests reach the API. */
  readonly access: AccessSource;
  private readonly onReattach?: (conversationId: string, info: ReattachInfo) => void;
  private readonly running = new Map<string, RunningTurn>();

  constructor(options: ChatTurnsOptions) {
    this.access = options.access;
    this.liveTurns = options.liveTurns ?? new LiveTurnRegistry();
    this.onReattach = options.onReattach;
  }

  /**
   * Send one turn and follow it to its end. Resolves with how the stream
   * ended: ``ended`` (a terminal event arrived, a failure included),
   * ``aborted`` (stopped, or replaced by a newer turn in the conversation)
   * or ``lost`` (the connection dropped and could not be reattached; the
   * turn is still running and its reply will be in the conversation).
   */
  async run(request: ChatInput, options: RunTurnOptions = {}): Promise<ChatStreamOutcome> {
    const conversationId = conversationOf(request?.conversation_id);
    if (!conversationId) throw new Error("A chat turn must name its conversation_id");
    this.running.get(conversationId)?.controller.abort();
    const controller = new AbortController();
    const turn: RunningTurn = {
      controller,
      access: options.access ?? this.access,
      taskId: "",
      deliver: (event) => {
        if (!turn.taskId) turn.taskId = taskIdOf(event);
        const tagged = tagChatOutputConversation(event, conversationId);
        if (options.deliver) options.deliver(tagged);
        else this.liveTurns.applyChunk(conversationId, tagged);
      },
    };
    this.running.set(conversationId, turn);
    this.liveTurns.start(conversationId);
    try {
      return await streamChatTurn({
        access: turn.access,
        body: request,
        signal: controller.signal,
        // streamChatTurn delivers nothing after an abort (a stopped turn keeps the text it had).
        onEvent: turn.deliver,
        // A replay from the start of the task stream rebuilds the message from empty.
        onReplayFromStart: () => this.liveTurns.start(conversationId),
        onReattach: (info) => this.onReattach?.(conversationId, info),
      });
    } finally {
      // A turn a newer one replaced leaves the registry to the newer one.
      if (this.running.get(conversationId) === turn) {
        this.running.delete(conversationId);
        this.liveTurns.markInactive(conversationId);
      }
    }
  }

  /**
   * Show a turn this page did not send (the task an approval resumed the
   * conversation's turn under) in the conversation's slot, from the start of
   * the task's stream to its terminal frame. Resolves ``ended``, ``aborted``
   * (stopped, or replaced by a newer turn) or ``lost``: the stream could not
   * be read, nothing was shown for that, and the reply is in the history.
   */
  async follow(conversationId: string, taskId: string, options: FollowTurnOptions = {}): Promise<ChatStreamOutcome> {
    const id = conversationOf(conversationId);
    if (!id) throw new Error("A followed turn must name its conversation");
    this.running.get(id)?.controller.abort();
    const controller = new AbortController();
    const turn: RunningTurn = {
      controller,
      access: options.access ?? this.access,
      taskId: String(taskId || "").trim(),
      deliver: (event) => {
        this.liveTurns.applyChunk(id, tagChatOutputConversation(event, id));
      },
    };
    this.running.set(id, turn);
    this.liveTurns.start(id, options.from, turn.taskId);
    try {
      return await followTaskTurn({
        access: turn.access,
        taskId: turn.taskId,
        signal: controller.signal,
        onEvent: turn.deliver,
        // A replay from the start rebuilds the reply from what it continued.
        onReplayFromStart: () => this.liveTurns.start(id, options.from, turn.taskId),
      });
    } finally {
      if (this.running.get(id) === turn) {
        this.running.delete(id);
        this.liveTurns.markInactive(id);
      }
    }
  }

  /**
   * Send a message to a conversation without touching the stream this page
   * reads: it joins the running turn, or waits in the queue with
   * ``if_running: "queue"``. Throws ``MotetApiError`` when it was not taken.
   */
  deliver(request: ChatInput, options: { access?: AccessSource } = {}): Promise<DeliveredMessage> {
    if (!conversationOf(request?.conversation_id)) throw new Error("A chat message must name its conversation_id");
    return deliverChatMessage({ access: options.access ?? this.access, body: request });
  }

  /** The turn that starts after the conversation's last one here ended, or "". */
  nextTaskId(conversationId: string): string {
    const live = this.liveTurns.get(conversationId);
    return live && !live.active ? String(live.message.meta?.nextTaskId || "") : "";
  }

  /** True while a conversation's stream is open. */
  isRunning(conversationId: string): boolean {
    const turn = this.running.get(conversationOf(conversationId));
    return !!turn && !turn.controller.signal.aborted;
  }

  /**
   * Stop a conversation's turn: cancel its task on the server, mark the
   * reply stopped, close the stream. False when no turn was streaming.
   */
  stop(conversationId: string): boolean {
    const turn = this.running.get(conversationOf(conversationId));
    if (!turn || turn.controller.signal.aborted) return false;
    if (turn.taskId) {
      const { taskId } = turn;
      void apiFetch(turn.access, `${taskPath(taskId)}/cancel`, {
        method: "POST",
        headers: jsonHeaders({ Accept: "application/json" }),
        body: JSON.stringify({ reason: "user_stop" }),
        // The stream is closed either way; a cancel that did not arrive leaves the turn to finish on its own.
      }).catch(() => undefined);
    }
    turn.deliver({ event: STOPPED_CHAT_EVENT, data: {} });
    turn.controller.abort();
    return true;
  }

  /** Close a conversation's stream without stopping its turn on the server; every stream when no id is given. */
  abort(conversationId?: string): void {
    const id = conversationOf(conversationId);
    if (id) {
      this.running.get(id)?.controller.abort();
      return;
    }
    this.running.forEach((turn) => turn.controller.abort());
  }
}
