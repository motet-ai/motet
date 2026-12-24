/**
 * Motet - Chat Explorer - Message Queue Hook
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-21
 *
 * Description:
 *     The messages the person queued in the open conversation: what waits,
 *     why the queue is held when it is, and changing or deleting one. The
 *     list comes with each read of the conversation (``show``); it is read
 *     again after a change, and every few seconds while messages wait for a
 *     turn this page does not show, so a queue that moves on elsewhere
 *     (another tab, a turn the page did not follow) is seen here.
 *
 * Dependencies:
 *     - @motet/client: the queue routes
 *     - ./visiblePolling: reads only while the page shows
 *
 * Usage:
 *     const queue = useMessageQueue({ headers, conversationId, busy, onMovedOn: reloadHistory });
 *     queue.show(conversationId, detail.queue);
 *     <QueuedMessages queue={queue.queue} onEdit={queue.edit} ... />
 *
 * Notes:
 *     - A change to a message whose turn has already started fails with
 *       ``not_queued``; the list is read again and the error goes to the caller
 */
import { useCallback, useEffect, useRef, useState } from "react";
import {
  deleteQueuedMessage, editQueuedMessage, getConversationQueue, type ConversationQueue,
} from "@motet/client";

import { pollWhileVisible } from "./visiblePolling";

const NOTHING: ConversationQueue = { held: null, messages: [] };
/** Often enough to show the hold a stop puts on the queue, which comes once the turn's last call has ended. */
const POLL_MS = 2000;

export function useMessageQueue({ headers, conversationId, busy, onMovedOn }: {
  headers: () => Record<string, string>;
  conversationId: string;
  /** A turn of the conversation is shown here as it runs. */
  busy: boolean;
  /** A queued message's turn started without this page: its rows are in the history. */
  onMovedOn: () => void;
}) {
  const [shown, setShown] = useState<{ key: string; queue: ConversationQueue }>({ key: "", queue: NOTHING });
  const latest = useRef({ headers, onMovedOn, conversationId, shown });
  latest.current = { headers, onMovedOn, conversationId, shown };

  const show = useCallback((key: string, queue: ConversationQueue | undefined) => {
    if (latest.current.conversationId === key) setShown({ key, queue: queue ?? NOTHING });
  }, []);

  const refresh = useCallback(async (): Promise<ConversationQueue | null> => {
    const key = latest.current.conversationId;
    if (!key) return null;
    try {
      const queue = await getConversationQueue({ headers: latest.current.headers() }, key);
      show(key, queue);
      return queue;
    } catch (error) {
      console.warn("message_queue_read_failed", key, error);
      return null;
    }
  }, [show]);

  const change = useCallback(async (send: (key: string) => Promise<ConversationQueue>) => {
    const key = latest.current.conversationId;
    try {
      show(key, await send(key));
    } catch (error) {
      void refresh();
      throw error;
    }
  }, [show, refresh]);

  const edit = useCallback((messageId: string, text: string) =>
    change((key) => editQueuedMessage({ headers: latest.current.headers() }, key, messageId, text)), [change]);
  const remove = useCallback((messageId: string) =>
    change((key) => deleteQueuedMessage({ headers: latest.current.headers() }, key, messageId)), [change]);

  const queue = shown.key === conversationId ? shown.queue : NOTHING;
  const waitsElsewhere = queue.messages.length > 0 && !queue.held && !busy;
  useEffect(() => {
    if (!waitsElsewhere) return;
    return pollWhileVisible(() => {
      const before = latest.current.shown;
      void refresh().then((now) => {
        if (now && before.key === latest.current.conversationId && now.messages.length < before.queue.messages.length) {
          latest.current.onMovedOn();
        }
      });
    }, POLL_MS);
  }, [waitsElsewhere, conversationId, refresh]);

  return { queue, show, refresh, edit, remove };
}
