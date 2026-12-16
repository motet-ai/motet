/**
 * Motet - Ops Dashboard - Principal name
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-08
 *
 * Description:
 *     Shows a person where a record holds a principal id: the display name
 *     (else email, else a shortened id) from the ``principals`` map an API
 *     returned. Hovering shows the name, email and full id; the copy icon
 *     copies the id.
 *
 * Usage:
 *     <PrincipalName id={row.principal_id} labels={page.principals} />
 */
import { Space, Tooltip, Typography } from "antd";
import { principalText, type PrincipalLabels } from "../api/principals";

const { Text } = Typography;

interface PrincipalNameProps {
  id?: string | null;
  labels?: PrincipalLabels | null;
  fontSize?: number;
}

export function PrincipalName({ id, labels, fontSize }: PrincipalNameProps) {
  if (!id) {
    return <Text type="secondary" style={{ fontSize }}>—</Text>;
  }
  if (id === "anonymous") {
    return <Text type="secondary" style={{ fontSize }}>anonymous</Text>;
  }
  const label = labels?.[id];
  const known = Boolean(label?.display_name || label?.email);
  const tooltip = (
    <Space orientation="vertical" size={0}>
      {label?.display_name ? <span>{label.display_name}</span> : null}
      {label?.email ? <span>{label.email}</span> : null}
      <span style={{ fontFamily: "monospace", fontSize: 11 }}>{id}</span>
      {known ? null : <span style={{ fontSize: 11 }}>Not signed in since names were recorded</span>}
    </Space>
  );
  return (
    <Tooltip title={tooltip}>
      <Text
        code={!known}
        style={{ fontSize }}
        copyable={{ text: id, tooltips: ["Copy id", "Copied"] }}
      >
        {principalText(id, labels)}
      </Text>
    </Tooltip>
  );
}
