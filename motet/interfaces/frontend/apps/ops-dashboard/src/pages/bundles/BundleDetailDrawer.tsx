/**
 * Motet - Ops Dashboard - Bundle detail drawer
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     One bundle as a tenant sees it: its type (tools, skills, mcp or app)
 *     and namespace, its install (version, follow, the last deploy's
 *     status, who published it and whether that is the organization's own,
 *     the platform's or a third party's, whether it is the platform's
 *     shared install; a version its publisher withdrew is called out with
 *     the reason from the history and what to do), "What it reaches" in
 *     labeled lines (``ReachSections``: Network, People's accounts with
 *     each service's level and the publisher's reason, Workspace, then
 *     everything else its manifest reaches under Also), the secrets its manifest declares (set or not, when, the last
 *     four characters, with set, replace and clear; never the value), its
 *     seats' size class and count with what they commit (./SeatsSection.tsx), the
 *     install's one state (installed, starting, failed to start with the
 *     reason), the live workers' reports for it when the API gives them (a
 *     platform admin: worker id, the version each holds, loaded / failed,
 *     the error of a failed load) and its history (installs, upgrades, roll backs and
 *     uninstalls, newest first; "By" names the person from the history's
 *     ``principals``, and shows the id where the directory knows none).
 *
 *     Data: GET /api/v1/deploy/{bundle}/status?tenant_id= (404 when the
 *     tenant does not run the bundle; the drawer says so and still shows
 *     the history), GET /api/v1/deploy/{bundle}/history?tenant_id= and,
 *     for a bundle that declares secrets, /api/v1/bundles/{bundle}/secrets,
 *     and GET/PUT /api/v1/deploy/{bundle}/seats?tenant_id= for its seats.
 *     The type and namespace come from the install's catalog, else from
 *     the package listing's row the drawer was opened from (``listed``)
 *     when the tenant runs that publisher's bundle or runs none.
 */
import { Alert, Button, Descriptions, Drawer, Space, Table, Tag, Tooltip, Typography } from "antd";
import { InfoCircleOutlined, ReloadOutlined } from "@ant-design/icons";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { ColumnsType } from "antd/es/table";
import {
  DeployApiError,
  fetchBundleHistory,
  fetchBundleStatus,
  historyQueryKey,
  statusQueryKey,
  type BundleStatus,
  type HistoryEntry,
  type WorkerBundleState,
} from "../../api/deploy";
import {
  bundleStateTag,
  bundleTypeTag,
  deployStatusTag,
  followTag,
  formatUnix,
  loadStatusTag,
  publisherTag,
  shortVersion,
  VersionLabel,
} from "./format";
import { ReachSections } from "./reach";
import { PrincipalName } from "../../components/PrincipalName";
import { SecretsSection } from "./SecretsSection";
import { SeatsSection } from "./SeatsSection";

const { Text } = Typography;

interface BundleDetailDrawerProps {
  bundleId: string | null;
  tenantId: string | null;
  /** The type, namespace and publisher the package listing shows for the version the tenant runs (or the newest). */
  listed?: { type?: string; namespace?: string; publisher?: string } | null;
  onClose: () => void;
}

interface WorkerRow extends WorkerBundleState {
  worker_id: string;
}

const EVENT_COLORS: Record<string, string> = {
  install: "green",
  upgrade: "blue",
  rollback: "orange",
  uninstall: "red",
  withdrawn: "volcano",
};

async function loadStatus(bundleId: string, tenantId: string | null): Promise<BundleStatus | null> {
  try {
    return await fetchBundleStatus(bundleId, tenantId);
  } catch (e) {
    if (e instanceof DeployApiError && e.status === 404) return null;
    throw e;
  }
}

export function BundleDetailDrawer({ bundleId, tenantId, listed, onClose }: BundleDetailDrawerProps) {
  const queryClient = useQueryClient();
  const open = !!bundleId;
  const id = bundleId ?? "";

  const statusQuery = useQuery({
    queryKey: statusQueryKey(id, tenantId),
    queryFn: () => loadStatus(id, tenantId),
    enabled: open,
    refetchInterval: open ? 5000 : false,
    retry: false,
  });
  const historyQuery = useQuery({
    queryKey: historyQueryKey(id, tenantId),
    queryFn: () => fetchBundleHistory(id, tenantId),
    enabled: open,
    retry: false,
  });

  const status = statusQuery.data ?? null;
  const workers: WorkerRow[] = Object.entries(status?.worker_state ?? {})
    .map(([worker_id, state]) => ({ worker_id, ...state }))
    .sort((a, b) => a.worker_id.localeCompare(b.worker_id));
  const history: HistoryEntry[] = [...(historyQuery.data?.history ?? [])].sort((a, b) => (b.at ?? 0) - (a.at ?? 0));
  // The publisher withdrew the version the tenant runs: the newest withdrawn entry for that version says why.
  const withdrawal = status?.status === "withdrawn"
    ? history.find((h) => h.event === "withdrawn" && (!h.bundle_version || h.bundle_version === status.bundle_version)) ?? null
    : null;
  const anyReason = history.some((h) => h.reason);
  // The listing's row describes the install only when the tenant runs that publisher's bundle (or runs none).
  const sameBundle = !status?.publisher || !listed?.publisher || status.publisher === listed.publisher;
  const bundleType = status?.catalog?.type || (sameBundle ? listed?.type : "") || "";
  const namespace = status?.catalog?.namespace || (sameBundle ? listed?.namespace : "") || "";
  const publisher = status?.publisher || listed?.publisher || "";

  const workerColumns: ColumnsType<WorkerRow> = [
    { title: "Worker", dataIndex: "worker_id", key: "worker_id", render: (v: string) => <Text code>{v}</Text> },
    {
      title: "Version",
      key: "version",
      render: (_, r) => {
        const mismatch = status?.bundle_version && r.bundle_version && r.bundle_version !== status.bundle_version;
        return (
          <Tooltip title={mismatch ? `Install is at ${shortVersion(status?.bundle_version)}` : r.bundle_version}>
            <Text code type={mismatch ? "warning" : undefined} style={{ fontSize: 11 }}>
              {shortVersion(r.bundle_version)}
            </Text>
          </Tooltip>
        );
      },
    },
    { title: "Status", key: "status", render: (_, r) => loadStatusTag(r.status) },
    {
      title: "Registered",
      key: "registered",
      render: (_, r) => (
        <Text type="secondary" style={{ fontSize: 12 }}>
          {r.commands?.length ?? 0} commands · {r.tools?.length ?? 0} tools
        </Text>
      ),
    },
    { title: "Generation", dataIndex: "generation", key: "generation", render: (v: string) => v || "—" },
    { title: "Loaded", key: "loaded_at", render: (_, r) => formatUnix(r.loaded_at) },
    {
      title: "Error",
      key: "error",
      render: (_, r) => (r.error ? <Text type="danger" style={{ fontSize: 12 }}>{r.error}</Text> : "—"),
    },
  ];

  const historyColumns: ColumnsType<HistoryEntry> = [
    { title: "When", key: "at", width: 150, render: (_, r) => formatUnix(r.at, true) },
    {
      title: "Event",
      key: "event",
      render: (_, r) => <Tag color={EVENT_COLORS[r.event] ?? "default"}>{r.event}</Tag>,
    },
    {
      title: "Version",
      key: "version",
      render: (_, r) => <VersionLabel manifest={r.manifest_version} content={r.bundle_version} />,
    },
    { title: "Follow", key: "follow", render: (_, r) => followTag(r.follow) ?? "—" },
    { title: "Publisher", key: "publisher", render: (_, r) => (r.publisher ? <Text code>{r.publisher}</Text> : "—") },
    ...(anyReason
      ? [{ title: "Reason", key: "reason", render: (_: unknown, r: HistoryEntry) => (r.reason ? <Text>{r.reason}</Text> : "—") }]
      : []),
    {
      title: "By", dataIndex: "by", key: "by",
      render: (v: string) => <PrincipalName id={v} labels={historyQuery.data?.principals} fontSize={12} />,
    },
    { title: "Registry", dataIndex: "owner", key: "owner", render: (v: string) => <Text code>{v}</Text> },
  ];

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: statusQueryKey(id, tenantId) });
    void queryClient.invalidateQueries({ queryKey: historyQueryKey(id, tenantId) });
  };

  return (
    <Drawer
      open={open}
      onClose={onClose}
      size="large"
      title={
        <Space>
          <span>Bundle</span>
          <Text code>{bundleId}</Text>
          {bundleType ? bundleTypeTag(bundleType) : null}
          {tenantId ? <Tag>{tenantId}</Tag> : null}
        </Space>
      }
      extra={
        <Button size="small" icon={<ReloadOutlined />} onClick={refresh} loading={statusQuery.isFetching || historyQuery.isFetching}>
          Refresh
        </Button>
      }
      destroyOnHidden
    >
      <Space orientation="vertical" size="large" style={{ width: "100%" }}>
        <section>
          <Descriptions size="small" column={3} bordered>
            <Descriptions.Item label="Type">{bundleTypeTag(bundleType)}</Descriptions.Item>
            <Descriptions.Item label="Namespace">{namespace ? <Text code>{namespace}</Text> : <Text type="secondary">—</Text>}</Descriptions.Item>
            <Descriptions.Item label="Publisher">
              {publisher ? (
                <Space size={4}>
                  <Text code>{publisher}</Text>
                  {publisherTag(publisher, tenantId)}
                </Space>
              ) : (
                <Text type="secondary">—</Text>
              )}
            </Descriptions.Item>
          </Descriptions>
        </section>

        <section>
          <Text strong>Install</Text>
          {statusQuery.error ? (
            <Alert type="error" showIcon style={{ marginTop: 8 }} title="Could not read the install" description={String((statusQuery.error as Error).message)} />
          ) : statusQuery.isLoading ? (
            <Text type="secondary" style={{ display: "block", marginTop: 8 }}>Loading…</Text>
          ) : !status ? (
            <Alert type="info" showIcon style={{ marginTop: 8 }} title={`${tenantId ?? "This organization"} does not run ${bundleId}`} />
          ) : (
            <>
              {status.status === "withdrawn" ? (
                <Alert
                  type="error"
                  showIcon
                  style={{ marginTop: 8, marginBottom: 8 }}
                  title={`${status.publisher || "The publisher"} withdrew the version ${tenantId ?? "this organization"} runs`}
                  description={
                    <span>
                      {withdrawal?.reason ? <>Reason: {withdrawal.reason}. </> : null}
                      The workers keep running it until the version changes. Change version to a newer one, or roll back to one it ran before.
                    </span>
                  }
                />
              ) : null}
            <Descriptions size="small" column={2} bordered style={{ marginTop: 8 }}>
              <Descriptions.Item label="Version">
                <VersionLabel manifest={status.manifest_version} content={status.bundle_version} strong />
              </Descriptions.Item>
              <Descriptions.Item label="Follow">{followTag(status.follow) ?? "—"}</Descriptions.Item>
              <Descriptions.Item label="Last deploy">{deployStatusTag(status.status)}</Descriptions.Item>
              <Descriptions.Item label="State">
                {bundleStateTag(status.state)}
                {status.state === "failed" && status.state_error ? (
                  <Text type="danger" style={{ display: "block", fontSize: 12 }}>{status.state_error}</Text>
                ) : null}
              </Descriptions.Item>
              <Descriptions.Item label="Installed">{formatUnix(status.deployed_at, true)}</Descriptions.Item>
              <Descriptions.Item label="Registry">
                <Space size="small">
                  <Text code>{status.tenant_id || "—"}</Text>
                  {status.shared ? <Tag color="geekblue">shared</Tag> : null}
                </Space>
              </Descriptions.Item>
              {status.bundle_ref ? (
                <Descriptions.Item label="Commit">
                  <Text code style={{ fontSize: 11 }}>{String(status.bundle_ref).slice(0, 12)}</Text>
                </Descriptions.Item>
              ) : null}
              <Descriptions.Item label="Job">
                <Text code style={{ fontSize: 11 }}>{status.deploy_job_id || "—"}</Text>
              </Descriptions.Item>
            </Descriptions>
            </>
          )}
        </section>

        {status ? (
          <section>
            <Space align="baseline">
              <Text strong>What it reaches</Text>
              <Tooltip title="What the installed version may use beyond its own commands and tools.">
                <InfoCircleOutlined aria-label="About what it reaches" />
              </Tooltip>
            </Space>
            <div style={{ marginTop: 8 }}>
              <ReachSections permissions={status.catalog?.permissions} dependsOn={status.catalog?.depends_on}
                             network={status.catalog?.network} workspace={status.catalog?.workspace} />
            </div>
          </section>
        ) : null}

        {status ? <SeatsSection bundleId={id} tenantId={tenantId} /> : null}
        {status && (status.catalog?.secrets?.length ?? 0) > 0 ? <SecretsSection bundleId={id} tenantId={tenantId} /> : null}

        {/* The workers behind the install: the API fills them for a platform admin only. */}
        {workers.length > 0 ? (
        <section>
          <Space align="baseline">
            <Text strong>Workers</Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              live workers' reports for this bundle
            </Text>
          </Space>
          <Table<WorkerRow>
            rowKey="worker_id"
            size="small"
            columns={workerColumns}
            dataSource={workers}
            pagination={false}
            style={{ marginTop: 8 }}
          />
        </section>
        ) : null}

        <section>
          <Text strong>History</Text>
          {historyQuery.error ? (
            <Alert type="error" showIcon style={{ marginTop: 8 }} title="Could not read the history" description={String((historyQuery.error as Error).message)} />
          ) : (
            <Table<HistoryEntry>
              rowKey={(r) => `${r.owner}-${r.event}-${r.at}`}
              size="small"
              columns={historyColumns}
              dataSource={history}
              loading={historyQuery.isLoading}
              pagination={history.length > 20 ? { pageSize: 20, size: "small" } : false}
              style={{ marginTop: 8 }}
              locale={{ emptyText: "No history" }}
            />
          )}
        </section>
      </Space>
    </Drawer>
  );
}
