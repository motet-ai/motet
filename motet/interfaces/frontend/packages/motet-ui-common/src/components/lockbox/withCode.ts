/**
 * Motet UI Common - Lockbox Text With Code
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Draws a sentence whose program names are written between backquotes
 *     ("`gh` and `git` to github.com act as you") with those names as
 *     code. The runtime and the shared rules write such sentences once;
 *     the Workspace view's Credentials rows and the thread's lockbox card
 *     draw them with this.
 *
 * Usage:
 *     <Text type="secondary">{withCode(row.line)}</Text>
 *
 * Notes:
 *     - A sentence with no backquote is returned as its one part.
 */
import { createElement, type ReactNode } from "react";

/** The sentence's parts, each backquoted name as a ``<code>`` element. */
export function withCode(text: string): ReactNode[] {
  return text.split("`").map((part, i) => (i % 2 === 1 ? createElement("code", { key: i }, part) : part));
}
