/**
 * Motet - Chat Explorer - Main Entry
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     Browser entrypoint that mounts the Chat Explorer React app. Installs
 *     the app's auth session first, so every API request, from the first
 *     render on, refreshes an expired token once and sends the person to
 *     sign in when it cannot.
 *
 * Dependencies:
 *     - React / ReactDOM: application bootstrap
 *     - @motet/ui-common: installAuthSession (the token path for fetch)
 *
 * Usage:
 *     Loaded by Vite as the app entry.
 */
import ReactDOM from "react-dom/client";
import {
  enterOrganizationFromUrl,
  installAuthSession,
  preferredSsoAccessToken,
  readSsoTokens,
  SSO_TOKEN_PREFIX,
} from "@motet/ui-common";
import App from "./App";
import "./App.css";

// The address names this tab's organization (/chat/<organization>), before the first request goes out.
// Switching organizations opens the other one's start page: a conversation belongs to one organization.
enterOrganizationFromUrl("/chat", preferredSsoAccessToken(readSsoTokens(SSO_TOKEN_PREFIX)), { keepPageOnSwitch: false });
installAuthSession({ tokenStoragePrefix: SSO_TOKEN_PREFIX });

ReactDOM.createRoot(document.getElementById("root") as HTMLElement).render(
  <App />
);

