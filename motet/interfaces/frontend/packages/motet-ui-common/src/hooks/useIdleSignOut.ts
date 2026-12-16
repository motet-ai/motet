/**
 * Motet - Motet UI Common - Idle Sign-Out Hooks
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     ``useActivityStamp`` stamps a signed-in person's input for every
 *     Motet tab in the browser (``useAuth`` runs it, so every app does).
 *     ``useIdleSignOut`` is for an app that signs an idle person out: it
 *     watches that input, hands back the seconds left once the warning
 *     shows, and calls ``onIdle`` when the time is up.
 *
 * Dependencies:
 *     - React: useEffect, useRef, useState
 *     - utils/idleWatch: IdleWatch, recordActivity
 *
 * Usage:
 *     const { secondsLeft, stay } = useIdleSignOut({
 *       enabled: isAuthenticated, idleMs: 15 * 60_000, warnMs: 60_000, onIdle: signOutIdle,
 *     });
 *     <Modal open={secondsLeft !== null} onOk={stay} ... />
 *
 * Notes:
 *     Input is a key press, a pointer press, a wheel turn or a touch.
 *     Moving the pointer is not: a mouse nudged by the desk would keep an
 *     unattended session open. Showing the tab again is not input either.
 */
import { useEffect, useRef, useState } from "react";
import { IdleWatch, recordActivity } from "../utils/idleWatch";

/** The DOM events that count as a person's input. */
export const ACTIVITY_EVENTS = ["keydown", "pointerdown", "wheel", "touchstart"] as const;

function listen(handler: () => void): () => void {
  ACTIVITY_EVENTS.forEach((name) => window.addEventListener(name, handler, { passive: true, capture: true }));
  return () => ACTIVITY_EVENTS.forEach((name) => window.removeEventListener(name, handler, { capture: true }));
}

/** Stamp this person's input for every Motet tab while ``enabled``. */
export function useActivityStamp(enabled: boolean): void {
  useEffect(() => {
    if (!enabled) return;
    recordActivity();
    return listen(() => recordActivity());
  }, [enabled]);
}

export interface UseIdleSignOutOptions {
  /** Watch only while someone is signed in. */
  enabled: boolean;
  /** Time without input after which ``onIdle`` runs. */
  idleMs: number;
  /** How long before that the warning shows. */
  warnMs: number;
  /** Sign the person out. */
  onIdle: () => void;
}

/** ``secondsLeft`` is null until the warning shows; ``stay`` counts as input. */
export function useIdleSignOut({ enabled, idleMs, warnMs, onIdle }: UseIdleSignOutOptions): {
  secondsLeft: number | null;
  stay: () => void;
} {
  const [secondsLeft, setSecondsLeft] = useState<number | null>(null);
  const onIdleRef = useRef(onIdle);
  onIdleRef.current = onIdle;
  const watchRef = useRef<IdleWatch | null>(null);

  useEffect(() => {
    if (!enabled) {
      setSecondsLeft(null);
      return;
    }
    const watch = new IdleWatch({
      idleMs,
      warnMs,
      onWarn: setSecondsLeft,
      onActive: () => setSecondsLeft(null),
      onIdle: () => {
        setSecondsLeft(null);
        onIdleRef.current();
      },
    });
    watchRef.current = watch;
    watch.start();
    const unlisten = listen(() => watch.activity());
    return () => {
      unlisten();
      watch.stop();
      watchRef.current = null;
    };
  }, [enabled, idleMs, warnMs]);

  return { secondsLeft, stay: () => watchRef.current?.activity() };
}
