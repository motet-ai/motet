/**
 * Motet - Ops Dashboard - Privacy Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     What the organization keeps about its people and who reads it, in one
 *     place, for its tenant admin and platform admins:
 *
 *     - Admin access to people's data: the organization's setting (inside a
 *       case or with a reason, or off) in one line, and the recorded change,
 *       whose dialog says what each mode means (``AdminDataAccessCard``).
 *       The page's intro links to the privacy guide for the rules.
 *     - File sharing: each project's ``file_sharing`` in words, read only;
 *       it is changed on Organization settings.
 *     - Cases: how many are open and how many of them are the caller's,
 *       with a link to the Cases page.
 *     - Retention (GET /api/v1/privacy/retention): how long each kind of
 *       record is kept ("until deleted" when it has no period) and who
 *       sets it. The audit record's period is the organization's admin's
 *       to change (``RetentionDaysModal``: 30 days to the platform's
 *       maximum, or the platform's default; PUT
 *       /api/v1/tenants/{id}/audit-retention, recorded in Audit first).
 *     - Delete all of a person's data (POST
 *       /api/v1/privacy/people/{id}/delete-all): pick the person, choose
 *       files, conversations, memory facts, connected accounts and their id on Audit rows (a
 *       one-way stand-in replaces it; all by default), give a
 *       reason, then confirm by typing the person's name in a dialog that
 *       names them and the project and says it cannot be undone and is
 *       recorded. Allowed under either setting: removing data does not
 *       read it. The counts deleted show afterwards.
 *
 * Dependencies:
 *     - @tanstack/react-query: the organization, cases, retention and the deletion
 *     - ../api/tenants: fetchTenant (projects with their file sharing, the setting)
 *     - ../api/cases: fetchCases
 *     - ../api/privacy: fetchRetention, deletePersonData and the page's rules
 *     - ../components/AdminDataAccessCard: the setting and its change dialog
 *     - ../api/principals: the person picker's search
 *
 * Usage:
 *     <Route path="/privacy" element={<PrivacyPage scope={scope} authority={authority} ownTenantId={userTenantId} />} />
 *
 * Notes:
 *     - A tenant admin works in its own organization; a platform admin in
 *       the organization chosen in the header.
 *     - Retention and the deletion act in the project chosen in the header,
 *       the caller's own project under "All projects"; the page names the
 *       project the API resolved.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Empty,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Spin,
  Statistic,
  Table,
  Tag,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { DeleteOutlined, FolderOpenOutlined, ReloadOutlined, SafetyCertificateOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import type { Scope } from "../hooks/useScope";
import { scopedPath } from "../api/scope";
import { fetchTenant, type ProjectInfo, type TenantInfo } from "../api/tenants";
import { fetchCases, parseAdminDataAccess, ACCESS_REASON_MAX, ACCESS_REASON_MIN } from "../api/cases";
import {
  DELETE_ALL_DEFAULT,
  deleteAllBody,
  deleteAllConfirmation,
  deleteAllConfirmed,
  deleteAllProblem,
  deleteAllResult,
  deletePersonData,
  fetchRetention,
  fileSharingLabel,
  retentionDaysProblem,
  retentionEditable,
  retentionPeriod,
  setAuditRetention,
  type DeleteAllChoice,
  type PersonDataDeleteResponse,
  type RetentionItem,
} from "../api/privacy";
import { principalOptionLabel, principalText, searchPrincipals, type PrincipalLabel } from "../api/principals";
import { AdminDataAccessCard } from "../components/AdminDataAccessCard";
import { GUIDES, PageIntro } from "../components/PageIntro";

const { Title, Text, Paragraph } = Typography;

interface PrivacyPageProps {
  scope: Scope;
  authority: Authority;
  /** The signed-in principal's tenant (identity), for a tenant admin. */
  ownTenantId?: string | null;
}

export function PrivacyPage({ scope, authority, ownTenantId }: PrivacyPageProps) {
  const tenantId = authority.platformAdmin ? scope.tenantId : ownTenantId || scope.tenantId;
  const pageScope: Scope = { tenantId, projectId: scope.projectId };
  const organizationScope: Scope = { tenantId, projectId: null };
  const queryClient = useQueryClient();

  const organizationKey = ["tenants", "organization", tenantId];
  const organization = useQuery({
    queryKey: organizationKey,
    queryFn: () => fetchTenant(tenantId as string, true),
    enabled: Boolean(tenantId),
  });
  const cases = useQuery({
    queryKey: ["cases", "list", tenantId, scope.projectId],
    queryFn: () => fetchCases(pageScope),
    enabled: Boolean(tenantId),
  });
  const retention = useQuery({
    queryKey: ["privacy", "retention", tenantId, scope.projectId],
    queryFn: () => fetchRetention(pageScope),
    enabled: Boolean(tenantId),
  });
  const [editingRetention, setEditingRetention] = useState<RetentionItem | null>(null);

  if (!tenantId) {
    return (
      <div>
        <Title level={2}>
          <SafetyCertificateOutlined style={{ marginRight: 12 }} />
          Privacy
        </Title>
        <Empty description="Choose an organization in the header to see its privacy settings." />
      </div>
    );
  }

  const tenant = organization.data;
  const off = parseAdminDataAccess(tenant?.admin_data_access) === "off";
  const openCases = (cases.data?.cases ?? []).filter((c) => c.open);
  const yourCases = openCases.filter((c) => c.yours).length;
  const project = retention.data?.project_id || scope.projectId;

  const refreshAll = () => {
    void organization.refetch();
    void cases.refetch();
    void retention.refetch();
  };

  const projectColumns: ColumnsType<ProjectInfo> = [
    {
      title: "Project",
      dataIndex: "name",
      key: "name",
      render: (name: string, p: ProjectInfo) => (
        <Space size={6}>
          <Text strong>{name || p.id}</Text>
          <Text type="secondary" code>
            {p.id}
          </Text>
          {p.status === "disabled" ? <Tag>Disabled</Tag> : null}
        </Space>
      ),
    },
    {
      title: "File sharing",
      dataIndex: "file_sharing",
      key: "file_sharing",
      width: 280,
      render: (value?: string) => <Text>{fileSharingLabel(value)}</Text>,
    },
  ];

  const retentionColumns: ColumnsType<RetentionItem> = [
    { title: "What", dataIndex: "label", key: "label" },
    {
      title: "How long",
      dataIndex: "days",
      key: "days",
      width: 200,
      render: (days: number | null | undefined, item: RetentionItem) => (
        <Space size={6}>
          <Text>{retentionPeriod(days)}</Text>
          {retentionEditable(item) ? (
            <Button type="link" size="small" onClick={() => setEditingRetention(item)}>
              Change
            </Button>
          ) : null}
        </Space>
      ),
    },
    { title: "Who sets it", dataIndex: "set_by", key: "set_by", width: 320, render: (v: string) => <Text type="secondary">{v}</Text> },
  ];

  return (
    <div>
      <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
        <div
          className="page-header"
          style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 16, flexWrap: "wrap" }}
        >
          <div>
            <Title level={2}>
              <SafetyCertificateOutlined style={{ marginRight: 12 }} />
              Privacy
            </Title>
            <Text type="secondary">
              {tenant?.name || tenantId}
              {authority.platformAdmin && tenant?.name && tenant.name !== tenantId ? ` · tenant id ${tenantId}` : ""}
            </Text>
          </div>
          <Button
            icon={<ReloadOutlined />}
            loading={organization.isFetching || cases.isFetching || retention.isFetching}
            onClick={refreshAll}
          >
            Refresh
          </Button>
        </div>

        <PageIntro guide={GUIDES.privacy}>
          Who may read your people's data, how long it is kept, and deleting one person's data.
        </PageIntro>

        {organization.isError ? (
          <Alert
            type="error"
            showIcon
            title="Could not load this organization"
            description={(organization.error as Error).message}
          />
        ) : null}

        {tenant ? (
          <AdminDataAccessCard
            organization={tenant}
            scopeForLinks={organizationScope}
            onChanged={(updated) => {
              queryClient.setQueryData<TenantInfo>(organizationKey, (current) =>
                current ? { ...current, admin_data_access: updated.admin_data_access } : updated,
              );
              void queryClient.invalidateQueries({ queryKey: ["tenants"] });
              void queryClient.invalidateQueries({ queryKey: ["cases"] });
            }}
          />
        ) : organization.isLoading ? (
          <Spin />
        ) : null}

        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(340px, 1fr))", gap: 16 }}>
          <Card
            size="small"
            title="File sharing"
            extra={<Link to={scopedPath("/organization", organizationScope)}>Change on Organization settings</Link>}
          >
            <Table<ProjectInfo>
              rowKey="id"
              size="small"
              columns={projectColumns}
              dataSource={tenant?.projects ?? []}
              loading={organization.isLoading}
              pagination={false}
              locale={{ emptyText: "No projects" }}
            />
          </Card>

          <Card
            size="small"
            title={
              <Space>
                <FolderOpenOutlined />
                <span>Cases</span>
              </Space>
            }
            extra={<Link to={scopedPath("/privacy/cases", organizationScope)}>Open the Cases page</Link>}
          >
            {cases.isError ? (
              <Alert type="error" showIcon title="Could not load the cases" description={(cases.error as Error).message} />
            ) : (
              <Space orientation="vertical" size={8} style={{ width: "100%" }}>
                <Space size={32}>
                  <Statistic title="Open cases" value={cases.isLoading ? "…" : openCases.length} />
                  <Statistic title="Yours" value={cases.isLoading ? "…" : yourCases} />
                </Space>
                {off ? <Text type="secondary">Admin access is off, so cases give no access.</Text> : null}
              </Space>
            )}
          </Card>
        </div>

        <Card size="small" title={project ? `Retention in project ${project}` : "Retention"}>
          {retention.isError ? (
            <Alert type="error" showIcon title="Could not load retention" description={(retention.error as Error).message} />
          ) : (
            <Table<RetentionItem>
              rowKey="store"
              size="small"
              columns={retentionColumns}
              dataSource={retention.data?.items ?? []}
              loading={retention.isLoading}
              pagination={false}
            />
          )}
        </Card>

        <DeletePersonDataCard scope={pageScope} projectId={project} />
        {editingRetention ? (
          <RetentionDaysModal
            tenantId={tenantId}
            item={editingRetention}
            onClose={() => setEditingRetention(null)}
            onSaved={() => {
              setEditingRetention(null);
              void retention.refetch();
            }}
          />
        ) : null}
      </Space>
    </div>
  );
}

interface RetentionDaysModalProps {
  tenantId: string;
  item: RetentionItem;
  onClose: () => void;
  onSaved: () => void;
}

/** Change how long the organization's audit rows are kept, within the platform's bounds, or go back to its default. */
function RetentionDaysModal({ tenantId, item, onClose, onSaved }: RetentionDaysModalProps) {
  const [days, setDays] = useState<number | null>(item.own_days ?? null);
  const problem = retentionDaysProblem(item, days);
  const save = useMutation({ mutationFn: () => setAuditRetention(tenantId, days ?? 0), onSuccess: onSaved });
  return (
    <Modal
      open
      title={`How long the ${item.label.toLowerCase()} is kept`}
      okText="Save"
      okButtonProps={{ disabled: Boolean(problem), loading: save.isPending }}
      onOk={() => save.mutate()}
      onCancel={onClose}
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <Paragraph style={{ marginBottom: 0 }}>
          Between {item.min_days} and {item.max_days} days. Leave it empty for the platform's default (
          {retentionPeriod(item.default_days)}). Rows older than the new period are deleted within 6 hours and cannot
          be brought back. Audit records the change first.
        </Paragraph>
        <Space>
          <InputNumber
            min={0}
            max={item.max_days ?? undefined}
            value={days}
            placeholder={String(item.default_days ?? "")}
            onChange={(v) => setDays(typeof v === "number" ? v : null)}
          />
          <Text>days</Text>
          <Button size="small" onClick={() => setDays(null)}>
            Platform default
          </Button>
        </Space>
        {problem ? <Text type="danger">{problem}</Text> : null}
        {save.isError ? <Alert type="error" showIcon title={(save.error as Error).message} /> : null}
      </Space>
    </Modal>
  );
}

interface DeletePersonDataCardProps {
  scope: Scope;
  projectId?: string | null;
}

interface DeletedNotice {
  name: string;
  choice: DeleteAllChoice;
  result: PersonDataDeleteResponse;
}

/** Delete all of one person's files, conversations, memory facts and connected accounts in the project, with a reason, recorded first. */
function DeletePersonDataCard({ scope, projectId }: DeletePersonDataCardProps) {
  const queryClient = useQueryClient();
  const [person, setPerson] = useState<PrincipalLabel | null>(null);
  const [personQuery, setPersonQuery] = useState("");
  const [choice, setChoice] = useState<DeleteAllChoice>(DELETE_ALL_DEFAULT);
  const [reason, setReason] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [typed, setTyped] = useState("");
  const [deleted, setDeleted] = useState<DeletedNotice | null>(null);

  const people = useQuery({
    queryKey: ["audit-principals", scope.tenantId, personQuery],
    queryFn: () => searchPrincipals(scope, personQuery),
    staleTime: 60_000,
    enabled: Boolean(scope.tenantId),
  });
  const options = [...(people.data ?? [])];
  if (person && !options.some((p) => p.principal_id === person.principal_id)) options.unshift(person);

  const name = person ? principalText(person.principal_id, { [person.principal_id]: person }) : "";
  const problem = deleteAllProblem(person?.principal_id, choice, reason);

  const remove = useMutation({
    mutationFn: () => deletePersonData(scope, person?.principal_id ?? "", deleteAllBody(choice, reason)),
    onSuccess: (result) => {
      setDeleted({ name, choice, result });
      setConfirming(false);
      setTyped("");
      setReason("");
      setPerson(null);
      setChoice(DELETE_ALL_DEFAULT);
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      void queryClient.invalidateQueries({ queryKey: ["artifacts"] });
      void queryClient.invalidateQueries({ queryKey: ["memory-fact-summary"] });
    },
  });

  const toggle = (key: keyof DeleteAllChoice) => (e: { target: { checked: boolean } }) =>
    setChoice((current) => ({ ...current, [key]: e.target.checked }));

  return (
    <Card
      size="small"
      title={
        <Space>
          <DeleteOutlined />
          <span>Delete all of a person's data</span>
        </Space>
      }
    >
      <Space orientation="vertical" size={12} style={{ width: "100%", maxWidth: 760 }}>
        <Paragraph type="secondary" style={{ marginBottom: 0 }}>
          For a person who left or asked to be forgotten, {projectId ? `in project ${projectId}` : "in your project"}.
        </Paragraph>

        {deleted ? (
          <Alert
            type={deleted.result.files_failed || deleted.result.conversations_failed ? "warning" : "success"}
            showIcon
            closable
            onClose={() => setDeleted(null)}
            title={deleteAllResult(deleted.result, deleted.name, deleted.choice)}
            description={
              <Link to={scopedPath("/activity/audit", scope, { view: "access", subjectId: deleted.result.person_id })}>
                Open the record
              </Link>
            }
          />
        ) : null}

        <div>
          <Text strong>Person</Text>
          <Select
            showSearch
            allowClear
            aria-label="Person whose data to delete"
            style={{ width: "100%" }}
            placeholder="Search people by name or email"
            filterOption={false}
            value={person?.principal_id}
            onSearch={setPersonQuery}
            loading={people.isFetching}
            notFoundContent={people.isError ? "Could not search people" : "No one matches"}
            options={options.map((p) => ({ value: p.principal_id, label: principalOptionLabel(p) }))}
            onChange={(value?: string) => setPerson(options.find((p) => p.principal_id === value) ?? null)}
          />
        </div>
        <div>
          <Text strong>What to delete</Text>
          <div>
            <Checkbox checked={choice.files} onChange={toggle("files")}>
              Files and what was made from them
            </Checkbox>
            <Checkbox checked={choice.conversations} onChange={toggle("conversations")}>
              Conversations
            </Checkbox>
            <Checkbox checked={choice.facts} onChange={toggle("facts")}>
              Memory facts
            </Checkbox>
            <Checkbox checked={choice.accounts} onChange={toggle("accounts")}>
              Connected accounts of this project (a sign-in is revoked at its service)
            </Checkbox>
            <Checkbox checked={choice.audit} onChange={toggle("audit")}>
              Their id on Audit rows (replaced with a one-way stand-in; the rows stay)
            </Checkbox>
          </div>
        </div>
        <div>
          <Text strong>Reason</Text>
          <Input.TextArea
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            placeholder="For example: account closed, HR ticket 91"
            maxLength={ACCESS_REASON_MAX}
            showCount
            autoSize={{ minRows: 2, maxRows: 5 }}
            style={{ marginBottom: 20 }}
          />
          {reason && reason.trim().length < ACCESS_REASON_MIN ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              At least {ACCESS_REASON_MIN} characters.
            </Text>
          ) : null}
        </div>
        <Space>
          <Button
            danger
            icon={<DeleteOutlined />}
            disabled={Boolean(problem)}
            onClick={() => {
              remove.reset();
              setTyped("");
              setConfirming(true);
            }}
          >
            Delete…
          </Button>
          {problem && (person || reason) ? <Text type="secondary">{problem}.</Text> : null}
        </Space>
      </Space>

      <Modal
        open={confirming}
        title={`Delete all of ${name}'s data?`}
        okText="Delete and record"
        okButtonProps={{
          danger: true,
          icon: <DeleteOutlined />,
          disabled: !deleteAllConfirmed(typed, name) || Boolean(problem),
          loading: remove.isPending,
        }}
        onOk={() => remove.mutate()}
        onCancel={() => {
          setConfirming(false);
          remove.reset();
        }}
        destroyOnHidden
      >
        <Space orientation="vertical" size={12} style={{ width: "100%" }}>
          <Alert type="error" showIcon title={deleteAllConfirmation(name, projectId, choice)} />
          <div>
            <Text>
              Type <Text strong>{name}</Text> to confirm.
            </Text>
            <Input
              autoFocus
              aria-label="Type the person's name to confirm"
              value={typed}
              onChange={(e) => setTyped(e.target.value)}
              onPressEnter={() => {
                if (deleteAllConfirmed(typed, name) && !problem) remove.mutate();
              }}
            />
          </div>
          {remove.isError ? (
            <Alert type="error" showIcon title="The deletion failed" description={(remove.error as Error).message} />
          ) : null}
        </Space>
      </Modal>
    </Card>
  );
}
