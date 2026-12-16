/**
 * Motet Client - Chat Turns
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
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
 *     ``stop`` is the Stop button: it asks the server to cancel the turn's
 *     task, marks the reply as stopped (the text it had is kept), then
 *     closes the stream. The explicit cancel matters because a browser may
 *     keep reading an aborted response, so the server can miss the
 *     disconnect. The task id comes from the stream's first frame, so Stop
 *     works from the first moment of a turn.
 *
 * Dependencies:
 *     - ./chatStream: streamChatTurn (the chat request and its reattach)
 *     - ./liveTurns: LiveTurnRegistry (one reduced message per conversation)
 *     - ../api/access: how the requests reach the API
 *
 * Usage:
 *     const turns = new ChatTurns({ access: () => ({ baseUrl, headers: { Authorization: `Bearer ${token()}` } }) });
 *     const stopListening = turns.liveTurns.subscribe(() => render(turns.liveTurns.get("conv-1")?.message));
 *     await turns.run({ conversation_id: "conv-1", agent_id: "core.default",
 *                       messages: [{ role: "user", content: "Hello" }] });
 *     turns.stop("conv-1");   // the Stop button
 *
 * Notes:
 *     - ``deliver`` hands each event to the caller in place of the
 *       registry, for a UI library that keeps its own message store and
 *       reduces the event there
 *     - A request must name its ``conversation_id``: the registry, Stop and
 *       the conversation's history are all keyed by it
 */

import type { ChatInput, ChatOutput } from "../api/chat.ts";
import { STOPPED_CHAT_EVENT } from "../api/chat.ts";
import { apiFetch, jsonHeaders, taskPath, type AccessSource } from "../api/access.ts";
import { streamChatTurn, taskIdOf, type ChatStreamOutcome, type ReattachInfo } from "./chatStream.ts";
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
