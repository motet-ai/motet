/**
 * Motet Client - Chat Session
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     One conversation as a chat view shows it: the messages so far, the
 *     reply as it streams, and whether a turn is running. ``send`` adds the
 *     person's message and runs the turn; the reply grows in ``messages``
 *     and stays there when it ends, with its steps, sources and cost on
 *     ``meta`` and a failure on ``meta.error``. ``retry`` sends the last
 *     message again in place of a failed exchange, ``stop`` is the Stop
 *     button, and ``load`` reads the stored conversation so a reopened page
 *     shows it, with the chat it was started from and the new chats its cards
 *     created. ``followResumed`` shows the turn an approval resumed.
 *
 *     The person can write while a turn runs. ``send`` then joins the
 *     message to that turn: the agent reads it before its next step, and
 *     ``messages`` shows it between the reply so far and the rest.
 *     ``enqueue`` makes it wait for a turn of its own instead: ``queue``
 *     lists the waiting messages, which ``editQueued``, ``removeQueued``
 *     and ``sendQueued`` change until their turn starts. The session
 *     follows each next turn by itself.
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
import {
  deleteQueuedMessage, editQueuedMessage, getConversation, getConversationQueue, mapHistoryToMessages, sendQueuedMessage,
  type ConversationQueue, type ConversationStartedChat, type ConversationStartedFrom,
} from "../api/conversations.ts";
import { chatTurnErrorFromUnknown, type ChatTurnError } from "../api/errors.ts";
import type { ChatStreamOutcome } from "./chatStream.ts";
import type { ChatTurns } from "./chatTurns.ts";
import { replyParts } from "./joinedMessages.ts";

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
  /** The person's messages that wait for their own turns, and why the queue is held, when it is. */
  queue: ConversationQueue;
  /** Why the last message sent while a turn ran, or the last change to the queue, was refused; null otherwise. */
  sendError: ChatTurnError | null;
  /** The conversation this one was started from, as ``load`` read it; null otherwise. */
  startedFrom: ConversationStartedFrom | null;
  /** The new chats this conversation's cards created, as ``load`` read them: a listed card was already used. */
  started: ConversationStartedChat[];
};

/** How a sent message went: its turn's stream ended, or it joined the running turn, or it waits in the queue. */
export type SendOutcome = ChatStreamOutcome | "joined" | "queued";

const EMPTY_QUEUE: ConversationQueue = { held: null, messages: [] };
const NONE_STARTED: ConversationStartedChat[] = [];

export type SendOptions = {
  /** Files the person attached, as the upload answered them. */
  attachments?: ChatMessage["attachments"];
  /** Ids of the person's other conversations the message mentions: the agent may ask them without a confirmation. */
  mentions?: string[];
};

/** The messages a transcript sends: what the person and the agent said, without replies that came back empty. */
function spokenMessages(messages: ChatMessage[]): ChatMessage[] {
  return messages
    .filter((message) => (message.role === "user" || message.role === "assistant") && message.content.trim())
    .map((message) => ({ role: message.role, content: message.content }));
}

/** What the person wrote as a message, or null when there is nothing to send. */
function personMessage(text: string, options: SendOptions): ChatMessage | null {
  const content = String(text || "").trim();
  if (!content) return null;
  return {
    role: "user", content,
    ...(options.attachments?.length ? { attachments: options.attachments } : {}),
    ...(options.mentions?.length ? { mentions: options.mentions } : {}),
  };
}

export class ChatSession {
  readonly conversationId: string;
  private readonly turns: ChatTurns;
  private readonly request: ChatSessionOptions["request"];
  private readonly sendTranscript: boolean;
  private history: ChatMessage[];
  private sending = false;
  private queue: ConversationQueue = EMPTY_QUEUE;
  private sendError: ChatTurnError | null = null;
  private startedFrom: ConversationStartedFrom | null = null;
  private started = NONE_STARTED;
  /** A turn a message started just as the one shown here ended: shown after it. */
  private startedAfter: { taskId: string; message: ChatMessage } | null = null;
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
   * Send the person's message. With no turn running it starts one, and resolves with how that turn's stream
   * ended, once the turns queued after it have ended too. While a turn runs it joins that turn (``joined``).
   * Null when nothing was sent: an empty message, or one refused (``sendError``).
   */
  send = async (text: string, options: SendOptions = {}): Promise<SendOutcome | null> => {
    const message = personMessage(text, options);
    if (!message) return null;
    if (this.state.busy) return this.deliver(message);
    this.keepFinishedReply();
    const earlier = this.sendTranscript ? spokenMessages(this.history) : [];
    this.history = [...this.history, message];
    this.sendError = null;
    return this.follow(() => this.turns.run(this.requestFor(message, earlier)));
  };

  /**
   * Put the person's message in the queue: it runs as a turn of its own once the running turn, and the
   * messages queued before it, have their replies. With nothing running it starts its turn now.
   */
  enqueue = async (text: string, options: SendOptions = {}): Promise<SendOutcome | null> => {
    const message = personMessage(text, options);
    return message ? this.deliver(message, "queue") : null;
  };

  /** Change what a queued message says. */
  editQueued = (messageId: string, text: string): Promise<void> =>
    this.changeQueue(() => editQueuedMessage(this.turns.access, this.conversationId, messageId, text));

  /** Take a message off the queue. */
  removeQueued = (messageId: string): Promise<void> =>
    this.changeQueue(() => deleteQueuedMessage(this.turns.access, this.conversationId, messageId));

  /** Send a queued message now: it joins the running turn, or starts its own. */
  sendQueued = async (messageId: string): Promise<void> => {
    let started = "";
    await this.changeQueue(async () => {
      const sent = await sendQueuedMessage(this.turns.access, this.conversationId, messageId);
      if (sent.outcome === "started" && sent.task_id) started = sent.task_id;
      return getConversationQueue(this.turns.access, this.conversationId);
    });
    if (started && !this.state.busy) {
      this.keepFinishedReply();
      await this.follow(() => this.turns.follow(this.conversationId, started));
    }
  };

  /**
   * Show the turn an approval resumed (``taskId``, its own task) as it runs, continuing the reply it paused in.
   * True once it is shown to its end, or the person stopped it; false when it cannot be (a turn runs here, or
   * its stream could not be read): ``load`` the conversation instead.
   */
  followResumed = async (taskId: string): Promise<boolean> => {
    const id = String(taskId || "").trim();
    if (!id || this.state.busy) return false;
    this.keepFinishedReply();
    const last = this.history[this.history.length - 1];
    const paused = last?.role === "assistant" ? last : undefined;
    // The followed reply starts from the paused one, so it takes its place.
    if (paused) this.history = this.history.slice(0, -1);
    const outcome = await this.follow(() => this.turns.follow(this.conversationId, id, { from: paused }));
    return outcome !== "lost";
  };

  private requestFor(message: ChatMessage, earlier: ChatMessage[] = []): ChatInput {
    const settings = typeof this.request === "function" ? this.request() : this.request;
    const { content, attachments, mentions } = message;
    return {
      ...settings,
      conversation_id: this.conversationId,
      messages: [...earlier, { role: "user", content, ...(attachments ? { attachments } : {}) }],
      ...(mentions ? { mentions: mentions.map((conversation_id) => ({ conversation_id })) } : {}),
    };
  }

  /** Hand a message to the conversation's running turn, or to its queue. */
  private async deliver(message: ChatMessage, ifRunning?: "queue"): Promise<SendOutcome | null> {
    this.sendError = null;
    this.refresh();
    try {
      const sent = await this.turns.deliver({ ...this.requestFor(message), ...(ifRunning ? { if_running: ifRunning } : {}) });
      if (sent.outcome === "queued") {
        await this.refreshQueue();
        return "queued";
      }
      if (sent.outcome === "joined") {
        // The turn this page reads shows the message itself; one it does not read is followed from here.
        if (!this.state.busy) await this.follow(() => this.turns.follow(this.conversationId, sent.taskId));
        return "joined";
      }
      if (this.sending) {
        this.startedAfter = { taskId: sent.taskId, message };
        return "joined";
      }
      this.keepFinishedReply();
      this.history = [...this.history, message];
      return await this.follow(() => this.turns.follow(this.conversationId, sent.taskId));
    } catch (error) {
      this.sendError = chatTurnErrorFromUnknown(error);
      this.refresh();
      return null;
    }
  }

  private async changeQueue(change: () => Promise<ConversationQueue>): Promise<void> {
    this.sendError = null;
    try {
      this.queue = await change();
    } catch (error) {
      this.sendError = chatTurnErrorFromUnknown(error);
      await this.refreshQueue();
    }
    this.refresh();
  }

  private async refreshQueue(): Promise<void> {
    try {
      this.queue = await getConversationQueue(this.turns.access, this.conversationId);
      this.refresh();
    } catch {
      // The list shown stays; the next change or turn reads it again.
    }
  }

  /** Run a turn's stream to its end, then each turn that starts after it. */
  private async follow(first: () => Promise<ChatStreamOutcome>): Promise<ChatStreamOutcome> {
    this.sending = true;
    this.refresh();
    try {
      let outcome = await first();
      while (outcome === "ended") {
        const started = this.startedAfter;
        const next = this.turns.nextTaskId(this.conversationId) || started?.taskId;
        if (!next) break;
        this.keepFinishedReply();
        if (started) {
          this.startedAfter = null;
          if (next === started.taskId) this.history = [...this.history, started.message];
        }
        if (this.queue.messages.length) void this.refreshQueue();
        outcome = await this.turns.follow(this.conversationId, next);
      }
      return outcome;
    } finally {
      if (this.queue.messages.length) void this.refreshQueue();
      this.sending = false;
      // With nobody watching, the reply stays in the registry for the conversation's next session.
      if (this.listeners.size > 0) this.keepFinishedReply();
      this.refresh();
    }
  };

  /** Send the last message again, in place of it and everything after it (a failed reply). */
  retry = async (): Promise<SendOutcome | null> => {
    if (this.state.busy) return null;
    this.keepFinishedReply();
    const last = this.history.map((message) => message.role).lastIndexOf("user");
    if (last < 0) return null;
    const { content, attachments, mentions } = this.history[last];
    this.history = this.history.slice(0, last);
    return this.send(content, { attachments, mentions });
  };

  /** Stop the running turn: its reply keeps the text it had. */
  stop = (): void => {
    this.turns.stop(this.conversationId);
  };

  /** Read the stored conversation's newest page into the view; a conversation the server has not seen stays empty. */
  load = async (): Promise<void> => {
    const stored = await getConversation(this.turns.access, this.conversationId);
    if (!stored || this.sending) return;
    this.queue = stored.queue ?? EMPTY_QUEUE;
    this.startedFrom = stored.started_from ?? null;
    this.started = stored.started?.length ? stored.started : NONE_STARTED;
    this.history = mapHistoryToMessages(stored.history).map((message) => ({ ...message, status: "success" as const }));
    this.refresh();
  };

  /** A reply whose stream has closed joins the messages, and its registry entry goes. */
  private keepFinishedReply(): void {
    const live = this.turns.liveTurns.get(this.conversationId);
    if (!live || live.active || this.turns.isRunning(this.conversationId)) return;
    this.history = [...this.history, ...replyParts(live.message)];
    this.turns.liveTurns.clear(this.conversationId);
  }

  private read(): ChatSessionState {
    const live = this.turns.liveTurns.get(this.conversationId);
    return {
      messages: live ? [...this.history, ...replyParts(live.message)] : this.history,
      busy: this.sending || this.turns.liveTurns.isActive(this.conversationId),
      queue: this.queue,
      sendError: this.sendError,
      startedFrom: this.startedFrom,
      started: this.started,
    };
  }

  private refresh(): void {
    const next = this.read();
    const prev = this.state;
    const same = next.busy === prev.busy && next.queue === prev.queue && next.sendError === prev.sendError
      && next.startedFrom === prev.startedFrom && next.started === prev.started
      && next.messages.length === prev.messages.length
      && next.messages.every((message, index) => message === prev.messages[index]);
    if (same) return;
    this.state = next;
    this.listeners.forEach((listener) => listener());
  }
}
