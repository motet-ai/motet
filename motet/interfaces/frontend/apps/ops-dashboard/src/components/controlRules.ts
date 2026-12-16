/**
 * Motet - Ops Dashboard - Page Control Rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-15
 *
 * Description:
 *     Which controls inside a page the reader can use, kept apart from
 *     React so they are unit-tested. A page marks a tab, column or form
 *     section ``platformOnly`` where it is the platform role's, and
 *     ``forReader`` keeps it only for that role, so a page offers nothing
 *     the API would refuse: Bundles' Image stacks and Hot Load, Models'
 *     Model Profile, MCP servers' seats and restart / disable / enable,
 *     and a schedule's worker targeting.
 *
 * Dependencies:
 *     - @motet/ui-common: Authority (type-only)
 *
 * Usage:
 *     <Tabs items={forReader([{ key: "list", ... }, { key: "hot", platformOnly: true, ... }], authority)} />
 *
 * Notes:
 *     - The server decides; these rules only hide what it would refuse.
 */
import type { Authority } from "@motet/ui-common";

export interface PlatformOnly {
  /** Shown to the platform role only. */
  platformOnly?: boolean;
}

/** ``items`` the reader may use, in order, without the ``platformOnly`` mark. */
export function forReader<T extends PlatformOnly>(
  items: readonly T[],
  reader: Pick<Authority, "platformAdmin">,
): Omit<T, "platformOnly">[] {
  return items
    .filter((item) => reader.platformAdmin || !item.platformOnly)
    .map(({ platformOnly: _mark, ...item }) => item);
}

