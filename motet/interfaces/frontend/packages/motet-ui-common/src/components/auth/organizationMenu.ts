/**
 * Motet - Motet UI Common - Organization Menu
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     The account menu's "Switch organization" entry for a person in more
 *     than one organization. ``useOwnOrganizations`` reads their
 *     organizations (GET /api/v1/identity/organizations, which needs no
 *     organization header); ``organizationMenuItems`` builds the submenu,
 *     the tab's organization shown as current. Choosing another reloads the
 *     tab in it (``switchOrganization``); nothing signs in again.
 *
 * Dependencies:
 *     - React: useEffect / useState for the organization list
 *     - antd: MenuProps item types
 *     - hooks/tabOrganization: switchOrganization
 *
 * Usage:
 *     const organizations = useOwnOrganizations(auth.jwt);
 *     const items = [...organizationMenuItems(organizations, userTenantId), ...otherItems];
 *
 * Notes:
 *     - One organization (or none listed) adds no entry.
 *     - The list is read once per signed-in person, not on every token refresh.
 */

import { useEffect, useState } from "react";
import type { MenuProps } from "antd";
import { jwtSubject } from "../../hooks/conversationAuth";
import { jwtMemberships, switchOrganization } from "../../hooks/tabOrganization";

export type OwnOrganization = { id: string; name?: string | null };

type MenuItems = NonNullable<MenuProps["items"]>;

/** The organizations the signed-in person belongs to; [] until read, or without a JWT. */
export function useOwnOrganizations(jwt: string | null | undefined): OwnOrganization[] {
  const [organizations, setOrganizations] = useState<OwnOrganization[]>([]);
  const token = (jwt || "").trim();
  // Refreshes keep the person and memberships, so they do not re-read the list.
  const who = token ? `${jwtSubject(token) || ""}|${jwtMemberships(token).join(",")}` : "";
  useEffect(() => {
    if (!who) {
      setOrganizations([]);
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const res = await fetch("/api/v1/identity/organizations", { headers: { Authorization: `Bearer ${token}` } });
        if (!res.ok) return;
        const body = (await res.json()) as { organizations?: OwnOrganization[] };
        if (!cancelled) setOrganizations((body.organizations || []).filter((o) => o && o.id));
      } catch (err) {
        console.warn("[auth] could not read your organizations", err);
      }
    })();
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [who]);
  return organizations;
}

/** How an organization reads in the menu: its name, else its id. */
export function organizationChoiceLabel(org: OwnOrganization): string {
  return (org.name || "").trim() || org.id;
}

/** "Switch organization" and a divider, or [] with fewer than two organizations. */
export function organizationMenuItems(
  organizations: OwnOrganization[],
  current: string | null | undefined,
  onSwitch: (org: string) => void = switchOrganization,
): MenuItems {
  if (organizations.length < 2) return [];
  const here = (current || "").trim().toLowerCase();
  return [
    {
      key: "switch-organization",
      label: "Switch organization",
      children: organizations.map((org) => ({
        key: `organization:${org.id}`,
        label: org.id === here ? `${organizationChoiceLabel(org)} (current)` : organizationChoiceLabel(org),
        title: org.id,
        disabled: org.id === here,
        // A narrow window opens the submenu in little room; keep each name on one line.
        style: { whiteSpace: "nowrap" as const },
        onClick: () => onSwitch(org.id),
      })),
    },
    { type: "divider" as const },
  ];
}
