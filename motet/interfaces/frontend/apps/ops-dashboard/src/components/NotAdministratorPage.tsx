/**
 * Motet - Ops Dashboard - Not an Administrator Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     What Manage shows a signed-in person without an administrator role
 *     (neither the platform role nor their organization's tenant-admin)
 *     and with no approver or reviewer grant:
 *     a plain statement that Manage is for administrators, who they are
 *     signed in as, a link to Chat Explorer and Sign out. Roles they hold
 *     that have no effect here are named with the reason.
 *
 * Dependencies:
 *     - antd: Result, Button
 *     - @motet/ui-common: formatSignedInAs, IgnoredRole
 *
 * Usage:
 *     <NotAdministratorPage displayName={name} organizationName={org}
 *       tenantId={tid} ignoredRoles={authority.ignoredRoles} onLogout={logout} />
 */
import { Button, Result, Space, Typography } from "antd";
import { formatSignedInAs, organizationBasePath, type IgnoredRole } from "@motet/ui-common";

const { Paragraph, Text } = Typography;

interface NotAdministratorPageProps {
  displayName: string | null;
  organizationName?: string | null;
  tenantId?: string | null;
  ignoredRoles: IgnoredRole[];
  onLogout: () => void;
}

export function NotAdministratorPage({
  displayName,
  organizationName,
  tenantId,
  ignoredRoles,
  onLogout,
}: NotAdministratorPageProps) {
  const reasons = ignoredRoles.map((item) => item.reason || item.role).filter(Boolean);
  return (
    <Result
      status="403"
      title="Manage is for administrators"
      subTitle={
        <Space orientation="vertical" size={4}>
          <Text type="secondary">{formatSignedInAs(displayName, organizationName, tenantId)}.</Text>
          <Text type="secondary">
            This account has no administrator role and does not approve requests or review agent actions. If
            you need to manage your organization, ask its administrator for access.
          </Text>
          {reasons.length > 0 ? (
            <Paragraph type="secondary" style={{ marginBottom: 0 }}>
              {reasons.join(" ")}
            </Paragraph>
          ) : null}
        </Space>
      }
      extra={
        <Space>
          <Button type="primary" href={organizationBasePath("/chat", tenantId || "")}>
            Open Chat Explorer
          </Button>
          <Button onClick={onLogout}>Sign out</Button>
        </Space>
      }
    />
  );
}
