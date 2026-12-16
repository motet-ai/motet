/**
 * Motet - Chat Explorer - Keep running ended notice
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The chat's one line when one of its workspaces stopped being kept
 *     running, for the person's return: "Your job finished at 3:12 PM.",
 *     "Keep running ended at 6:00 PM (the time you chose); the job pauses
 *     once your organization is idle." It sits above the composer, beside
 *     the approval notice, one quiet line per workspace, and the person
 *     closes it.
 *
 * Dependencies:
 *     - Ant Design: Alert
 *     - @motet/client: conversationKeepAwake
 *     - ../api/workspaces: endedLine, endedKey
 *
 * Usage:
 *     <KeepAwakeEndedNotice headers={memoryHeaders} conversationId={conversationId} turnKey={messages.length} />
 *
 * Notes:
 *     - It reads ``GET /api/v1/workspaces/conversations/{id}/keep-awake``
 *       (``ended``) when the chat opens, after each turn, and when the tab
 *       is shown again. The platform keeps an ending a week, or until the
 *       workspace is kept running again.
 *     - A closed line is remembered in this browser (``endedKey``), so it
 *       does not come back on the next open; a read that fails shows
 *       nothing.
 */
import { useEffect, useRef, useState } from "react";
import { Alert } from "antd";
import { conversationKeepAwake, type KeepAwakeEnded } from "@motet/client";
import { endedKey, endedLine } from "../api/workspaces";

export interface KeepAwakeEndedNoticeProps {
  headers: Record<string, string>;
  conversationId: string | null | undefined;
  /** Changes when a turn ends: look again. */
  turnKey: number;
}

function dismissed(ended: KeepAwakeEnded): boolean {
  try {
    return window.localStorage.getItem(endedKey(ended)) !== null;
  } catch {
    return false;  // no storage (a private window): the line shows until the page goes
  }
}

function remember(ended: KeepAwakeEnded): void {
  try {
    window.localStorage.setItem(endedKey(ended), "1");
  } catch {
    // no storage: closed for this page only
  }
}

/** The lines themselves: one closable Alert per ending, latest first. */
export function EndedLines({ ended, onDismiss, now }: {
  ended: KeepAwakeEnded[];
  onDismiss: (ended: KeepAwakeEnded) => void;
  now?: Date;
}) {
  if (ended.length === 0) return null;
  return (
    <div aria-live="polite" style={{ margin: "0 auto 8px", maxWidth: 820, width: "100%" }}>
      {ended.map((e) => (
        <Alert key={endedKey(e)} type="info" showIcon closable title={endedLine(e, now)}
               onClose={() => onDismiss(e)} style={{ marginBottom: 6 }} />
      ))}
    </div>
  );
}

export function KeepAwakeEndedNotice({ headers, conversationId, turnKey }: KeepAwakeEndedNoticeProps) {
  const [ended, setEnded] = useState<KeepAwakeEnded[]>([]);
  const [shownKey, setShownKey] = useState(0);
  const headersRef = useRef(headers);
  headersRef.current = headers;

  useEffect(() => {
    const onShown = () => {
      if (document.visibilityState === "visible") setShownKey((k) => k + 1);
    };
    document.addEventListener("visibilitychange", onShown);
    return () => document.removeEventListener("visibilitychange", onShown);
  }, []);

  useEffect(() => {
    setEnded([]);
    if (!conversationId) return;
    let cancelled = false;
    conversationKeepAwake({ headers: headersRef.current }, conversationId)
      .then((status) => { if (!cancelled) setEnded((status.ended || []).filter((e) => !dismissed(e))); })
      .catch(() => { if (!cancelled) setEnded([]); });  // the line is a convenience; the Workspace view has the state
    return () => { cancelled = true; };
  }, [conversationId, turnKey, shownKey]);

  return (
    <EndedLines ended={ended} onDismiss={(e) => {
      remember(e);
      setEnded((current) => current.filter((c) => endedKey(c) !== endedKey(e)));
    }} />
  );
}
