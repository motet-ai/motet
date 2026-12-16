/**
 * Motet - Ops Dashboard - Withdraw a package version
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-10
 *
 * Description:
 *     The platform admin's confirmation for withdrawing one publisher's
 *     package version (POST /api/v1/deploy/{bundle}/withdraw): the version
 *     leaves the publisher's registry and the listing and is not published
 *     or installed again; tenants that run it keep running with their
 *     install marked withdrawn. A reason is required, since it is recorded
 *     with the withdrawal and shown on every running install.
 */
import { Alert, Input, Modal, Space, Typography } from "antd";
import { useState } from "react";
import type { PackageRow, PackageVersion } from "../../api/deploy";
import { VersionLabel } from "./format";

const { Text } = Typography;

export interface WithdrawTarget {
  pkg: PackageRow;
  version: PackageVersion;
}

interface WithdrawModalProps {
  target: WithdrawTarget | null;
  busy: boolean;
  onCancel: () => void;
  onConfirm: (target: WithdrawTarget, reason: string) => void;
}

export function WithdrawModal({ target, busy, onCancel, onConfirm }: WithdrawModalProps) {
  const [reason, setReason] = useState("");
  const trimmed = reason.trim();
  const close = () => {
    setReason("");
    onCancel();
  };
  return (
    <Modal
      open={!!target}
      title={target ? `Withdraw ${target.pkg.bundle_id} from ${target.pkg.publisher}` : ""}
      onCancel={close}
      onOk={() => {
        if (target && trimmed) {
          setReason("");
          onConfirm(target, trimmed);
        }
      }}
      okText="Withdraw"
      okButtonProps={{ danger: true, disabled: !trimmed }}
      confirmLoading={busy}
      width={560}
      destroyOnHidden
    >
      {target ? (
        <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
          <Text>
            Version <VersionLabel manifest={target.version.manifest_version} content={target.version.bundle_version} /> of{" "}
            <Text code>{target.pkg.bundle_id}</Text> leaves <Text code>{target.pkg.publisher}</Text>&apos;s registry and the package
            listing, and is not published or installed again.
          </Text>
          <div>
            <Text strong style={{ display: "block", marginBottom: 4 }}>
              Reason
            </Text>
            <Input.TextArea
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              placeholder="e.g. GHSA-xxxx in a pinned package"
              autoSize={{ minRows: 2, maxRows: 4 }}
            />
            <Text type="secondary" style={{ fontSize: 12 }}>
              Recorded with the withdrawal and shown on every install that runs the version.
            </Text>
          </div>
          <Alert
            type="warning"
            showIcon
            title="Organizations running it keep running it"
            description="No worker is told. Each running install is marked withdrawn with this reason until its organization changes version or rolls back. An organization that held a copy without running it loses the copy."
          />
        </Space>
      ) : null}
    </Modal>
  );
}
