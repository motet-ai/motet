/**
 * Motet - Ops Dashboard - Admin access to people's data
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-29
 *
 * Description:
 *     The card on Manage › Privacy that shows the organization's admin
 *     data access (inside a case or with a reason, or off) in one line, and
 *     changes it: the dialog lists what each mode means for admins and
 *     members, asks for a reason (5 to 500 characters) and says that the change is
 *     recorded in Audit and that members are told (PUT
 *     /api/v1/tenants/{id}/admin-data-access). The API writes the Audit row
 *     first; when it cannot (503), nothing changes and the dialog shows the
 *     message.
 *
 * Dependencies:
 *     - @tanstack/react-query: the change
 *     - ../api/tenants: setAdminDataAccess, TenantInfo
 *     - ../api/adminAccessRules: the setting's labels, explanations and change warning
 *
 * Usage:
 *     <AdminDataAccessCard organization={tenant} scopeForLinks={{ tenantId, projectId: null }}
 *                          onChanged={(updated) => refresh(updated)} />
 *
 * Notes:
 *     - Turning it back to inside a case or with a reason is the change
 *       the dialog warns about most (danger button): the protection is that
 *       the change, and every case and read after it, are recorded and
 *       members are told.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import { Alert, Button, Card, Input, Modal, Radio, Space, Tag, Typography } from "antd";
import { LockOutlined } from "@ant-design/icons";
import { useMutation } from "@tanstack/react-query";
import { message } from "../antdApp";
import type { Scope } from "../hooks/useScope";
import { scopedPath } from "../api/scope";
import { setAdminDataAccess, type TenantInfo } from "../api/tenants";
import {
  ACCESS_REASON_MAX,
  ACCESS_REASON_MIN,
  ADMIN_DATA_ACCESS_MODES,
  adminDataAccessLabel,
  adminDataAccessText,
  parseAdminDataAccess,
  reasonValid,
  settingChangeWarning,
  type AdminDataAccess,
} from "../api/adminAccessRules";

const { Paragraph, Text } = Typography;

interface AdminDataAccessCardProps {
  organization: TenantInfo;
  scopeForLinks: Scope;
  onChanged: (updated: TenantInfo) => void;
}

/** The organization's admin data access: the current mode, what each mode means, and the change dialog. */
export function AdminDataAccessCard({ organization, scopeForLinks, onChanged }: AdminDataAccessCardProps) {
  const current = parseAdminDataAccess(organization.admin_data_access);
  const [changing, setChanging] = useState(false);
  const [next, setNext] = useState<AdminDataAccess>(current === "off" ? "with_reason" : "off");
  const [reason, setReason] = useState("");

  const change = useMutation({
    mutationFn: () => setAdminDataAccess(organization.id, next, reason),
    onSuccess: (updated) => {
      message.success(`Admin access to people's data: ${adminDataAccessLabel(updated.admin_data_access)}`);
      setChanging(false);
      setReason("");
      onChanged(updated);
    },
  });

  const openDialog = () => {
    setNext(current === "off" ? "with_reason" : "off");
    setReason("");
    change.reset();
    setChanging(true);
  };

  return (
    <Card
      size="small"
      title={
        <Space>
          <LockOutlined />
          <span>Admin access to people's data</span>
          <Tag color={current === "off" ? "green" : "orange"}>{adminDataAccessLabel(current)}</Tag>
        </Space>
      }
      extra={
        <Space size={16}>
          <Link to={scopedPath("/activity/audit", scopeForLinks, { view: "access" })}>Who read what</Link>
          <Button onClick={openDialog}>Change…</Button>
        </Space>
      }
    >
      <Text>{adminDataAccessText(current).summary}</Text>
      <Modal
        open={changing}
        title="Change admin access to people's data"
        okText="Change and record"
        okButtonProps={{
          danger: next === "with_reason",
          disabled: next === current || !reasonValid(reason),
          loading: change.isPending,
        }}
        onOk={() => change.mutate()}
        onCancel={() => setChanging(false)}
        destroyOnHidden
      >
        <Space orientation="vertical" size={12} style={{ width: "100%" }}>
          <Radio.Group value={next} onChange={(e) => setNext(e.target.value)}>
            <Space orientation="vertical" size={12}>
              {ADMIN_DATA_ACCESS_MODES.map((mode) => {
                const text = adminDataAccessText(mode);
                return (
                  <Radio key={mode} value={mode}>
                    <Text strong>{text.label}</Text>
                    {mode === current ? " (current)" : mode === "with_reason" ? " (the default)" : ""}
                    <Paragraph type="secondary" style={{ marginBottom: 0 }}>
                      {text.admins} {text.members}
                    </Paragraph>
                  </Radio>
                );
              })}
            </Space>
          </Radio.Group>
          {next !== current ? (
            <Alert type={next === "off" ? "info" : "warning"} showIcon title={settingChangeWarning(current, next)} />
          ) : (
            <Text type="secondary">Choose the other mode to change it.</Text>
          )}
          <div>
            <Text strong>Reason</Text>
            <Input.TextArea
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              placeholder="For example: works council agreement of October 2026"
              maxLength={ACCESS_REASON_MAX}
              showCount
              autoSize={{ minRows: 2, maxRows: 5 }}
              style={{ marginBottom: 20 }}
            />
            {reason && !reasonValid(reason) ? (
              <Text type="secondary" style={{ fontSize: 12 }}>
                At least {ACCESS_REASON_MIN} characters.
              </Text>
            ) : null}
          </div>
          {change.isError ? (
            <Alert type="error" showIcon title="Nothing changed" description={(change.error as Error).message} />
          ) : null}
        </Space>
      </Modal>
    </Card>
  );
}
