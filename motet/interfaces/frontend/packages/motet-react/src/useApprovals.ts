/**
 * Motet React - Approvals Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     What waits for the person's approval in one conversation, for a
 *     component to draw: each request, what they are asked to allow, and
 *     ``decide``. It is the client's ``ApprovalWatcher`` read through
 *     ``useSyncExternalStore``; after a decision it has the chat show the
 *     resumed turn (``follow``) or read the conversation again (``reload``).
 *
 * Dependencies:
 *     - react: useSyncExternalStore, useMemo, useRef, useEffect, useCallback
 *     - @motet/client: ApprovalWatcher
 *     - ./MotetProvider: the tree's access, when none is given
 *
 * Usage:
 *     const chat = useChat({ conversationId, resume: true });
 *     const { approvals, decide } = useApprovals({
 *       conversationId, busy: chat.busy, turnKey: chat.messages.length,
 *       follow: chat.followResumed, reload: () => void chat.load(),
 *     });
 *     approvals.map(({ approval, decision }) => <p>{approvalLine(approval)}</p>)
 *     <button onClick={() => void decide(approval.approval_id, "approve")}>Approve</button>
 *
 * Notes:
 *     - A new ``conversationId`` starts over; none means nothing is looked for
 *     - ``access``, ``follow`` and ``reload`` are read when used, so a new
 *       function each render restarts nothing
 */

import { useCallback, useEffect, useMemo, useRef, useSyncExternalStore } from "react";

import { ApprovalWatcher, resolveAccess, type AccessSource, type ApprovalWatcherState } from "@motet/client";

import { useOptionalMotet } from "./MotetProvider.tsx";

export type UseApprovalsOptions = {
  conversationId: string | null | undefined;
  /** Whether the conversation's turn is running: a turn that ends is looked at. */
  busy?: boolean;
  /** A number that changes when the chat does, such as its count of messages. */
  turnKey?: number;
  /** Show a resumed turn as it runs (``useChat``'s ``followResumed``). */
  follow?: (taskId: string) => Promise<boolean>;
  /** Read the conversation again (``useChat``'s ``load``), for a turn that is not followed. */
  reload?: () => void;
  /** A records feed is connected and calls ``refresh``, so the timers can be slow. */
  live?: boolean;
  /** How requests reach the API; the provider's when not given. */
  access?: AccessSource;
};

export type UseApprovalsResult = ApprovalWatcherState & {
  decide: ApprovalWatcher["decide"];
  refresh: () => void;
};

const NOTHING: ApprovalWatcherState = { approvals: [], awaitedTasks: [] };
const nothing = () => NOTHING;
const never = () => () => {};

export function useApprovals(options: UseApprovalsOptions): UseApprovalsResult {
  const provided = useOptionalMotet();
  const latest = useRef(options);
  latest.current = options;
  const providedRef = useRef(provided);
  providedRef.current = provided;
  const conversationId = String(options.conversationId || "").trim();

  const watcher = useMemo(() => {
    if (!conversationId) return null;
    const access = () => {
      const source = latest.current.access ?? providedRef.current?.access;
      if (!source) throw new Error("useApprovals needs an access or a <MotetProvider> above it");
      return resolveAccess(source);
    };
    return new ApprovalWatcher({
      access,
      conversationId,
      turnKey: latest.current.turnKey,
      follow: latest.current.follow
        ? (taskId) => latest.current.follow?.(taskId) ?? Promise.resolve(false)
        : undefined,
      reload: () => latest.current.reload?.(),
    });
  }, [conversationId]);

  const state = useSyncExternalStore(
    watcher?.subscribe ?? never, watcher?.getState ?? nothing, watcher?.getState ?? nothing);
  useEffect(() => watcher?.setLive(Boolean(options.live)), [watcher, options.live]);
  useEffect(() => watcher?.setBusy(Boolean(options.busy)), [watcher, options.busy]);
  useEffect(() => watcher?.setTurnKey(options.turnKey ?? 0), [watcher, options.turnKey]);

  const decide = useCallback<ApprovalWatcher["decide"]>(
    (...args) => watcher?.decide(...args) ?? Promise.resolve(false), [watcher]);
  const refresh = useCallback(() => watcher?.refresh(), [watcher]);
  return useMemo(() => ({ ...state, decide, refresh }), [state, decide, refresh]);
}
