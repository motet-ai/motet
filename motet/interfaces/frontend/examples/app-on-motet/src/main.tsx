/**
 * Motet sample app - entry
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * One provider for the page: how requests reach Motet (the API's address,
 * the organization, the person's token) and the turn runner the chat uses.
 */
import { StrictMode, useMemo, useState } from "react";
import { createRoot } from "react-dom/client";

import { bearerAccess } from "@motet/client";
import { MotetProvider } from "@motet/react";

import { App } from "./App.tsx";
import { tokenSource } from "./session.ts";

const API_URL = import.meta.env.VITE_MOTET_API_URL as string | undefined;
const ORGANIZATION = import.meta.env.VITE_MOTET_ORGANIZATION as string | undefined;

function Root() {
  // The sample's stand-in for a sign-in page: a name, kept for the tab.
  const [user, setUser] = useState(() => sessionStorage.getItem("sample_user") || "");
  const access = useMemo(
    () => (user && API_URL && ORGANIZATION
      ? bearerAccess({ baseUrl: API_URL, organization: ORGANIZATION, getToken: tokenSource(user) })
      : null),
    [user],
  );
  if (!API_URL || !ORGANIZATION) {
    return <p>Set VITE_MOTET_API_URL and VITE_MOTET_ORGANIZATION (see the README), then start the page again.</p>;
  }
  if (!access) {
    return (
      <form
        style={{ margin: 24, maxWidth: 360 }}
        onSubmit={(event) => {
          event.preventDefault();
          const name = String(new FormData(event.currentTarget).get("user") || "").trim();
          if (!name) return;
          sessionStorage.setItem("sample_user", name);
          setUser(name);
        }}
      >
        <input name="user" placeholder="Your name (letters and digits)" aria-label="Your name" autoFocus />
        <button type="submit">Sign in</button>
      </form>
    );
  }
  return (
    <MotetProvider access={access}>
      <App user={user} onSignOut={() => { sessionStorage.removeItem("sample_user"); setUser(""); }} />
    </MotetProvider>
  );
}

createRoot(document.getElementById("root")!).render(<StrictMode><Root /></StrictMode>);
