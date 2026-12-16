/**
 * Motet - Chat Explorer - Polling While the Page Shows
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-16
 *
 * Description:
 *     Runs a load now and every few seconds, but only while the page is
 *     showing. A tab in the background, a minimized window or a locked
 *     screen sends nothing; the load runs again at once when the page
 *     shows again, and the interval restarts from there.
 *
 * Dependencies:
 *     - The browser's page visibility (``document.visibilityState`` and its
 *       ``visibilitychange`` event), passed in so a test can stand in for it
 *
 * Usage:
 *     const stop = pollWhileVisible(load, 5000);
 *     ...
 *     stop();
 *
 * Notes:
 *     - Without a ``document`` (a test, a server render) the page counts as
 *       showing.
 */

/** The part of ``document`` the polling reads. */
export interface PageVisibility {
  visibilityState: string;
  addEventListener(type: "visibilitychange", listener: () => void): void;
  removeEventListener(type: "visibilitychange", listener: () => void): void;
}

/** Calls ``load`` now and every ``ms`` while the page shows; the returned function stops it. */
export function pollWhileVisible(
  load: () => unknown,
  ms: number,
  page: PageVisibility | undefined = typeof document === "undefined" ? undefined : document,
): () => void {
  let timer: ReturnType<typeof setInterval> | null = null;
  const showing = () => !page || page.visibilityState !== "hidden";
  const pause = () => {
    if (timer !== null) clearInterval(timer);
    timer = null;
  };
  const run = () => {
    pause();
    if (!showing()) return;
    void load();
    timer = setInterval(() => void load(), ms);
  };
  run();
  page?.addEventListener("visibilitychange", run);
  return () => {
    pause();
    page?.removeEventListener("visibilitychange", run);
  };
}
