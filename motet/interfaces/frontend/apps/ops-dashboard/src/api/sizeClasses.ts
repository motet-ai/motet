/**
 * Motet - Ops Dashboard - Seat size classes
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     The platform's seat size classes as Manage reads them: each class's
 *     memory, the memory formatter every seat screen uses, the smallest
 *     class a package, MCP server or workspace seat runs in, the classes an
 *     organization's own MCP server may run in, and those of them its plan
 *     allows (``offeredMcpClasses``).
 *
 * Usage:
 *     CLASS_MIB.large          // 2048
 *     fmtMiB(7424)             // "7.25 GiB"
 *     MCP_SIZE_CLASSES         // ["small", "medium", "large"]
 *     offeredMcpClasses(["small", "medium"], "large")   // ["small", "medium", "large"]
 *
 * Notes:
 *     - Run: npx tsx --test src/api/seatBudget.test.ts (fmtMiB),
 *       src/api/bundleRules.test.ts (what a class commits) and
 *       src/api/tenantServerRules.test.ts (offeredMcpClasses).
 *     - The tenant-servers and gallery listings send the classes the
 *       organization's plan allows (``size_classes``); MCP_SIZE_CLASSES,
 *       the classes the API takes, stands in when a listing sends none. A
 *       package's classes come from its seats view.
 */

/** A size class's memory in MiB (the platform's classes, the Valkey's included). */
export const CLASS_MIB: Record<string, number> = { xsmall: 256, small: 512, medium: 1024, large: 2048, xlarge: 3072 };

/** The smallest class a package, MCP server or workspace seat runs in. */
export const SMALLEST_SEAT_CLASS = "small";

/** The classes an organization's own MCP server's seat may run in, smallest first. */
export const MCP_SIZE_CLASSES = ["small", "medium", "large"] as const;
export type McpSizeClass = (typeof MCP_SIZE_CLASSES)[number];

/**
 * The MCP classes a seat picker offers: those the listing sent (``size_classes``, the plan's), else every MCP
 * class; ``keep`` (the class a server already runs in, which a lowered plan does not take away) is kept in.
 */
export function offeredMcpClasses(offered?: readonly string[] | null, keep?: string | null): McpSizeClass[] {
  if (!offered) return [...MCP_SIZE_CLASSES];
  return MCP_SIZE_CLASSES.filter((c) => offered.includes(c) || c === keep);
}

/** Memory as a person reads it: "512 MiB", "2 GiB", "7.25 GiB"; "—" when unknown. */
export function fmtMiB(mib: number | null | undefined): string {
  if (mib == null) return "—";
  if (mib < 1024) return `${mib} MiB`;
  return `${Number((mib / 1024).toFixed(2))} GiB`;
}
