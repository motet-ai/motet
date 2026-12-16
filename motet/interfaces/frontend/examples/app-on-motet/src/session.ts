/**
 * Motet sample app - the signed-in person's token
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * The page's side of the app's own sign-in: it asks the app's backend for the
 * person's token and keeps it until a minute before it expires. `getToken` is
 * what `bearerAccess` asks before each request to Motet, so a long chat never
 * sends an expired token.
 */

type Session = { token: string; expires_at: number };

function signIn(user: string): Promise<Session> {
  return fetch("/session", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user }),
  }).then((response) => {
    if (!response.ok) throw new Error("The app's backend did not sign in this person");
    return response.json() as Promise<Session>;
  });
}

export function tokenSource(user: string): () => Promise<string> {
  let session: Promise<Session> | null = null;
  return async () => {
    const asked = session;
    const held = asked ? await asked.catch(() => null) : null;
    // Another request may have renewed it while this one waited.
    if ((!held || Date.now() / 1000 > held.expires_at - 60) && session === asked) session = signIn(user);
    return (await session!).token;
  };
}
