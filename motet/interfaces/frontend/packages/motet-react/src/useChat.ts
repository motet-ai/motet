/**
 * Motet React - Chat Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     One conversation for a chat component: its messages, the reply as it
 *     streams, whether a turn is running, and send, retry and stop. It is
 *     the client's ``ChatSession`` read through ``useSyncExternalStore``, so
 *     the component re-renders when what it shows changes and at no other
 *     time.
 *
 * Dependencies:
 *     - react: useSyncExternalStore, useMemo, useRef, useEffect
 *     - @motet/client: ChatSession
 *     - ./MotetProvider: the tree's turn runner
 *
 * Usage:
 *     const { messages, busy, send, stop, retry } = useChat({
 *       conversationId,
 *       agentId: "core.default",
 *       resume: true,                       // show the stored conversation when the component opens
 *     });
 *     messages.map((m) => <Bubble role={m.role} text={m.content} error={turnErrorOf(m)} />)
 *     <button onClick={() => send(draft)} disabled={busy}>Send</button>
 *
 * Notes:
 *     - ``agentId``, ``surfaceId``, ``overrides`` and ``context`` are read
 *       when a message is sent, so changing them does not restart anything
 *     - A new ``conversationId`` is a new, empty conversation
 */

import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";

import { ChatSession, type ChatInput, type ChatMessage, type ChatSessionState, type ChatTurnSettings } from "@motet/client";

import { useMotet } from "./MotetProvider.tsx";

export type UseChatOptions = {
  /** The conversation: yours to choose (a UUID is fine) and to keep, so the person can come back to it. */
  conversationId: string;
  /** The agent to talk to, by qualified id; the organization's default agent when not given. */
  agentId?: string;
  /** The surface the app talks on, when the organization limits agents by surface. */
  surfaceId?: string;
  /** Model choice and limits for the turns. */
  overrides?: ChatInput["overrides"];
  /** Per-turn options (``mode``, ``page_context``); a function is asked when a message is sent. */
  context?: Record<string, unknown> | (() => Record<string, unknown> | undefined);
  /** Read the stored conversation when the component opens. */
  resume?: boolean;
  /** Messages the view starts from, when the app has them already. */
  initialMessages?: ChatMessage[];
  /**
   * Send the messages so far with each new one: only for an agent whose turns do not read the stored
   * conversation. Read when the conversation opens.
   */
  sendTranscript?: boolean;
};

export type UseChatResult = ChatSessionState & {
  send: ChatSession["send"];
  retry: ChatSession["retry"];
  stop: ChatSession["stop"];
  /** Why the stored conversation could not be read (``resume``); null otherwise. */
  loadError: unknown;
};

function settingsOf(options: UseChatOptions): ChatTurnSettings {
  const context = typeof options.context === "function" ? options.context() : options.context;
  return {
    ...(options.agentId ? { agent_id: options.agentId } : {}),
    ...(options.surfaceId ? { surface_id: options.surfaceId } : {}),
    ...(options.overrides ? { overrides: options.overrides } : {}),
    ...(context ? { context } : {}),
  };
}

export function useChat(options: UseChatOptions): UseChatResult {
  const { turns } = useMotet();
  const latest = useRef(options);
  latest.current = options;
  const session = useMemo(
    () => new ChatSession({
      turns,
      conversationId: options.conversationId,
      request: () => settingsOf(latest.current),
      initialMessages: latest.current.initialMessages,
      sendTranscript: latest.current.sendTranscript,
    }),
    [turns, options.conversationId],
  );
  const state = useSyncExternalStore(session.subscribe, session.getState, session.getState);
  const [loadError, setLoadError] = useState<unknown>(null);
  useEffect(() => {
    setLoadError(null);
    if (!options.resume) return;
    let current = true;
    session.load().catch((error: unknown) => {
      if (current) setLoadError(error);
    });
    return () => {
      current = false;
    };
  }, [session, options.resume]);
  return useMemo(
    () => ({ ...state, send: session.send, retry: session.retry, stop: session.stop, loadError }),
    [state, session, loadError],
  );
}
