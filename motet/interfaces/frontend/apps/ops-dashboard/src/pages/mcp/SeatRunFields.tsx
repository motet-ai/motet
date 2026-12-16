/**
 * Motet - Ops Dashboard - How a Server Runs in Its Seat
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-09
 *
 * Description:
 *     The fields an image or package server shares in the add drawer
 *     (``TenantServerDrawer``): its arguments, one per line; its plain
 *     environment, NAME=value per line; and the size class of the seat it
 *     runs in.
 *
 * Usage:
 *     <SeatRunFields form={form} sizeClasses={server.size_classes} keep={server.image?.size_class}
 *       onChange={(patch) => setForm({ ...form, ...patch })} />
 *
 * Notes:
 *     - The classes offered are the ones the listing sent (the organization's plan's), with the class
 *       the server already runs in kept; every MCP class when it sent none (``offeredMcpClasses``).
 */
import { Input, Select, Space, Typography } from "antd";
import type { ImageForm } from "../../api/tenantServerRules";
import { offeredMcpClasses } from "../../api/sizeClasses";

const { Text } = Typography;

type Fields = Pick<ImageForm, "argsText" | "envText" | "sizeClass">;

interface Props {
  form: Fields;
  onChange: (patch: Partial<Fields>) => void;
  /** The classes the organization's plan allows (the listing's ``size_classes``); every MCP class when absent. */
  sizeClasses?: readonly string[] | null;
  /** The class the server already runs in, offered even when the plan's largest is now below it. */
  keep?: string | null;
}

export function SeatRunFields({ form, onChange, sizeClasses, keep }: Props) {
  return (
    <>
      <Text type="secondary">Its arguments, one per line</Text>
      <Input.TextArea rows={2} value={form.argsText} onChange={(e) => onChange({ argsText: e.target.value })} />
      <Text type="secondary">Plain environment values, NAME=value per line (a secret is its key, next)</Text>
      <Input.TextArea rows={2} value={form.envText} onChange={(e) => onChange({ envText: e.target.value })} />
      <Space>
        <Text>Seat</Text>
        <Select size="small" style={{ width: 120 }} value={form.sizeClass} onChange={(sizeClass) => onChange({ sizeClass })}
          options={offeredMcpClasses(sizeClasses, keep).map((c) => ({ value: c, label: c }))} />
      </Space>
    </>
  );
}
