/**
 * Motet - Ops Dashboard - Main Entry Point
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     Browser entry for the ops dashboard. Installs the app's auth session
 *     (every API request refreshes an expired token once and sends the
 *     person to sign in when it cannot), then mounts React Query, the
 *     router (basename /manage/<organization>), and the App shell.
 *
 * Notes:
 *     Query defaults keep the previous result visible when a query key
 *     changes (for example after identity applies tenant/project scope) so
 *     tables do not flash empty. A query is retried once, never after a 4xx
 *     (``isClientError``): a refusal or a missing resource stays the same.
 */
import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { keepPreviousData, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  enterOrganizationFromUrl,
  installAuthSession,
  organizationBasePath,
  preferredSsoAccessToken,
  readSsoTokens,
  SSO_TOKEN_PREFIX,
} from "@motet/ui-common";
import App from "./App";
import { isClientError } from "./api/http";
import "./App.css";

// The address names this tab's organization (/manage/<organization>/...), before the first request goes out.
// Every route and link below is relative to that organization's base path.
const APP_BASE = "/manage";
const organization = enterOrganizationFromUrl(APP_BASE, preferredSsoAccessToken(readSsoTokens(SSO_TOKEN_PREFIX)));
installAuthSession({ tokenStoragePrefix: SSO_TOKEN_PREFIX });

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 30000, // 30 seconds
      retry: (failureCount, error) => failureCount < 1 && !isClientError(error),
      placeholderData: keepPreviousData,
    },
  },
});

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter basename={organizationBasePath(APP_BASE, organization)} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <App />
      </BrowserRouter>
    </QueryClientProvider>
  </React.StrictMode>
);
