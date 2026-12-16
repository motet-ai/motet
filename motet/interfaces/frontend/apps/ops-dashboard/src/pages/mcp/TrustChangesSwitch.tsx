/**
 * Motet - Ops Dashboard - Trust an MCP Server to Change Its Tools
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-17
 *
 * Description:
 *     The switch in a server's review (``GalleryDrawer``, ``TenantServerDrawer``)
 *     that says whether the organization trusts the server to change its
 *     tools while it runs, with one sentence saying what that means. Off
 *     holds the server to the review; on offers what the running server
 *     lists without one.
 *
 * Usage:
 *     <TrustChangesSwitch value={trust} onChange={setTrust} perPerson={visibility === "user"} />
 *
 * Notes:
 *     - The wording is ``tenantServerRules.trustChangesWarning``: for a
 *       server with one instance per person, what is offered is each
 *       person's own server's list. The layout is ``SettingSwitch``.
 */
import { trustChangesWarning } from "../../api/tenantServerRules";
import { SettingSwitch } from "./SettingSwitch";

interface Props {
  value: boolean;
  onChange: (value: boolean) => void;
  /** True when the server runs one instance per person. */
  perPerson: boolean;
}

export function TrustChangesSwitch({ value, onChange, perPerson }: Props) {
  return (
    <SettingSwitch label="Trust this server to change its tools" value={value} onChange={onChange}
      sentence={trustChangesWarning(value, perPerson)} tone={value ? "warning" : "secondary"} />
  );
}
