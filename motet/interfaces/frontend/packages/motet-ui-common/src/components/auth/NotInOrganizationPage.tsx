/**
 * Motet - Motet UI Common - Not In Organization Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     What an app does with the organization its address names once the
 *     person is signed in. ``usePathOrganization`` compares the address
 *     with the token's memberships: an address that names no organization
 *     is replaced by the address of the one the tab works in (the query
 *     and hash are kept), and an address that names an organization the
 *     person is not in is reported, so the app renders
 *     ``NotInOrganizationPage`` in place of its shell. The page names the
 *     organization and links to each one the person belongs to.
 *
 * Dependencies:
 *     - ../../hooks/tabOrganization: resolvePathOrganization, organizationUrl
 *     - antd: Result, Button, Space
 *
 * Usage:
 *     const where = usePathOrganization(auth.jwt);
 *     if (where?.status === "not_member") {
 *       return <NotInOrganizationPage named={where.named} memberships={where.memberships} />;
 *     }
 *
 * Notes:
 *     - The page is a courtesy. The API refuses the header of an
 *       organization the verified token does not list
 *       (``organization_not_member``).
 *     - A token with no membership claim is left where it is (``unlisted``).
 */
import React, { useEffect, useMemo } from "react";
import { Button, Result, Space } from "antd";
import { organizationUrl, resolvePathOrganization } from "../../hooks/tabOrganization";
import type { PathOrganization } from "../../hooks/tabOrganization";

/** Where this page's address stands for ``jwt`` (null while signed out). Sends a bare address to its organization. */
export function usePathOrganization(jwt: string | null | undefined): PathOrganization | null {
  const where = useMemo(() => (jwt ? resolvePathOrganization(jwt) : null), [jwt]);
  useEffect(() => {
    if (where?.status === "missing" && where.organization) {
      window.location.replace(organizationUrl(where.organization, undefined, undefined, true));
    }
  }, [where]);
  return where;
}

export interface NotInOrganizationPageProps {
  /** The organization the address names. */
  named: string;
  /** The organizations the person belongs to. */
  memberships: string[];
  /** The address of the app in one of them (default: ``organizationUrl``, start page). */
  hrefFor?: (org: string) => string;
}

/** "You are not in <organization>", with a link to each organization the person is in. */
export const NotInOrganizationPage: React.FC<NotInOrganizationPageProps> = ({ named, memberships, hrefFor }) => {
  const href = hrefFor || ((org: string) => organizationUrl(org, undefined, undefined, false));
  return (
    <Result
      status="403"
      title={`You are not in the organization "${named}"`}
      subTitle={
        memberships.length
          ? "This address belongs to an organization your sign-in does not list. Open one of yours:"
          : "This address belongs to an organization your sign-in does not list."
      }
      extra={
        <Space wrap>
          {memberships.map((org, index) => (
            <Button key={org} type={index === 0 ? "primary" : "default"} href={href(org)}>
              {org}
            </Button>
          ))}
        </Space>
      }
    />
  );
};
