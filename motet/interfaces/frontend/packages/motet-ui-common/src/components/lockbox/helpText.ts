/**
 * Motet UI Common - Lockbox Help Text
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Splits a service's help text (how to make a token) into plain text
 *     and its https links, so the token field can show the links as links.
 *
 * Usage:
 *     linkParts("Create one at https://github.com/settings/tokens (classic).")
 *     // [{ text: "Create one at " }, { text: "https://github.com/settings/tokens", href: "https://..." }, { text: " (classic)." }]
 *
 * Notes:
 *     - Only ``https://`` addresses become links. Punctuation that ends a
 *       sentence or closes a bracket stays outside the link.
 */
export type HelpPart = { text: string; href?: string };

const LINK = /https:\/\/[^\s<>"']+/g;
const TRAILING = /[.,;:!?)\]]+$/;

export function linkParts(help: string): HelpPart[] {
  const parts: HelpPart[] = [];
  let last = 0;
  for (const match of help.matchAll(LINK)) {
    const start = match.index ?? 0;
    const address = match[0].replace(TRAILING, "");
    if (start > last) parts.push({ text: help.slice(last, start) });
    parts.push({ text: address, href: address });
    last = start + address.length;
  }
  if (last < help.length) parts.push({ text: help.slice(last) });
  return parts;
}
