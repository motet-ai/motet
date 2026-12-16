/**
 * Motet - Ops Dashboard - Artifacts Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-29
 *
 * Description:
 *     The files people uploaded in a project, for the organization's admins
 *     and platform admins (GET /api/v1/artifacts/people-files).
 *
 *     - The list: every upload in the project chosen in the header (the
 *       caller's own project under "All projects"), newest first, with its
 *       name, owner (by name), kind, size, upload date, whether it is shared
 *       with the project or private, and "Yours" on the caller's own. Search
 *       by name, filter by owner, or show shared files only. A file's tags,
 *       conversation and text are not listed.
 *     - Open: the caller's own file and a file shared with the project open
 *       at once. Another person's private file opens inside an open case of
 *       the caller's that covers the owner ("Recorded under case …"), or
 *       with a reason of 5 to 500 characters for that one open. The API
 *       writes the access row first, then the dialog shows the file's
 *       metadata, a preview (image, video, audio, PDF or text) and a
 *       download, from a link good for a few minutes.
 *     - Stop sharing takes a shared file out of the project; the file is kept.
 *     - Delete: the caller's own file at once; another person's under the
 *       same case-or-reason rule as Open, recorded in Audit first.
 *     - A refused open or delete is read from the API's code:
 *       ``reason_needed`` (the case offered has ended) asks for a reason,
 *       ``admin_access_off`` says the setting is off.
 *     - When the organization's admin data access is off, the page shows
 *       per-person totals (files, size, shared) and says why there is no
 *       list.
 *     - Upload project file uploads a file of the caller's and shares it
 *       with the caller's project.
 *     - Platform admins also see each file's derived-text chunk index and
 *       can reindex a file.
 *
 * Dependencies:
 *     - @tanstack/react-query: the listing, indexing status and the actions
 *     - ../api/peopleFiles: listing, open, delete, stop sharing, upload, indexing
 *     - ../components/CaseOrReason: the covering case or the reason an action needs
 *     - ../components/OpenedFileModal: the opened file, its preview and download
 *     - ../api/principals: the owner filter's search
 *
 * Usage:
 *     <Route path="/data/files" element={<ArtifactsPage scope={scope} authority={authority} ownTenantId={userTenantId} />} />
 *
 * Notes:
 *     - Opened content is never cached: the content link lives only in the
 *       open dialog's state, and closing the dialog drops it.
 *     - Stop sharing, upload, indexing status and reindex take the header's
 *       organization and project from a platform admin only; a tenant
 *       admin's call acts in its own project.
 */
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Empty,
  Input,
  Modal,
  Popconfirm,
  Select,
  Space,
  Spin,
  Statistic,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import {
  DeleteOutlined,
  EyeOutlined,
  FileOutlined,
  ReloadOutlined,
  StopOutlined,
  UploadOutlined,
} from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import { message } from "../antdApp";
import type { Scope } from "../hooks/useScope";
import { scopedPath } from "../api/scope";
import { principalOptionLabel, principalText, searchPrincipals, type PrincipalLabel } from "../api/principals";
import { PrincipalName } from "../components/PrincipalName";
import { CaseOrReason, useCoveringCase } from "../components/CaseOrReason";
import { OpenedFileModal, type OpenedFile } from "../components/OpenedFileModal";
import { accessBody, reasonReady } from "../api/cases";
import {
  adminDeleteFile,
  fetchIndexingStatus,
  PEOPLE_FILE_SOURCES,
  fetchPeopleFiles,
  fileTotals,
  formatBytes,
  openPersonFile,
  platformScope,
  reindexFile,
  reindexSkipReason,
  sourceLabel,
  sourceOptionLabel,
  stopSharingFile,
  uploadProjectFile,
  type FileOpenResponse,
  type IndexingStatus,
  type PeopleFile,
  type PeopleFileSource,
  type PersonFileTotals,
} from "../api/peopleFiles";
import { GUIDES, PageIntro } from "../components/PageIntro";

const { Title, Text, Paragraph } = Typography;

interface ArtifactsPageProps {
  scope: Scope;
  authority: Authority;
  /** The signed-in principal's tenant (identity), for a tenant admin. */
  ownTenantId?: string | null;
}

type FileAction = { file: PeopleFile; action: "open" | "delete" };

function uploadedAt(seconds: number): string {
  return seconds ? new Date(seconds * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "—";
}

export function ArtifactsPage({ scope, authority, ownTenantId }: ArtifactsPageProps) {
  const tenantId = authority.platformAdmin ? scope.tenantId : ownTenantId || scope.tenantId;
  const fileScope: Scope = { tenantId, projectId: scope.projectId };
  const callScope = platformScope(fileScope, authority.platformAdmin);
  const queryClient = useQueryClient();
  const [searchInput, setSearchInput] = useState("");
  const [q, setQ] = useState("");
  const [ownerId, setOwnerId] = useState<string | undefined>();
  const [ownerQuery, setOwnerQuery] = useState("");
  const [pickedOwner, setPickedOwner] = useState<PrincipalLabel | null>(null);
  const [sharedOnly, setSharedOnly] = useState(false);
  const [source, setSource] = useState<PeopleFileSource | undefined>();
  const [acting, setActing] = useState<FileAction | null>(null);
  const [opened, setOpened] = useState<OpenedFile | null>(null);

  useEffect(() => {
    setActing(null);
    setOpened(null);
  }, [tenantId, scope.projectId]);

  const listing = useQuery({
    queryKey: ["artifacts", "people-files", tenantId, scope.projectId, q, ownerId, source],
    queryFn: () => fetchPeopleFiles(fileScope, { q, ownerId, source }),
    enabled: Boolean(tenantId),
    refetchInterval: 15_000,
  });
  const data = listing.data;
  const labels = data?.principals ?? {};
  const files = (data?.files ?? []).filter((f) => !sharedOnly || f.shared);
  const totals = data ? fileTotals(data) : null;
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["artifacts"] });

  const owners = useQuery({
    queryKey: ["audit-principals", tenantId, ownerQuery],
    queryFn: () => searchPrincipals(fileScope, ownerQuery),
    staleTime: 60_000,
    enabled: Boolean(tenantId),
  });
  const ownerOptions = [...(owners.data ?? [])];
  if (pickedOwner && !ownerOptions.some((p) => p.principal_id === pickedOwner.principal_id)) ownerOptions.unshift(pickedOwner);

  const fileIds = data?.mode === "files" ? data.files.map((f) => f.artifact_id) : [];
  const indexing = useQuery({
    queryKey: ["artifacts", "indexing-status", tenantId, scope.projectId, fileIds.join("|")],
    queryFn: () => fetchIndexingStatus(fileScope, fileIds),
    enabled: authority.platformAdmin && fileIds.length > 0,
    refetchInterval: 15_000,
  });
  const indexingById = indexing.data ?? new Map<string, IndexingStatus>();

  const unshare = useMutation({
    mutationFn: (file: PeopleFile) => stopSharingFile(callScope, file.artifact_id),
    onSuccess: () => {
      message.success("No longer shared with the project");
      void refresh();
    },
    onError: (err: Error) => message.error(`Could not stop sharing: ${err.message}`),
  });

  const upload = useMutation({
    mutationFn: (file: File) => uploadProjectFile(file),
    onSuccess: () => {
      message.success("Uploaded and shared with your project");
      void refresh();
    },
    onError: (err: Error) => message.error(`Upload failed: ${err.message}`),
  });

  const reindex = useMutation({
    mutationFn: (file: PeopleFile) => reindexFile(fileScope, file.artifact_id),
    onSuccess: (result) => {
      message.success(result.status === "success" ? "Text reindex completed" : "Text reindex queued");
      void queryClient.invalidateQueries({ queryKey: ["artifacts", "indexing-status"] });
    },
    onError: (err: Error) => message.error(err.message || "Text reindex failed"),
  });

  if (!tenantId) {
    return (
      <div>
        <Title level={2}>
          <FileOutlined style={{ marginRight: 12 }} />
          Files
        </Title>
        <Empty description="Choose an organization in the header to see its files." />
      </div>
    );
  }

  const indexingColumn: ColumnsType<PeopleFile> = authority.platformAdmin
    ? [
        {
          title: "Index",
          key: "indexing",
          width: 110,
          render: (_: unknown, f: PeopleFile) => <IndexingTag status={indexingById.get(f.artifact_id)} />,
        },
      ]
    : [];

  const columns: ColumnsType<PeopleFile> = [
    {
      title: "Name",
      dataIndex: "file",
      key: "file",
      ellipsis: true,
      render: (name: string, f: PeopleFile) => (
        <Space size={4}>
          <Tooltip title={name}>
            <Text>{name}</Text>
          </Tooltip>
          {f.owned ? <Tag color="blue">Yours</Tag> : null}
        </Space>
      ),
    },
    {
      title: "Owner",
      dataIndex: "owner_id",
      key: "owner_id",
      width: 180,
      render: (id: string) => <PrincipalName id={id} labels={labels} />,
    },
    {
      title: "Source",
      key: "source",
      width: 200,
      ellipsis: true,
      render: (_: unknown, f: PeopleFile) => <Text type={f.source === "upload" ? undefined : "secondary"}>{sourceLabel(f)}</Text>,
    },
    { title: "Kind", dataIndex: "kind", key: "kind", width: 110 },
    {
      title: "Size",
      dataIndex: "bytes",
      key: "bytes",
      width: 90,
      sorter: (a: PeopleFile, b: PeopleFile) => a.bytes - b.bytes,
      render: (bytes: number) => formatBytes(bytes),
    },
    {
      title: "Uploaded",
      dataIndex: "uploaded_at",
      key: "uploaded_at",
      width: 170,
      sorter: (a: PeopleFile, b: PeopleFile) => a.uploaded_at - b.uploaded_at,
      render: (seconds: number) => uploadedAt(seconds),
    },
    {
      title: "Sharing",
      key: "shared",
      width: 110,
      render: (_: unknown, f: PeopleFile) =>
        f.shared ? <Tag color="geekblue">Shared</Tag> : <Tag>Private</Tag>,
    },
    ...indexingColumn,
    {
      title: "",
      key: "actions",
      width: authority.platformAdmin ? 190 : 160,
      render: (_: unknown, f: PeopleFile) => (
        <Space size={4}>
          <Tooltip title="Open">
            <Button size="small" type="text" icon={<EyeOutlined />} aria-label={`Open ${f.file}`}
              onClick={() => setActing({ file: f, action: "open" })} />
          </Tooltip>
          {f.shared ? (
            <Popconfirm
              title="Stop sharing with the project?"
              description="People in the project can no longer search or read it. The file is kept."
              okText="Stop sharing"
              onConfirm={() => unshare.mutate(f)}
            >
              <Tooltip title="Stop sharing with the project">
                <Button
                  size="small"
                  type="text"
                  icon={<StopOutlined />}
                  aria-label={`Stop sharing ${f.file}`}
                  loading={unshare.isPending && unshare.variables?.artifact_id === f.artifact_id}
                />
              </Tooltip>
            </Popconfirm>
          ) : null}
          <Tooltip title="Delete">
            <Button
              size="small"
              type="text"
              danger
              icon={<DeleteOutlined />}
              aria-label={`Delete ${f.file}`}
              onClick={() => setActing({ file: f, action: "delete" })}
            />
          </Tooltip>
          {authority.platformAdmin ? (
            <Tooltip title="Reindex the file's derived-text chunks">
              <Button
                size="small"
                type="text"
                icon={<ReloadOutlined />}
                aria-label={`Reindex ${f.file}`}
                disabled={Boolean(reindexSkipReason(indexingById.get(f.artifact_id))) || reindex.isPending}
                loading={reindex.isPending && reindex.variables?.artifact_id === f.artifact_id}
                onClick={() => reindex.mutate(f)}
              />
            </Tooltip>
          ) : null}
        </Space>
      ),
    },
  ];

  const totalsColumns: ColumnsType<PersonFileTotals> = [
    {
      title: "Person",
      dataIndex: "owner_id",
      key: "owner_id",
      render: (id: string) => <PrincipalName id={id} labels={labels} />,
    },
    { title: "Files", dataIndex: "files", key: "files", width: 100 },
    { title: "Size", dataIndex: "bytes", key: "bytes", width: 120, render: (bytes: number) => formatBytes(bytes) },
    { title: "Shared with the project", dataIndex: "shared", key: "shared", width: 200 },
  ];

  return (
    <div>
      <div
        className="page-header"
        style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 16, flexWrap: "wrap" }}
      >
        <div>
          <Title level={2}>
            <FileOutlined style={{ marginRight: 12 }} />
            Files
          </Title>
          <Text type="secondary">
            Files people uploaded in {scope.projectId ? `project ${scope.projectId}` : "your project"} · {tenantId}
          </Text>
        </div>
        <Space wrap>
          <Button icon={<ReloadOutlined />} loading={listing.isFetching} onClick={() => void listing.refetch()}>
            Refresh
          </Button>
          <UploadButton pending={upload.isPending} onFile={(file) => upload.mutate(file)} />
        </Space>
      </div>

      <div style={{ marginBottom: 16 }}>
        <PageIntro guide={GUIDES.privacy}>
          Files in the project, private until their owner shares one. Opening another person's private file needs a case
          or a reason.
        </PageIntro>
      </div>

      {totals ? (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 16, marginBottom: 16 }}>
          <Card size="small">
            <Statistic title="Files" value={totals.files} />
          </Card>
          <Card size="small">
            <Statistic title="Total size" value={formatBytes(totals.bytes)} />
          </Card>
          <Card size="small">
            <Statistic title="Shared with the project" value={totals.shared} />
          </Card>
          <Card size="small">
            <Statistic title="People" value={totals.people} />
          </Card>
        </div>
      ) : null}

      {listing.isError ? (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 16 }}
          title="Could not load the files"
          description={(listing.error as Error).message}
        />
      ) : null}

      {data?.mode === "totals" ? (
        <Card>
          <Alert
            type="info"
            showIcon
            style={{ marginBottom: 16 }}
            title="Admin access to people's data is off in this organization"
            description={
              <span>
                Nobody but the person opens their private files, so admins see each person's totals only, with no file
                names. Files shared with the project stay readable by the project in Chat Explorer. An admin changes this
                on <Link to={scopedPath("/privacy", fileScope)}>Privacy</Link>.
              </span>
            }
          />
          <Table<PersonFileTotals>
            rowKey="owner_id"
            size="small"
            columns={totalsColumns}
            dataSource={data.totals}
            pagination={{ pageSize: 50, hideOnSinglePage: true }}
            locale={{ emptyText: "No one has uploaded a file in this project" }}
          />
        </Card>
      ) : (
        <Card>
          <Space wrap style={{ marginBottom: 12 }}>
            <Input.Search
              allowClear
              placeholder="Search by file name"
              style={{ width: 280 }}
              value={searchInput}
              onChange={(e) => {
                setSearchInput(e.target.value);
                if (!e.target.value) setQ("");
              }}
              onSearch={(value) => setQ(value.trim())}
            />
            <Select
              showSearch
              allowClear
              placeholder="Owner (name or email)"
              style={{ width: 260 }}
              filterOption={false}
              value={ownerId}
              onSearch={setOwnerQuery}
              loading={owners.isFetching}
              notFoundContent={owners.isError ? "Could not search people" : "No one matches"}
              options={ownerOptions.map((p) => ({ value: p.principal_id, label: principalOptionLabel(p) }))}
              onChange={(value?: string) => {
                setPickedOwner(ownerOptions.find((p) => p.principal_id === value) ?? null);
                setOwnerId(value || undefined);
              }}
            />
            <Select
              allowClear
              placeholder="Source"
              style={{ width: 170 }}
              value={source}
              options={PEOPLE_FILE_SOURCES.map((s) => ({ value: s, label: sourceOptionLabel(s) }))}
              onChange={(value?: PeopleFileSource) => setSource(value || undefined)}
              aria-label="Filter by source"
            />
            <Space size={6}>
              <Switch size="small" checked={sharedOnly} onChange={setSharedOnly} aria-label="Shared files only" />
              <Text type="secondary">Shared files only</Text>
            </Space>
          </Space>
          {data?.truncated ? (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              title="Only the newest uploads in this project are listed"
            />
          ) : null}
          <Table<PeopleFile>
            rowKey="artifact_id"
            size="small"
            columns={columns}
            dataSource={files}
            loading={listing.isLoading}
            pagination={{ pageSize: 50, hideOnSinglePage: true }}
            locale={{
              emptyText: q || ownerId || sharedOnly || source ? "No files match" : "No one has a file in this project",
            }}
          />
        </Card>
      )}

      <FileActionDialog
        target={acting}
        scope={fileScope}
        labels={labels}
        onCancel={() => setActing(null)}
        onOpened={(file, response) => {
          setActing(null);
          setOpened({ ownerId: file.owner_id, response });
        }}
        onDeleted={(file) => {
          setActing(null);
          message.success(`Deleted ${file.file}`);
          void refresh();
        }}
      />
      <OpenedFileModal opened={opened} labels={labels} onClose={() => setOpened(null)} />
    </div>
  );
}

function UploadButton({ pending, onFile }: { pending: boolean; onFile: (file: File) => void }) {
  const [input, setInput] = useState<HTMLInputElement | null>(null);
  return (
    <>
      <input
        ref={setInput}
        type="file"
        hidden
        onChange={(e) => {
          const file = e.target.files?.[0];
          if (file) onFile(file);
          e.target.value = "";
        }}
      />
      <Tooltip title="Upload a file of yours and share it with everyone in your project">
        <Button icon={<UploadOutlined />} loading={pending} onClick={() => input?.click()}>
          Upload project file
        </Button>
      </Tooltip>
    </>
  );
}

function IndexingTag({ status }: { status?: IndexingStatus }) {
  if (!status) return <Text type="secondary">…</Text>;
  const tag = (color: string, text: string) => (
    <Tooltip title={status.detail || status.summary}>
      <Tag color={color}>{text}</Tag>
    </Tooltip>
  );
  switch (status.summary) {
    case "indexed":
      return tag("green", `${status.chunks_indexed} chunks`);
    case "awaiting_derivation":
      return tag("default", "Pending text");
    case "ready_not_indexed":
      return tag("orange", "Not indexed");
    case "indexing_disabled":
      return tag("default", "Disabled");
    case "index_unavailable":
      return tag("red", "Index error");
    default:
      return tag("default", "—");
  }
}

interface FileActionDialogProps {
  target: FileAction | null;
  scope: Scope;
  labels: Record<string, PrincipalLabel>;
  onCancel: () => void;
  onOpened: (file: PeopleFile, response: FileOpenResponse) => void;
  onDeleted: (file: PeopleFile) => void;
}

/** Open or delete one file: no reason for your own (or a shared file, to open); otherwise the covering case or a reason. */
function FileActionDialog({ target, scope, labels, onCancel, onOpened, onDeleted }: FileActionDialogProps) {
  const [reason, setReason] = useState("");
  const file = target?.file;
  const deleting = target?.action === "delete";
  const { need, loading, noteRefusal } = useCoveringCase(scope, file?.owner_id, {
    owned: file?.owned,
    // Deleting another person's file is never a colleague's read: it always needs a case or a reason.
    shared: !deleting && file?.shared,
    enabled: Boolean(target),
  });
  const owner = file ? principalText(file.owner_id, labels) : "";

  const act = useMutation({
    mutationFn: async () => {
      if (!file) throw new Error("No file");
      const body = accessBody(need, reason);
      if (deleting) {
        await adminDeleteFile(scope, file.artifact_id, body);
        return null;
      }
      return openPersonFile(scope, file.artifact_id, body);
    },
    onSuccess: (response) => {
      setReason("");
      if (!file) return;
      if (response) onOpened(file, response);
      else onDeleted(file);
    },
    onError: noteRefusal,
  });

  const close = () => {
    act.reset();
    setReason("");
    onCancel();
  };

  let explanation: string;
  if (!file) explanation = "";
  else if (need.kind === "none" && need.why === "owner") {
    explanation = deleting
      ? `Deletes your file ${file.file} with its derived text and pages. This cannot be undone.`
      : `${file.file} is your file. Opening it is not recorded.`;
  } else if (need.kind === "none") {
    explanation = `${file.file} is ${owner}'s, shared with the project. Opening it is recorded as file activity.`;
  } else if (deleting) {
    explanation =
      `Deletes ${owner}'s file ${file.file} with its derived text and pages. This cannot be undone. Audit records ` +
      `that you deleted it, and why.`;
  } else {
    explanation =
      `${file.file} is ${owner}'s private file. Opening it is recorded in Audit: who opened it, whose it is, when, ` +
      `and why. The content shows here from a link good for a few minutes.`;
  }

  const recorded = need.kind === "case" || need.kind === "reason";
  const verb = deleting ? "Delete" : "Open";
  return (
    <Modal
      open={Boolean(target)}
      title={file ? `${verb} ${file.file}` : verb}
      okText={recorded ? `${verb} and record` : verb}
      okButtonProps={{
        danger: deleting,
        disabled: loading || !reasonReady(need, reason),
        loading: act.isPending,
        icon: deleting ? <DeleteOutlined /> : <EyeOutlined />,
      }}
      onOk={() => act.mutate()}
      onCancel={close}
      destroyOnHidden
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <Paragraph style={{ margin: 0 }}>{explanation}</Paragraph>
        {loading ? <Spin size="small" /> : null}
        <CaseOrReason
          need={need}
          reason={reason}
          onReason={setReason}
          scope={scope}
          placeholder={
            deleting
              ? "For example: the person left; their manager asked to remove this file (ticket 91)"
              : "For example: HR ticket 88, handing over the contract to the team"
          }
        />
        {act.isError ? (
          <Alert
            type="error"
            showIcon
            title={deleting ? "Nothing was deleted" : "Nothing was opened"}
            description={(act.error as Error).message}
          />
        ) : null}
      </Space>
    </Modal>
  );
}
