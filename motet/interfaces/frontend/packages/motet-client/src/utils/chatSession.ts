/**
 * Motet Client - Chat Session
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     One conversation as a chat view shows it: the messages so far, the
 *     reply as it streams, and whether a turn is running. ``send`` adds the
 *     person's message and runs the turn; the reply grows in ``messages``
 *     and stays there when it ends, with its steps, sources and cost on
 *     ``meta`` and a failure on ``meta.error``. ``retry`` sends the last
 *     message again in place of a failed exchange, ``stop`` is the Stop
 *     button, and ``load`` reads the stored conversation so a reopened page
 *     shows it.
 *
 *     The state object is replaced on every change and kept between
 *     changes, so it fits a store subscription (React's
 *     ``useSyncExternalStore``, a Svelte store, a Vue ``shallowRef``).
 *
 * Dependencies:
 *     - ./chatTurns: the turn runner and its live-turn registry
 *     - ../api/conversations: the stored conversation, for ``load``
 *
 * Usage:
 *     const session = new ChatSession({ turns, conversationId, request: { agent_id: "core.default" } });
 *     const stop = session.subscribe(() => render(session.getState()));
 *     await session.load();                // a conversation the person had before
 *     await session.send("What changed in the last release?");
 *
 * Notes:
 *     - Only the new message is sent with a turn: the conversation's earlier
 *       turns are the server's, by ``conversation_id``. ``sendTranscript``
 *       sends the messages so far as well, for an agent whose turns do not
 *       read the stored conversation
 *     - A session nobody subscribes to leaves a reply in the registry, where
 *       the next session of the conversation picks it up
 */

import type { ChatInput, ChatMessage } from "../api/chat.ts";
import { getConversation, mapHistoryToMessages } from "../api/conversations.ts";
import type { ChatStreamOutcome } from "./chatStream.ts";
import type { ChatTurns } from "./chatTurns.ts";

/** What a turn sends besides the conversation and the message: the agent, the surface, overrides, context. */
export type ChatTurnSettings = Omit<ChatInput, "messages" | "conversation_id">;

export type ChatSessionOptions = {
  turns: ChatTurns;
  conversationId: string;
  /** The settings each turn is sent with; a function is asked when a message is sent. */
  request?: ChatTurnSettings | (() => ChatTurnSettings);
  /** Messages the view starts from. */
  initialMessages?: ChatMessage[];
  /**
   * Send the messages so far with each new one. Only for an agent whose turns do not read the stored
   * conversation (one with no context-prepare step): for any other agent the server's copy is the
   * history and the earlier messages a client sends are dropped.
   */
  sendTranscript?: boolean;
};

export type ChatSessionState = {
  /** The conversation so far, oldest first; while a turn runs the last one is its reply, growing. */
  messages: ChatMessage[];
  /** True while a turn of this conversation is running. */
  busy: boolean;
};

export type SendOptions = {
  /** Files the person attached, as the upload answered them. */
  attachments?: ChatMessage["attachments"];
};

/** The messages a transcript sends: what the person and the agent said, without replies that came back empty. */
function spokenMessages(messages: ChatMessage[]): ChatMessage[] {
  return messages
    .filter((message) => (message.role === "user" || message.role === "assistant") && message.content.trim())
    .map((message) => ({ role: message.role, content: message.content }));
}

export class ChatSession {
  readonly conversationId: string;
  private readonly turns: ChatTurns;
  private readonly request: ChatSessionOptions["request"];
  private readonly sendTranscript: boolean;
  private history: ChatMessage[];
  private sending = false;
  private state: ChatSessionState;
  private readonly listeners = new Set<() => void>();
  private stopWatching: (() => void) | null = null;

  constructor(options: ChatSessionOptions) {
    this.conversationId = String(options.conversationId || "").trim();
    if (!this.conversationId) throw new Error("A chat session must name its conversation");
    this.turns = options.turns;
    this.request = options.request;
    this.sendTranscript = options.sendTranscript === true;
    this.history = options.initialMessages ?? [];
    this.state = this.read();
  }

  /** Call ``listener`` after each change; returns the unsubscribe. */
  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    if (!this.stopWatching) {
      this.stopWatching = this.turns.liveTurns.subscribe(() => this.refresh());
      this.refresh();
    }
    return () => {
      this.listeners.delete(listener);
      if (this.listeners.size === 0 && this.stopWatching) {
        this.stopWatching();
        this.stopWatching = null;
      }
    };
  };

  /** The messages and whether a turn runs: the same object until something changes. */
  getState = (): ChatSessionState => this.state;

  /**
   * Send the person's message and follow the turn to its end. Resolves with how the stream ended, or null
   * when nothing was sent (an empty message, or a turn already running).
   */
  send = async (text: string, options: SendOptions = {}): Promise<ChatStreamOutcome | null> => {
    const content = String(text || "").trim();
    if (!content || this.state.busy) return null;
    this.keepFinishedReply();
    const message: ChatMessage = { role: "user", content, ...(options.attachments?.length ? { attachments: options.attachments } : {}) };
    const earlier = this.sendTranscript ? spokenMessages(this.history) : [];
    this.history = [...this.history, message];
    this.sending = true;
    this.refresh();
    const settings = typeof this.request === "function" ? this.request() : this.request;
    try {
      return await this.turns.run({
        ...settings,
        conversation_id: this.conversationId,
        messages: [...earlier, { role: "user", content, ...(message.attachments ? { attachments: message.attachments } : {}) }],
      });
    } finally {
      this.sending = false;
      // With nobody watching, the reply stays in the registry for the conversation's next session.
      if (this.listeners.size > 0) this.keepFinishedReply();
      this.refresh();
    }
  };

  /** Send the last message again, in place of it and everything after it (a failed reply). */
  retry = async (): Promise<ChatStreamOutcome | null> => {
    if (this.state.busy) return null;
    this.keepFinishedReply();
    const last = this.history.map((message) => message.role).lastIndexOf("user");
    if (last < 0) return null;
    const { content, attachments } = this.history[last];
    this.history = this.history.slice(0, last);
    return this.send(content, { attachments });
  };

  /** Stop the running turn: its reply keeps the text it had. */
  stop = (): void => {
    this.turns.stop(this.conversationId);
  };

  /** Read the stored conversation's newest page into the view; a conversation the server has not seen stays empty. */
  load = async (): Promise<void> => {
    const stored = await getConversation(this.turns.access, this.conversationId);
    if (!stored || this.sending) return;
    this.history = mapHistoryToMessages(stored.history).map((message) => ({ ...message, status: "success" as const }));
    this.refresh();
  };

  /** A reply whose stream has closed joins the messages, and its registry entry goes. */
  private keepFinishedReply(): void {
    const live = this.turns.liveTurns.get(this.conversationId);
    if (!live || live.active || this.turns.isRunning(this.conversationId)) return;
    this.history = [...this.history, live.message];
    this.turns.liveTurns.clear(this.conversationId);
  }

  private read(): ChatSessionState {
    const live = this.turns.liveTurns.get(this.conversationId);
    return {
      messages: live ? [...this.history, live.message] : this.history,
      busy: this.sending || this.turns.liveTurns.isActive(this.conversationId),
    };
  }

  private refresh(): void {
    const next = this.read();
    const prev = this.state;
    const same = next.busy === prev.busy && next.messages.length === prev.messages.length
      && next.messages.every((message, index) => message === prev.messages[index]);
    if (same) return;
    this.state = next;
    this.listeners.forEach((listener) => listener());
  }
}
