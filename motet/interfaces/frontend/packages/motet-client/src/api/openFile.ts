/**
 * Motet Client - Open a file
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     Opens one of the person's files (or a project file) in a new browser
 *     tab: the tab opens on the click, the bytes are downloaded with the
 *     access's headers, and a PDF opens at the page asked for. Where new
 *     tabs are blocked outright (an embedded browser), the file downloads
 *     instead.
 *
 * Dependencies:
 *     - ./files: downloadFile (failures as MotetApiError)
 *     - Browser APIs: window.open, URL.createObjectURL
 *
 * Usage:
 *     await openFileInNewTab(access, fileDownloadPath("a1"), { file: "msa.pdf", page: 81 });
 *
 * Notes:
 *     - Call it from the click handler, before any other await, so the tab
 *       counts as opened by the person.
 *     - Throws when the download fails (the tab is closed first).
 *     - For a browser page only: it needs ``window`` and ``document``.
 */

import type { AccessSource } from "./access.ts";
import { downloadFile } from "./files.ts";

/** Where to open and how to name the file. */
export type OpenFileOptions = {
  /** The file's name, for the download fallback and to recognize a PDF. */
  file: string;
  /** Page to open a PDF at. */
  page?: number;
};

/** Open ``path`` (an API path that answers a file) in a new tab; a PDF at ``page``. */
export async function openFileInNewTab(access: AccessSource, path: string, options: OpenFileOptions): Promise<void> {
  const tab = window.open("", "_blank");
  try {
    const blob = await downloadFile(access, path);
    const objectUrl = URL.createObjectURL(blob);
    const isPdf = blob.type === "application/pdf" || options.file.toLowerCase().endsWith(".pdf");
    const target = isPdf && options.page ? `${objectUrl}#page=${options.page}` : objectUrl;
    if (tab) {
      tab.location.href = target;
    } else {
      const link = document.createElement("a");
      link.href = objectUrl;
      link.download = options.file;
      link.click();
    }
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000);
  } catch (error) {
    tab?.close();
    throw error;
  }
}
