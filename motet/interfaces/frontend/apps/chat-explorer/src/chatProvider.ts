/**
 * Motet - Chat Explorer - Chat Provider
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     Ant Design X chat provider over the framework-free client
 *     (@motet/client): its chat turn runner, event reducer and live-turn
 *     registry.
 *
 *     Each conversation_id keeps its own stream and reduced message. A send
 *     in one chat does not abort or overwrite another chat's stream.
 *     Chunks reduce into that owner slot. The hook overlays the owner (or
 *     a projected spawn child) onto the visible thread.
 *
 *     The stream itself is the client's ``ChatTurns``: the chat POST, and, when the
 *     connection drops before ``end``, a reattach to the turn through
 *     ``GET /api/v1/tasks/{task_id}/events`` after the last frame id, so the
 *     reply keeps rendering while the turn runs on. A drop that cannot be
 *     reattached within about a minute ends the reply with a
 *     ``stream_lost`` notice (not retryable: the turn is still running).
 *
 *     Failures all arrive as one SSE ``error`` frame: a non-2xx response
 *     before the stream (unknown agent, tenant waking, …), a connection
 *     that fails before the turn's task id (retryable) and a lost stream
 *     are synthetic ``error`` events with a user-safe message, code and
 *     retry hint, so the reducer stores them on ``meta.error`` like a
 *     streamed failure.
 *
 *     ``followTask`` shows a turn the page did not send: the task an
 *     approval resumed the conversation's turn under, read from the start of
 *     its stream into the conversation's live slot, continuing the reply the
 *     turn paused in.
 *
 *     A message sent while a turn runs goes through ``deliver``, which
 *     leaves the conversation's stream alone: the message joins that turn
 *     or waits in the queue. ``nextTaskId`` names the turn that starts once
 *     one has ended.
 *
 *     Stop cancels the task on the server, feeds a local ``stopped`` event
 *     into that conversation's message (status success, ``meta.stopped``,
 *     no thinking status), then closes the stream quietly. Events read after
 *     the stop are dropped. The task id comes from the stream's first frame
 *     (``task_created``), so Stop works from the first moment of a turn.
 *
 * Dependencies:
 *     - @motet/client: protocol types, ChatTurns (the stream, its reattach
 *       and Stop), the live-turn registry
 *     - @ant-design/x-sdk: AbstractChatProvider, TransformMessage
 */
import {
  AbstractChatProvider,
  type TransformMessage,
  type XRequestOptions,
} from "@ant-design/x-sdk";

import {
  type ChatMessage,
  type ChatInput as TurnRequest,
  type ChatOutput,
  ChatTurns,
  type ChatStreamOutcome,
  type DeliveredMessage,
  LiveTurnRegistry,
  chatOutputConversationId,
  DEFAULT_STREAM_AGENT_KEY,
} from "@motet/client";

/** What the provider is handed for a turn: the chat request, and the headers its requests carry. */
export type ChatInput = TurnRequest & { headers?: Record<string, string> };
export type { ChatMessage, ChatOutput };

type StreamCallbacks = {
  onUpdate?: (data: ChatOutput, responseHeaders: Headers) => unknown;
  onSuccess?: (data: ChatOutput[], responseHeaders: Headers) => unknown;
  onError?: (error: unknown, errorInfo?: unknown, responseHeaders?: Headers) => unknown;
};

/** The request's own headers (credentials, X-Role, ...); content and accept types are the stream's. */
function buildHeaders(params: Partial<ChatInput> | undefined): Record<string, string> {
  const headers: Record<string, string> = {};
  const extra = params?.headers as Record<string, string> | undefined;
  if (extra) {
    Object.entries(extra).forEach(([k, v]) => {
      if (v) headers[k] = v;
    });
  }
  return headers;
}

/**
 * The request Ant Design X drives. XRequest keeps one controller per run(),
 * which would abort a still-running sibling chat, so every run goes to the
 * client's ``ChatTurns``: one stream per conversation.
 */
class MultiplexChatRequest {
  readonly manual = true;
  options: { callbacks?: StreamCallbacks; params?: Partial<ChatInput> } = {
    callbacks: {},
    params: {},
  };

  constructor(private readonly turns: ChatTurns) {}

  /**
   * Start a conversation's turn. ``sdkOwned`` (the default) hands each event
   * to the X SDK's store, which reduces it through ``transformMessage``;
   * otherwise the turn reduces into the live-turn registry alone.
   */
  run(params: ChatInput, opts?: { sdkOwned?: boolean }): boolean {
    const cid = String(params?.conversation_id || "").trim();
    if (!cid) return false;
    const callbacks = this.options.callbacks || {};
    const sdkOwned = opts?.sdkOwned !== false;
    const { headers: _headers, ...request } = params;
    this.turns
      .run(request, {
        access: { headers: buildHeaders(params) },
        ...(sdkOwned ? { deliver: (evt: ChatOutput) => { callbacks.onUpdate?.(evt, new Headers()); } } : {}),
      })
      .catch((error: unknown) => {
        console.error("chat_stream_failed", error);
      })
      .finally(() => {
        if (sdkOwned) callbacks.onSuccess?.([], new Headers());
      });
    return true;
  }

  stop(conversationId: string): boolean {
    return this.turns.stop(conversationId);
  }

  follow(conversationId: string, taskId: string, headers: Record<string, string>, from?: ChatMessage): Promise<ChatStreamOutcome> {
    return this.turns.follow(conversationId, taskId, { access: { headers }, ...(from ? { from } : {}) });
  }

  deliver(params: ChatInput): Promise<DeliveredMessage> {
    const { headers: _headers, ...request } = params;
    return this.turns.deliver(request, { access: { headers: buildHeaders(params) } });
  }

  nextTaskId(conversationId: string): string {
    return this.turns.nextTaskId(conversationId);
  }

  abort(conversationId?: string): void {
    this.turns.abort(conversationId);
  }
}

/**
 * Ant Design X chat provider for the Motet AI backend.
 *
 * Delegates SSE folding to LiveTurnRegistry / reduceChatEvent and runs
 * one fetch per conversation.
 */
export class MotetChatProvider extends AbstractChatProvider<
  ChatMessage,
  ChatInput,
  ChatOutput
> {
  /** Conversation the user is looking at (may be a spawn child mid-parent-turn). */
  displayConversationKey = "";
  readonly liveTurns: LiveTurnRegistry;
  private readonly _multiplex: MultiplexChatRequest;
  private _debugStreamEnabled: boolean = false;
  private _debugTokenCount: number = 0;
  private _debugTotalChars: number = 0;
  private _debugStartMs: number | null = null;
  private _debugLastLogMs: number = 0;

  constructor() {
    const liveTurns = new LiveTurnRegistry();
    const multiplex = new MultiplexChatRequest(new ChatTurns({
      // Every turn brings its own headers (the signed-in person's, as the app has them then).
      access: { headers: {} },
      liveTurns,
      onReattach: (conversationId, info) => console.info("chat_stream_reattach", { conversation_id: conversationId, ...info }),
    }));
    super({
      request: multiplex as unknown as ConstructorParameters<
        typeof AbstractChatProvider<ChatMessage, ChatInput, ChatOutput>
      >[0]["request"],
    });
    this.liveTurns = liveTurns;
    this._multiplex = multiplex;

    try {
      if (typeof window !== "undefined") {
        this._debugStreamEnabled =
          window.localStorage?.getItem("chat_explorer_debug_stream") === "1";
      }
    } catch {
      this._debugStreamEnabled = false;
    }
  }

  transformParams(
    requestParams: Partial<ChatInput>,
    options: XRequestOptions<ChatInput, ChatOutput>,
  ): ChatInput {
    const baseParams = (options.params || {}) as Partial<ChatInput>;

    return {
      overrides: requestParams.overrides ?? baseParams.overrides,
      conversation_id:
        requestParams.conversation_id ?? baseParams.conversation_id,
      agent_id: requestParams.agent_id ?? baseParams.agent_id,
      surface_id: requestParams.surface_id ?? baseParams.surface_id,
      continue_after_budget:
        requestParams.continue_after_budget ?? baseParams.continue_after_budget,
      // The mentions belong to the message being sent, never to the next one.
      ...(requestParams.mentions?.length ? { mentions: requestParams.mentions } : {}),
      messages: requestParams.messages || baseParams.messages || [],
      headers: requestParams.headers ?? baseParams.headers,
    };
  }

  overlayFor(displayConversationId: string): ChatMessage | null {
    return this.liveTurns.overlayFor(displayConversationId);
  }

  overlayOwner(displayConversationId: string): string | null {
    return this.liveTurns.overlayOwner(displayConversationId);
  }

  isBusy(displayConversationId: string): boolean {
    return this.liveTurns.isBusy(displayConversationId);
  }

  isActive(conversationId: string): boolean {
    return this.liveTurns.isActive(conversationId);
  }

  subscribeLiveTurn(listener: () => void): () => void {
    return this.liveTurns.subscribe(listener);
  }

  clearLiveTurn(conversationId?: string): void {
    const id = String(conversationId || this.displayConversationKey || "").trim();
    if (id) this.liveTurns.clear(id);
  }

  abortConversation(conversationId: string): void {
    this._multiplex.abort(conversationId);
  }

  /**
   * Stop button: cancel the conversation's task on the server, mark the reply
   * stopped, and close its stream. False when no turn was streaming.
   */
  stopConversation(conversationId: string): boolean {
    return this._multiplex.stop(conversationId);
  }

  /**
   * Show a turn this page did not send, the task an approval resumed the
   * conversation's turn under, in the conversation's live slot (the thread
   * overlays it, as for ``startOwnerStream``), continuing ``from``, the reply
   * it paused in. ``lost`` when its stream could not be read: nothing was
   * shown for that, and the reply is in the conversation's history.
   */
  followTask(conversationId: string, taskId: string, headers: Record<string, string>, from?: ChatMessage): Promise<ChatStreamOutcome> {
    return this._multiplex.follow(conversationId, taskId, headers, from);
  }

  /** Send a message to a conversation whose turn is running: it joins the turn, or with ``if_running: "queue"`` waits. */
  deliver(params: ChatInput): Promise<DeliveredMessage> {
    return this._multiplex.deliver(params);
  }

  /** The turn that starts after the conversation's last one here ended, or "". */
  nextTaskId(conversationId: string): string {
    return this._multiplex.nextTaskId(conversationId);
  }

  /**
   * Start this conversation's SSE without writing into the visible useXChat
   * store. Used when the store still belongs to another chat.
   */
  startOwnerStream(params: Partial<ChatInput>): void {
    const transformed = this.transformParams(params, { params: {} } as XRequestOptions<ChatInput, ChatOutput>);
    const cid = String(transformed.conversation_id || "").trim();
    if (!cid) return;
    this.liveTurns.start(cid);
    this._multiplex.run(transformed, { sdkOwned: false });
  }

  transformLocalMessage(requestParams: Partial<ChatInput>): ChatMessage {
    const messages = requestParams.messages;
    const last = messages?.length ? messages[messages.length - 1] : undefined;
    const cid =
      String(requestParams.conversation_id || this.displayConversationKey || "").trim();
    if (cid) this.liveTurns.start(cid);
    return {
      role: "user",
      content: last?.content || "",
      status: "success",
      attachments: last?.attachments || undefined,
    };
  }

  transformMessage(
    info: TransformMessage<ChatMessage, ChatOutput>,
  ): ChatMessage {
    const { originMessage, chunk } = info;
    const cid = chatOutputConversationId(chunk);
    if (!cid) {
      const fallback = originMessage || { role: "assistant" as const, content: "" };
      if (!chunk) {
        return { ...fallback, status: fallback.status === "error" ? "error" : "success" };
      }
      return fallback;
    }
    const { message, agentKey } = this.liveTurns.applyChunk(cid, chunk, originMessage);

    if (this._debugStreamEnabled && chunk) {
      const event =
        typeof chunk.event === "string" ? chunk.event.trim() : chunk.event;

      if (event === "token") {
        const now =
          typeof performance !== "undefined" ? performance.now() : Date.now();
        if (this._debugStartMs == null) {
          this._debugStartMs = now;
          this._debugLastLogMs = now;
          this._debugTokenCount = 0;
          this._debugTotalChars = 0;
        }
        const tok =
          typeof chunk.data === "string"
            ? chunk.data
            : chunk.data?.t ?? "";
        this._debugTokenCount += 1;
        this._debugTotalChars += String(tok || "").length;

        const shouldLog =
          now - this._debugLastLogMs >= 250 ||
          this._debugTokenCount % 50 === 0;
        if (shouldLog) {
          this._debugLastLogMs = now;
          const elapsed =
            this._debugStartMs != null
              ? Math.round(now - this._debugStartMs)
              : 0;
          const preview = String(tok || "")
            .replace(/\n/g, "\\n")
            .slice(0, 60);
          // eslint-disable-next-line no-console
          console.log(
            `[chat-x stream] token#${this._debugTokenCount} (+${String(tok || "").length} chars, total≈${this._debugTotalChars} chars) at ${elapsed}ms` +
              (agentKey !== DEFAULT_STREAM_AGENT_KEY
                ? ` agent_id=${agentKey}`
                : "") +
              (cid ? ` conv=${cid}` : "") +
              `: "${preview}"`,
          );
        }
      } else if (event === "thinking") {
        const aid = agentKey;
        const len = String(
          message.meta?.agentStreams?.[aid]?.thinkingText || "",
        ).length;
        const isComplete = message.meta?.agentStreams?.[aid]?.thinkingComplete;
        // eslint-disable-next-line no-console
        console.log(
          `[chat-x stream] thinking agent_id=${aid} len=${len} complete=${isComplete}`,
        );
      } else if (
        event === "workflow_step" ||
        event === "reasoning_step" ||
        event === "conversation_analyzed"
      ) {
        // eslint-disable-next-line no-console
        console.log(`[chat-x stream] ${event} agent_id=${agentKey}`);
      } else if (event === "end") {
        const now =
          typeof performance !== "undefined" ? performance.now() : Date.now();
        const elapsed =
          this._debugStartMs != null
            ? Math.round(now - this._debugStartMs)
            : null;
        // eslint-disable-next-line no-console
        console.log(
          `[chat-x stream] end: tokens=${this._debugTokenCount}, totalChars≈${this._debugTotalChars}` +
            (elapsed != null ? `, elapsed=${elapsed}ms` : "") +
            (cid ? ` conv=${cid}` : ""),
        );
        this._debugStartMs = null;
        this._debugLastLogMs = 0;
        this._debugTokenCount = 0;
        this._debugTotalChars = 0;
      }
    }

    return message;
  }
}
