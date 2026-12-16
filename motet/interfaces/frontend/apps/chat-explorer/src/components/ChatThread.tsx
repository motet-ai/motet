/**
 * Motet - Chat Explorer - Chat Thread
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-05
 *
 * Description:
 *     Scrollable chat transcript container that displays message bubbles.
 *
 *     Features:
 *     - Auto-scroll to bottom on new messages
 *     - Uses Ant Design X Bubble.List for message rendering
 *     - No frame of its own: the Conversation card around it is the only border
 *     - Smooth scroll behavior via CSS
 *     - Earlier turns: scrolling near the top asks for the page of turns
 *       before the oldest shown (onLoadOlder); a notice at the top says it
 *       is loading, or offers a retry when the read failed
 *
 * Dependencies:
 *     - @ant-design/x: Bubble component (Bubble.List)
 *     - React: useRef, useEffect for auto-scroll
 *
 * Usage:
 *     <ChatThread items={bubbleListItems} hasOlder={hasOlderHistory} loadingOlder={loadingOlderHistory}
 *                 olderError={olderHistoryError} onLoadOlder={loadOlderHistory} />
 *
 * Notes:
 *     - items come from useMotetChat's bubbleListItems
 *     - Auto-scroll triggers on every items change
 *     - Bubble.List's scroll box is column-reverse (newest at the bottom):
 *       its scrollTop is 0 at the bottom and negative above, so turns put
 *       before the thread keep the visible part where it was
 */
import { useRef, useEffect, useState, type UIEvent } from "react";
import { Bubble } from "@ant-design/x";
import type { ChatTurnError } from "@motet/client";

/** How near the top (px) the person scrolls before the earlier turns are read. */
export const LOAD_OLDER_WITHIN_PX = 400;

/**
 * Distance from the top of a scroll box, whichever way it scrolls: a
 * column-reverse box (Bubble.List with autoScroll) has scrollTop 0 at the
 * bottom and negative above.
 */
export function distanceFromTop(box: { scrollTop: number; scrollHeight: number; clientHeight: number },
                                reversed: boolean): number {
  return reversed ? box.scrollHeight - box.clientHeight + box.scrollTop : box.scrollTop;
}

/**
 * Props for the ChatThread component.
 */
interface ChatThreadProps {
  /** Array of Bubble.List items from useMotetChat */
  items: any[];
  /** Turns before the oldest shown remain to be read */
  hasOlder?: boolean;
  /** The page before the oldest shown is being read */
  loadingOlder?: boolean;
  /** The last read of the page before failed */
  olderError?: ChatTurnError | null;
  /** Read the page of turns before the oldest shown */
  onLoadOlder?: () => void;
}

/**
 * Scrollable chat message display component.
 * Automatically scrolls to bottom when new messages arrive.
 */
export function ChatThread({ items, hasOlder = false, loadingOlder = false, olderError = null,
                             onLoadOlder }: ChatThreadProps) {
  // Ref to the scrollable container for programmatic scrolling
  const chatThreadRef = useRef<HTMLDivElement>(null);
  const [nearTop, setNearTop] = useState(false);

  // Auto-scroll to bottom when items change (new message or streaming update)
  useEffect(() => {
    if (chatThreadRef.current) {
      chatThreadRef.current.scrollTop = chatThreadRef.current.scrollHeight;
    }
  }, [items]);

  const onScroll = (event: UIEvent<HTMLDivElement>) => {
    const box = event.currentTarget;
    const reversed = getComputedStyle(box).flexDirection === "column-reverse";
    const near = distanceFromTop(box, reversed) < LOAD_OLDER_WITHIN_PX;
    setNearTop(near);
    if (near && hasOlder && !loadingOlder && !olderError) onLoadOlder?.();
  };

  const showNotice = loadingOlder || (Boolean(olderError) && hasOlder) || (nearTop && hasOlder);

  return (
    <div className="chat-thread" ref={chatThreadRef}>
      {showNotice ? (
        <div className="chat-thread-older" role="status" aria-live="polite">
          {loadingOlder ? (
            "Loading earlier messages…"
          ) : olderError ? (
            <>
              Earlier messages could not be loaded.{" "}
              <button type="button" className="chat-thread-older-retry" onClick={() => onLoadOlder?.()}>
                Retry
              </button>
            </>
          ) : (
            <button type="button" className="chat-thread-older-retry" onClick={() => onLoadOlder?.()}>
              Show earlier messages
            </button>
          )}
        </div>
      ) : null}
      <Bubble.List
        items={items}
        onScroll={onScroll}
      />
    </div>
  );
}
