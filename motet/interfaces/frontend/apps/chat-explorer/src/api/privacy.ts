/**
 * Motet - Chat Explorer - Privacy Notice, asked once
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The privacy notice the Files and Memory panels show, asked once per
 *     project and kept for the session so the panels share one request. A
 *     failure is not kept: the next panel open asks again. The call itself is
 *     the client's ``getPrivacyNotice``.
 *
 * Dependencies:
 *     - @motet/client: getPrivacyNotice and the PrivacyNotice it answers
 *
 * Usage:
 *     const notice = await sessionPrivacyNotice(headers, projectId);
 *     notice.admin_access_text; // "Your organization's admins can …"
 *
 * Notes:
 *     - The answer is kept per project (a different project may have a
 *       different file-sharing setting) and per signed-in credential.
 */

import { getPrivacyNotice, type PrivacyNotice } from "@motet/client";

const notices = new Map<string, Promise<PrivacyNotice>>();

/** The notice for the project the headers name, asked once per project per session. */
export function sessionPrivacyNotice(headers: Record<string, string>, projectKey: string): Promise<PrivacyNotice> {
  // Keyed by the signed-in credential too, so another sign-in in this tab asks again.
  const cacheKey = `${projectKey}\n${headers.Authorization ?? headers.authorization ?? ""}`;
  const cached = notices.get(cacheKey);
  if (cached) return cached;
  const request = getPrivacyNotice({ headers });
  notices.set(cacheKey, request);
  request.catch(() => {
    if (notices.get(cacheKey) === request) notices.delete(cacheKey);
  });
  return request;
}
