/**
 * Motet Client - Privacy Notice API Client
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     Who can see the signed-in person's data in their organization and
 *     project (GET /api/v1/privacy/notice): whether the organization's
 *     admins may open their files and read their memories (inside a case or
 *     with a reason, each time recorded) or not at all, who may share a
 *     file with the project, and the organization's tool policy there. The
 *     response carries the sentences to show: show them as given.
 *
 * Dependencies:
 *     - ./access: AccessSource and the one request sender (failures as MotetApiError)
 *
 * Usage:
 *     import { getPrivacyNotice } from "@motet/client";
 *
 *     const notice = await getPrivacyNotice(access);
 *     notice.admin_access_text; // "Your organization's admins can …"
 *
 * Notes:
 *     - The notice is the project's the access names: another project may
 *       have another file-sharing setting.
 */

import { apiJson, type AccessSource } from "./access.ts";

/** One part of the notice as a short label, with the sentence it stands for. */
export type NoticeTag = {
  /** file_sharing, admin_access, tools_off, approval, record, review, checks or provider_tools. */
  key: string;
  label: string;
  text: string;
};

/** The API's ``PrivacyNotice``. */
export type PrivacyNotice = {
  tenant_id: string;
  project_id: string;
  /** with_reason or off. */
  admin_data_access: string;
  /** members, admins or off. */
  file_sharing: string;
  /** What the person is told about admins and their data. */
  admin_access_text: string;
  /** What the person is told about their files. */
  file_sharing_text: string;
  /** The organization's tool policy here (tools turned off, tools needing approval); null when nothing is restricted. */
  oversight_text?: string | null;
  /** Every part as a short label with its sentence: file sharing, admin access, then the oversight that applies. */
  tags?: NoticeTag[];
};

/** The notice for the organization and project the access names. */
export function getPrivacyNotice(access: AccessSource): Promise<PrivacyNotice> {
  return apiJson<PrivacyNotice>(access, "/api/v1/privacy/notice");
}
