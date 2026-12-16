/**
 * Motet UI Common - Records changed hooks
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     React side of the records feed. The shell renders
 *     ``RecordsFeedProvider`` once (one connection per tab); a page calls
 *     ``useRecordsChanged`` with the records it shows and a refetch, and
 *     the hook calls it when a change names them (throttled, not while the
 *     tab is hidden, and once on every reconnect or resync). The hook
 *     returns ``live``: true while the feed is connected, so the page polls
 *     slowly (``RECORDS_FALLBACK_MS``) then and at its own pace otherwise.
 *
 * Dependencies:
 *     - react: context, effects
 *     - utils/recordsFeed: RecordsFeed, RecordsWatcher
 *
 * Usage:
 *     <RecordsFeedProvider headers={getAuthHeaders} identity={authIdentityKey(auth)} tenantId={scope.tenantId}>
 *       <App />
 *     </RecordsFeedProvider>
 *
 *     const { live } = useRecordsChanged(["runs"], () => void query.refetch());
 *     useQuery({ ..., refetchInterval: live ? RECORDS_FALLBACK_MS : 10_000 });
 *
 * Notes:
 *     - The provider reconnects when ``identity`` or ``tenantId`` change,
 *       not when the token is refreshed (``headers`` is read at each
 *       connect).
 *     - Without a provider, or with ``enabled`` false, ``live`` is false
 *       and the page keeps its own poll.
 */
import { createContext, createElement, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { RecordsFeed, RecordsWatcher, type FollowedTasks } from "../utils/recordsFeed";

const RecordsFeedContext = createContext<RecordsFeed | null>(null);

export interface RecordsFeedProviderProps {
  /** Headers for each connect. */
  headers: () => Record<string, string>;
  /** Who is signed in: the feed reconnects when it changes; empty means signed out (no feed). */
  identity: string;
  /** The organization the pages show; omitted, the caller's own. */
  tenantId?: string | null;
  enabled?: boolean;
  children?: ReactNode;
}

export function RecordsFeedProvider({ headers, identity, tenantId, enabled = true, children }: RecordsFeedProviderProps) {
  const [feed, setFeed] = useState<RecordsFeed | null>(null);
  const headersRef = useRef(headers);
  headersRef.current = headers;

  useEffect(() => {
    if (!enabled || !identity) {
      setFeed(null);
      return;
    }
    const next = new RecordsFeed({ headers: () => headersRef.current(), tenantId });
    next.start();
    setFeed(next);
    return () => next.stop();
  }, [enabled, identity, tenantId]);

  return createElement(RecordsFeedContext.Provider, { value: feed }, children);
}

export interface UseRecordsChangedOptions {
  /** A page following a task (or several): runs changes concern it only when they name one. */
  taskId?: FollowedTasks;
  /** False pauses the hook (``live`` is false). */
  enabled?: boolean;
}

/** Call ``onChange`` when one of ``records`` changes; ``live`` while the feed is connected. */
export function useRecordsChanged(
  records: readonly string[],
  onChange: () => void,
  { taskId = null, enabled = true }: UseRecordsChangedOptions = {},
): { live: boolean } {
  const feed = useContext(RecordsFeedContext);
  const [live, setLive] = useState(false);
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;
  const recordsKey = [...records].sort().join(",");
  // A stable key for the followed tasks: null follows every task, [] none.
  const tasksKey = taskId === null || taskId === undefined ? null : JSON.stringify(typeof taskId === "string" ? [taskId] : [...taskId].sort());

  useEffect(() => {
    if (!feed || !enabled) {
      setLive(false);
      return;
    }
    const watcher = new RecordsWatcher({
      records: recordsKey.split(",").filter(Boolean),
      taskId: tasksKey === null ? null : (JSON.parse(tasksKey) as string[]),
      onChange: () => onChangeRef.current(),
    });
    const offChange = feed.subscribe((change) => watcher.offer(change));
    const offLive = feed.onLive(setLive);
    setLive(feed.live);
    const onVisible = () => {
      if (document.visibilityState === "visible") watcher.shown();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      offChange();
      offLive();
      watcher.dispose();
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [feed, enabled, recordsKey, tasksKey]);

  return { live: live && enabled && feed !== null };
}
