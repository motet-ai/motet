/**
 * Motet - Chat Explorer - Preview launch
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     A preview's address sends a browser with no preview cookie here
 *     (``/chat-explorer/?open_preview=<id>&path=<page>``). Once the person
 *     is signed in, this asks the API for a one-time link to that preview
 *     and replaces the page with it, so the preview opens on its own
 *     origin with a cookie of its own. From the preview's asleep page
 *     (``wake=1``) it first wakes the preview's workspace and waits until
 *     the relay reaches it again. The API answers only the
 *     conversation's owner; anyone else sees why it did not open.
 *
 * Dependencies:
 *     - @motet/client: previewLaunch, openPreview, wakePreview
 *     - @motet/ui-common: error normalization
 *
 * Usage:
 *     const launch = usePreviewLaunch(authenticated, memoryHeaders);
 *     launch.state === "waking" | "opening" | "failed" | "idle"
 *
 * Notes:
 *     - The launch parameters are taken out of the address first, so a
 *       reload does not open the preview again.
 */
import { useEffect, useRef, useState } from "react";
import { chatTurnErrorFromUnknown, type ChatTurnError, openPreview, previewLaunch, wakePreview } from "@motet/client";

export type PreviewLaunchState = {
  state: "idle" | "waking" | "opening" | "failed";
  error: ChatTurnError | null;
};

export function usePreviewLaunch(authenticated: boolean, headers: Record<string, string>): PreviewLaunchState {
  const [launch] = useState(() => previewLaunch(window.location.search));
  const [status, setStatus] = useState<PreviewLaunchState>({
    state: launch ? (launch.wake ? "waking" : "opening") : "idle",
    error: null,
  });
  const started = useRef(false);

  useEffect(() => {
    if (!launch) return;
    const url = new URL(window.location.href);
    for (const name of ["open_preview", "path", "wake"]) url.searchParams.delete(name);
    window.history.replaceState(null, "", url.pathname + url.search + url.hash);
  }, [launch]);

  useEffect(() => {
    if (!launch || !authenticated || started.current) return;
    started.current = true;
    const open = async () => {
      if (launch.wake) {
        await wakePreview({ headers }, launch.previewId);
        setStatus({ state: "opening", error: null });
      }
      const { url } = await openPreview({ headers }, launch.previewId, launch.path);
      window.location.replace(url);
    };
    open().catch((e) => setStatus({ state: "failed", error: chatTurnErrorFromUnknown(e) }));
  }, [launch, authenticated, headers]);

  return status;
}
