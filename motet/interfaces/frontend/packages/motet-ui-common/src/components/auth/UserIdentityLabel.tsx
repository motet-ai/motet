/**
 * Motet - Motet UI Common - User Identity Label
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Header control text: display name plus muted organization (or tenant
 *     id) so two same-named logins stay distinguishable.
 *
 * Dependencies:
 *     - Ant Design Typography
 *     - identityDisplay: name / organization formatting
 *
 * Usage:
 *     <Button type="text" icon={<UserOutlined />}>
 *       <UserIdentityLabel displayName={name} organizationName={org} tenantId={tid} />
 *     </Button>
 */
import { Typography } from "antd";
import { formatUserIdentity } from "./identityDisplay";

export interface UserIdentityLabelProps {
  displayName?: string | null;
  organizationName?: string | null;
  tenantId?: string | null;
}

export function UserIdentityLabel({
  displayName,
  organizationName,
  tenantId,
}: UserIdentityLabelProps) {
  const { name, organization } = formatUserIdentity(displayName, organizationName, tenantId);
  return (
    <span className="motet-user-identity">
      <span>{name}</span>
      {organization ? (
        <Typography.Text type="secondary" style={{ marginLeft: 8, fontWeight: 400 }}>
          · {organization}
        </Typography.Text>
      ) : null}
    </span>
  );
}
