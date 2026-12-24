/**
 * Motet React - Provider
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Gives the hooks below it how requests reach the Motet API and one turn
 *     runner for the whole tree, so a reply keeps streaming while the
 *     component that started it is away and several conversations stream at
 *     once.
 *
 * Dependencies:
 *     - react: context
 *     - @motet/client: ChatTurns and the access
 *
 * Usage:
 *     const access = useMemo(
 *       () => bearerAccess({ baseUrl, organization: "acme", getToken: () => session.idToken() }), [session]);
 *     <MotetProvider access={access}><Chat /></MotetProvider>
 *
 *     const { access, turns } = useMotet();   // in a component below it
 *
 * Notes:
 *     - Keep ``access`` the same object between renders (``useMemo``): a new
 *       one makes a new turn runner, and running replies stay with the old
 *     - An access that is a function is asked before each request, so the
 *       person's renewed token is used without a new provider
 */

import { createContext, useContext, useMemo, type ReactNode } from "react";

import { ChatTurns, type AccessSource } from "@motet/client";

export type MotetContextValue = {
  /** How requests reach the API: pass it to any ``@motet/client`` call. */
  access: AccessSource;
  /** The tree's turn runner and its live-turn registry. */
  turns: ChatTurns;
};

const MotetContext = createContext<MotetContextValue | null>(null);

export type MotetProviderProps = {
  access: AccessSource;
  /** A turn runner the app made itself (its own registry or reattach logging); one is made when not given. */
  turns?: ChatTurns;
  children?: ReactNode;
};

export function MotetProvider({ access, turns, children }: MotetProviderProps) {
  const value = useMemo(() => ({ access, turns: turns ?? new ChatTurns({ access }) }), [access, turns]);
  return <MotetContext.Provider value={value}>{children}</MotetContext.Provider>;
}

/** The nearest ``MotetProvider``'s value, or null: for a hook that can be given an access instead. */
export function useOptionalMotet(): MotetContextValue | null {
  return useContext(MotetContext);
}

/** The access and the turn runner of the nearest ``MotetProvider``. */
export function useMotet(): MotetContextValue {
  const value = useContext(MotetContext);
  if (!value) throw new Error("useMotet needs a <MotetProvider> above it");
  return value;
}
