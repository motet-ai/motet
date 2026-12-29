/**
 * Motet - Ops Dashboard - Deploy result modal
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-30
 *
 * Description:
 *     What an install, version change, roll back or uninstall did, per
 *     tenant: the deploy's status, the version, the workers that acked,
 *     failed or are still pending, the deployer's note, and the job id.
 *     A withdrawal shows the reason, the tenants still running the version
 *     and those whose unused copy went, in place of the worker rows. A
 *     refused or failed call shows the API's message in place of a
 *     result, as written (a publish refused for a namespace another
 *     publisher owns, or for parts of two types, says so); a call that
 *     named no organization (a publish, a withdrawal) does not name one.
 */
import { Alert, Descriptions, Modal, Space, Tag, Typography } from "antd";
import type { DeployResult } from "../../api/deploy";
import { deployStatusTag, VersionLabel } from "./format";

const { Text } = Typography;

export interface ActionOutcome {
  action: string;
  bundleId: string;
  tenantId: string | null;
  result?: DeployResult;
  error?: string;
}

interface DeployResultModalProps {
  outcomes: ActionOutcome[] | null;
  onClose: () => void;
}

function workerTags(ids: string[] | undefined, color: string, empty: string) {
  if (!ids || ids.length === 0) return <Text type="secondary">{empty}</Text>;
  return (
    <Space wrap size={[4, 4]}>
      {ids.map((id) => (
        <Tag key={id} color={color} style={{ fontSize: 11 }}>
          {id}
        </Tag>
      ))}
    </Space>
  );
}

export function DeployResultModal({ outcomes, onClose }: DeployResultModalProps) {
  const first = outcomes?.[0];
  const title = first ? `${first.action}: ${first.bundleId}` : "Deploy result";
  return (
    <Modal open={!!outcomes} title={title} onCancel={onClose} onOk={onClose} cancelButtonProps={{ style: { display: "none" } }} okText="Close" width={720} destroyOnHidden>
      <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
        {(outcomes ?? []).map((outcome, index) => {
          const tenantLabel = outcome.tenantId ?? (outcome.result?.tenant_id || (outcome.result?.acked_workers === undefined ? "the platform" : "the caller's organization"));
          if (outcome.error || !outcome.result) {
            return (
              <Alert
                key={`${outcome.tenantId ?? "own"}-${index}`}
                type="error"
                showIcon
                title={outcome.tenantId ? `${outcome.action} for ${outcome.tenantId} was refused or failed` : `${outcome.action} was refused or failed`}
                description={<span style={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }}>{outcome.error ?? "No result"}</span>}
              />
            );
          }
          const r = outcome.result;
          const pending = r.pending_workers?.length ?? 0;
          const failed = r.failed_workers?.length ?? 0;
          const deploy = r.acked_workers !== undefined;
          return (
            <div key={`${outcome.tenantId ?? "own"}-${index}`}>
              <Descriptions size="small" column={1} bordered title={<span>Organization <Text code>{tenantLabel}</Text></span>}>
                <Descriptions.Item label="Status">
                  <Space size="small">
                    {deployStatusTag(r.status)}
                    {r.status === "no_change" ? <Text type="secondary">already at this version</Text> : null}
                  </Space>
                </Descriptions.Item>
                {r.bundle_version || r.manifest_version ? (
                  <Descriptions.Item label="Version">
                    <Space size="small">
                      <VersionLabel manifest={r.manifest_version} content={r.bundle_version} />
                      {r.publisher ? <Text type="secondary">from <Text code>{r.publisher}</Text></Text> : null}
                    </Space>
                  </Descriptions.Item>
                ) : null}
                {deploy ? (
                  <>
                    <Descriptions.Item label={`Acked (${r.acked_workers?.length ?? 0})`}>
                      {workerTags(r.acked_workers, "green", "no worker acked")}
                    </Descriptions.Item>
                    <Descriptions.Item label={`Failed (${failed})`}>{workerTags(r.failed_workers, "red", "none")}</Descriptions.Item>
                    <Descriptions.Item label={`Pending (${pending})`}>
                      {workerTags(r.pending_workers, "orange", "none")}
                      {pending ? (
                        <div>
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            A pending worker did not report in time; it converges on its own sync.
                          </Text>
                        </div>
                      ) : null}
                    </Descriptions.Item>
                  </>
                ) : (
                  <>
                    {r.reason ? (
                      <Descriptions.Item label="Reason">
                        <Text>{r.reason}</Text>
                      </Descriptions.Item>
                    ) : null}
                    <Descriptions.Item label={`Still running it (${r.running?.length ?? 0})`}>
                      {workerTags(r.running, "orange", "no organization runs it")}
                      {r.running?.length ? (
                        <div>
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            Their workers keep the version; each install is marked withdrawn until the organization changes it.
                          </Text>
                        </div>
                      ) : null}
                    </Descriptions.Item>
                    <Descriptions.Item label={`Unused copies removed (${r.copies_removed?.length ?? 0})`}>
                      {workerTags(r.copies_removed, "default", "none")}
                    </Descriptions.Item>
                    {r.copies_kept?.length ? (
                      <Descriptions.Item label={`Unused copies kept (${r.copies_kept.length})`}>
                        {workerTags(r.copies_kept, "orange", "none")}
                        <div>
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            Their data store did not wake. The version still cannot be installed.
                          </Text>
                        </div>
                      </Descriptions.Item>
                    ) : null}
                  </>
                )}
                {r.note ? (
                  <Descriptions.Item label="Note">
                    <Text>{r.note}</Text>
                  </Descriptions.Item>
                ) : null}
                <Descriptions.Item label="Job">
                  <Text code style={{ fontSize: 11 }}>
                    {r.deploy_job_id}
                  </Text>
                </Descriptions.Item>
              </Descriptions>
            </div>
          );
        })}
      </Space>
    </Modal>
  );
}
