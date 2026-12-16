/**
 * Motet - Chat Explorer - Rail Panel Hooks
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-16
 *
 * Description:
 *     What the right rail's panels share. ``usePolling`` loads a panel when
 *     it starts showing and again every few seconds while it shows; a page
 *     in a background tab sends nothing and loads again when it is back.
 *     ``usePanelAction`` runs one change at a time: it marks the row busy,
 *     clears the last result, says how the change went in the panel's
 *     notice, and reloads the panel after a success. A section of a panel
 *     takes the panel's ``act`` and ``busy`` (``PanelAct``), so the whole
 *     panel runs one change at a time.
 *
 * Dependencies:
 *     - React: useEffect / useState
 *     - @motet/client: chatTurnErrorFromUnknown
 *     - ../components/PanelNotice: the Notice it sets
 *     - ./visiblePolling: the interval that stops while the page is hidden
 *
 * Usage:
 *     usePolling(open && !!conversationId, load, 5000);
 *     const { busy, notice, setNotice, act } = usePanelAction(load);
 *     act(`s:${id}`, () => suspendSchedule(headers, id), "Paused.", "Could not pause the schedule");
 *
 * Notes:
 *     - ``load`` should be stable (useCallback): a new one restarts polling.
 */
import { useEffect, useState } from "react";
import { chatTurnErrorFromUnknown } from "@motet/client";
import type { Notice } from "../components/PanelNotice";
import { pollWhileVisible } from "./visiblePolling";

/** Calls ``load`` when ``active`` turns true and every ``ms`` while it stays true and the page shows. */
export function usePolling(active: boolean, load: () => unknown, ms: number): void {
  useEffect(() => {
    if (!active) return;
    return pollWhileVisible(load, ms);
  }, [active, load, ms]);
}

export function usePanelAction(reload: () => Promise<unknown>) {
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);

  /** Runs ``run`` with row ``key`` busy; ``done`` on success (then reloads), ``failed`` and the error otherwise. */
  const act = async (key: string, run: () => Promise<unknown>, done: string, failed: string) => {
    setBusy(key);
    setNotice(null);
    try {
      await run();
      setNotice({ kind: "success", text: done });
      await reload();
    } catch (e) {
      setNotice({ kind: "error", text: failed, error: chatTurnErrorFromUnknown(e) });
    } finally {
      setBusy(null);
    }
  };

  return { busy, notice, setNotice, act };
}

/** A panel's ``act``, for a section of the panel that runs its actions through it. */
export type PanelAct = ReturnType<typeof usePanelAction>["act"];
