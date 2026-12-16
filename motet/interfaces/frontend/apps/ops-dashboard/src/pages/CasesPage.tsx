/**
 * Motet - Ops Dashboard - Cases Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-29
 *
 * Description:
 *     An organization's cases, for its admins (GET /api/v1/cases). A case is
 *     the reason an admin gives once for a piece of work: while it is open,
 *     the admin who opened it searches and opens the covered people's
 *     private files and conversations and reads their memories without
 *     being asked again, and each of those reads is recorded in Audit
 *     under the case.
 *
 *     - The list: open cases, then those ended in the last 30 days, with
 *       name, reason, who it covers (names from the list's ``principals``),
 *       who holds it, when it was opened and ends, and its status. "Yours"
 *       marks the caller's own cases.
 *     - Open case: a name, a reason (5 to 500 characters), the people it
 *       covers (picked by name or email) or everyone in the project chosen
 *       in the header, and how many days it lasts (7 by default, at most 30).
 *     - Search (the holder only, while the case is open and the setting is
 *       not off) searches the covered people's files or conversations
 *       (``CaseSearchDialog``): the query is recorded for each person
 *       searched, results carry no content, and Open on a result opens it
 *       under the case without asking for a reason.
 *     - Renew (the holder only) moves the end to a number of days from now;
 *       Close ends it now. Each of open, renew and close is recorded in
 *       Audit first; when that cannot be written nothing changes and the
 *       message shows.
 *     - Each case links to Audit's "Access to people's data" filtered to it
 *       (what was read under it) and to its full record (opened, renewed,
 *       closed, and the reads).
 *     - When the organization's admin data access is off, no case can be
 *       opened or renewed and open cases give no access; the page says so.
 *     - Diagnostics: a case may carry a diagnostics part, or be only that
 *       (opened under either setting): while it is open every command in
 *       its scope (the case's project, or the organization for named
 *       people) is recorded with its data and result sealed, kept 7 days
 *       after it ends. It has its own end (24 hours by default, at most
 *       168); its holder adds or renews it, any admin ends it, and closing
 *       the case ends it too.
 *
 * Dependencies:
 *     - @tanstack/react-query: the case list and the changes
 *     - ../api/cases: fetchCases, openCase, renewCase, closeCase and the case rules
 *     - ../api/principals: searchPrincipals for the people picker
 *     - ./CaseSearchDialog: search inside a case and open a result
 *
 * Usage:
 *     <Route path="/privacy/cases" element={<CasesPage scope={scope} authority={authority} ownTenantId={userTenantId} />} />
 *
 * Notes:
 *     - A tenant admin works in its own organization; a platform admin in
 *       the organization chosen in the header (a case opened by platform
 *       staff is listed on the organization's own page).
 *     - The list refreshes every 30 seconds, so a case that ends shows as
 *       ended without a reload.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import {
  Alert,
  Button,
  Checkbox,
  Empty,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Radio,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { FolderOpenOutlined, PlusOutlined, ReloadOutlined, SearchOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import { message } from "../antdApp";
import type { Scope } from "../hooks/useScope";
import { scopedPath } from "../api/scope";
import { principalOptionLabel, principalText, searchPrincipals, type PrincipalLabel } from "../api/principals";
import { PrincipalName } from "../components/PrincipalName";
import { CaseSearchDialog } from "./CaseSearchDialog";
import {
  ACCESS_REASON_MAX,
  CASE_DEFAULT_DAYS,
  CASE_MAX_DAYS,
  CASE_NAME_MAX,
  DIAGNOSTICS_DEFAULT_HOURS,
  DIAGNOSTICS_MAX_HOURS,
  caseAuditPath,
  caseCoverage,
  caseFormProblem,
  caseOpenBody,
  caseRecordPath,
  caseStatus,
  canSearchCase,
  closeCase,
  diagnosticsScope,
  diagnosticsStatus,
  endDiagnostics,
  fetchCases,
  openCase,
  parseAdminDataAccess,
  renewCase,
  renewDiagnostics,
  type CaseFormValues,
  type CaseView,
} from "../api/cases";
import { GUIDES, PageIntro } from "../components/PageIntro";

const { Title, Text, Paragraph } = Typography;

interface CasesPageProps {
  scope: Scope;
  authority: Authority;
  /** The signed-in principal's tenant (identity), for a tenant admin. */
  ownTenantId?: string | null;
}

const STATUS_TAGS: Record<string, { color: string; label: string }> = {
  open: { color: "green", label: "Open" },
  closed: { color: "default", label: "Closed" },
  ended: { color: "default", label: "Ended" },
};

function when(value?: string | null): string {
  return value ? new Date(value).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "—";
}

export function CasesPage({ scope, authority, ownTenantId }: CasesPageProps) {
  const tenantId = authority.platformAdmin ? scope.tenantId : ownTenantId || scope.tenantId;
  const caseScope: Scope = { tenantId, projectId: scope.projectId };
  const queryClient = useQueryClient();
  const [opening, setOpening] = useState(false);
  const [renewing, setRenewing] = useState<CaseView | null>(null);
  const [searching, setSearching] = useState<CaseView | null>(null);
  const [diagnosing, setDiagnosing] = useState<CaseView | null>(null);

  const list = useQuery({
    queryKey: ["cases", "list", tenantId, scope.projectId],
    queryFn: () => fetchCases(caseScope),
    enabled: Boolean(tenantId),
    refetchInterval: 30_000,
  });
  const labels = list.data?.principals ?? {};
  const off = parseAdminDataAccess(list.data?.admin_data_access) === "off";
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["cases"] });

  const close = useMutation({
    mutationFn: (c: CaseView) => closeCase(caseScope, c.case_id),
    onSuccess: (c) => {
      message.success(`Case "${c.name}" closed`);
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });

  const endDiag = useMutation({
    mutationFn: (c: CaseView) => endDiagnostics(caseScope, c.case_id),
    onSuccess: (c) => {
      message.success(`Diagnostics of "${c.name}" ended`);
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });

  if (!tenantId) {
    return (
      <div>
        <Title level={2}>
          <FolderOpenOutlined style={{ marginRight: 12 }} />
          Cases
        </Title>
        <Empty description="Choose an organization in the header to see its cases." />
      </div>
    );
  }

  const columns: ColumnsType<CaseView> = [
    {
      title: "Case",
      key: "name",
      render: (_: unknown, c: CaseView) => (
        <Space orientation="vertical" size={0} style={{ whiteSpace: "normal" }}>
          <Space size={4} wrap>
            <Text strong>{c.name}</Text>
            {c.yours ? <Tag color="blue">Yours</Tag> : null}
          </Space>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {c.reason}
          </Text>
        </Space>
      ),
    },
    {
      title: "Covers",
      key: "covers",
      width: 220,
      render: (_: unknown, c: CaseView) =>
        c.people.length ? (
          <Space size={[4, 0]} wrap>
            {c.people.map((id) => (
              <PrincipalName key={id} id={id} labels={labels} />
            ))}
          </Space>
        ) : (
          <Text>{caseCoverage(c, (id) => principalText(id, labels))}</Text>
        ),
    },
    {
      title: "Holder",
      dataIndex: "holder_id",
      key: "holder_id",
      width: 170,
      render: (id: string) => <PrincipalName id={id} labels={labels} />,
    },
    { title: "Opened", dataIndex: "starts_at", key: "starts_at", width: 170, render: (v: string) => when(v) },
    {
      title: "Ends",
      key: "ends",
      width: 170,
      render: (_: unknown, c: CaseView) => when(c.ended_at || c.ends_at),
    },
    {
      title: "Status",
      key: "status",
      width: 90,
      render: (_: unknown, c: CaseView) => {
        const tag = STATUS_TAGS[caseStatus(c)];
        return <Tag color={tag.color}>{tag.label}</Tag>;
      },
    },
    {
      title: "Diagnostics",
      key: "diagnostics",
      width: 200,
      render: (_: unknown, c: CaseView) => {
        const part = c.diagnostics;
        if (!part) return <Text type="secondary">—</Text>;
        const state = diagnosticsStatus(part);
        return (
          <Space orientation="vertical" size={0}>
            <Tag color={state === "recording" ? "orange" : "default"}>
              {state === "recording" ? `Recording until ${when(part.ends_at)}` : state === "ended" ? "Ended" : "Expired"}
            </Tag>
            <Text type="secondary" style={{ fontSize: 12 }}>{diagnosticsScope(part)}</Text>
          </Space>
        );
      },
    },
    {
      title: "",
      key: "actions",
      width: 320,
      render: (_: unknown, c: CaseView) => (
        <Space size={8} wrap>
          {c.open && c.yours ? (
            <Tooltip title={off ? "Admin data access is off: nothing can be searched" : "Search the covered people's files or conversations"}>
              <Button
                size="small"
                icon={<SearchOutlined />}
                disabled={!canSearchCase(c, list.data?.admin_data_access)}
                onClick={() => setSearching(c)}
              >
                Search…
              </Button>
            </Tooltip>
          ) : null}
          <Tooltip title="What was read under this case">
            <Link to={caseAuditPath(caseScope, c.case_id)}>Reads</Link>
          </Tooltip>
          <Tooltip title="When it was opened, renewed and closed, and every read under it">
            <Link to={caseRecordPath(caseScope, c.case_id)}>Record</Link>
          </Tooltip>
          {c.open && c.yours ? (
            <Tooltip title={off ? "Admin data access is off: a case cannot be renewed" : undefined}>
              <Button size="small" disabled={off} onClick={() => setRenewing(c)}>
                Renew…
              </Button>
            </Tooltip>
          ) : null}
          {c.yours && (c.open || c.diagnostics?.open) ? (
            <Tooltip title="Record every command in the case's scope for a number of hours (allowed even when admin data access is off)">
              <Button size="small" onClick={() => setDiagnosing(c)}>
                {c.diagnostics?.open ? "Renew diagnostics…" : "Add diagnostics…"}
              </Button>
            </Tooltip>
          ) : null}
          {c.diagnostics?.open ? (
            <Popconfirm
              title="End diagnostics now?"
              description="Recording more stops now. What was recorded is kept 7 days, then deleted. Ending is recorded in Audit."
              okText="End diagnostics"
              onConfirm={() => endDiag.mutate(c)}
            >
              <Button size="small" loading={endDiag.isPending && endDiag.variables?.case_id === c.case_id}>
                End diagnostics
              </Button>
            </Popconfirm>
          ) : null}
          {c.open || c.diagnostics?.open ? (
            <Popconfirm
              title={`Close "${c.name}"?`}
              description={
                c.yours
                  ? "It stops giving access now. Closing is recorded in Audit."
                  : "This case is another admin's. It stops giving access now; closing is recorded in Audit."
              }
              okText="Close case"
              onConfirm={() => close.mutate(c)}
            >
              <Button size="small" loading={close.isPending && close.variables?.case_id === c.case_id}>
                Close
              </Button>
            </Popconfirm>
          ) : null}
        </Space>
      ),
    },
  ];

  const cases = list.data?.cases ?? [];

  return (
    <div>
      <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
        <div
          className="page-header"
          style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 16, flexWrap: "wrap" }}
        >
          <div>
            <Title level={2}>
              <FolderOpenOutlined style={{ marginRight: 12 }} />
              Cases
            </Title>
            <Text type="secondary">{tenantId}</Text>
          </div>
          <Space wrap>
            <Button icon={<ReloadOutlined />} loading={list.isFetching} onClick={() => void list.refetch()}>
              Refresh
            </Button>
            <Tooltip title={off ? "Admin data access is off: only a diagnostics case can be opened" : undefined}>
              <Button type="primary" icon={<PlusOutlined />} disabled={!list.data} onClick={() => setOpening(true)}>
                Open case
              </Button>
            </Tooltip>
          </Space>
        </div>

        <PageIntro guide={GUIDES.privacy}>
          A case lets you read the people it covers for one piece of work without a reason each time. Only you read
          under your cases.
        </PageIntro>

        {off ? (
          <Alert
            type="info"
            showIcon
            title="Admin access to people's data is off in this organization"
            description={
              <span>
                No case can be opened or renewed, and open cases give no access: nobody but the person reads their
                private files, conversations or memories. An admin changes this on{" "}
                <Link to={scopedPath("/privacy", caseScope)}>Privacy</Link>.
              </span>
            }
          />
        ) : null}

        {list.isError ? (
          <Alert type="error" showIcon title="Could not load the cases" description={(list.error as Error).message} />
        ) : null}

        <Table<CaseView>
          rowKey="case_id"
          size="small"
          columns={columns}
          dataSource={cases}
          loading={list.isLoading}
          pagination={{ pageSize: 50, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No open or recent cases" /> }}
        />
      </Space>

      <OpenCaseDialog
        open={opening}
        scope={caseScope}
        off={off}
        onCancel={() => setOpening(false)}
        onOpened={(c) => {
          setOpening(false);
          message.success(`Case "${c.name}" opened`);
          void refresh();
        }}
      />
      <CaseSearchDialog target={searching} scope={caseScope} onClose={() => setSearching(null)} />
      <DiagnosticsDialog
        target={diagnosing}
        scope={caseScope}
        onCancel={() => setDiagnosing(null)}
        onDone={(c) => {
          setDiagnosing(null);
          message.success(`"${c.name}" records diagnostics until ${when(c.diagnostics?.ends_at)}`);
          void refresh();
        }}
      />
      <RenewCaseDialog
        target={renewing}
        scope={caseScope}
        onCancel={() => setRenewing(null)}
        onRenewed={(c) => {
          setRenewing(null);
          message.success(`Case "${c.name}" now ends ${when(c.ends_at)}`);
          void refresh();
        }}
      />
    </div>
  );
}

interface OpenCaseDialogProps {
  open: boolean;
  scope: Scope;
  /** The organization's admin data access is off: only a diagnostics part can be opened. */
  off: boolean;
  onCancel: () => void;
  onOpened: (c: CaseView) => void;
}

function OpenCaseDialog({ open, scope, off, onCancel, onOpened }: OpenCaseDialogProps) {
  const [values, setValues] = useState<CaseFormValues>({ covers: "people", people: [], days: CASE_DEFAULT_DAYS });
  const [personQuery, setPersonQuery] = useState("");
  const [picked, setPicked] = useState<PrincipalLabel[]>([]);
  const people = useQuery({
    queryKey: ["audit-principals", scope.tenantId, personQuery],
    queryFn: () => searchPrincipals(scope, personQuery),
    staleTime: 60_000,
    enabled: open,
  });
  const options = [...(people.data ?? [])];
  for (const p of picked) if (!options.some((o) => o.principal_id === p.principal_id)) options.unshift(p);

  const form: CaseFormValues = { ...values, projectId: scope.projectId, access: off ? false : values.access };
  const problem = caseFormProblem(form);
  const opener = useMutation({
    mutationFn: () => openCase(scope, caseOpenBody(form)),
    onSuccess: (c) => {
      setValues({ covers: "people", people: [], days: CASE_DEFAULT_DAYS });
      setPicked([]);
      onOpened(c);
    },
  });
  const set = (patch: Partial<CaseFormValues>) => setValues((current) => ({ ...current, ...patch }));

  return (
    <Modal
      open={open}
      title="Open a case"
      okText="Open and record"
      okButtonProps={{ disabled: Boolean(problem), loading: opener.isPending }}
      onOk={() => opener.mutate()}
      onCancel={() => {
        opener.reset();
        onCancel();
      }}
      destroyOnHidden
      width={620}
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <Paragraph type="secondary" style={{ margin: 0 }}>
          The case and its reason are recorded in Audit, and so is every search you run, file or conversation you
          open and memory you read under it.
          Members are not told of each case; they are told the organization's setting.
        </Paragraph>
        <div>
          <Text strong>Name</Text>
          <Input
            autoFocus
            value={values.name}
            maxLength={CASE_NAME_MAX}
            placeholder="For example: Departure hand-over, Ada"
            onChange={(e) => set({ name: e.target.value })}
          />
        </div>
        <div>
          <Text strong>Reason</Text>
          <Input.TextArea
            value={values.reason}
            maxLength={ACCESS_REASON_MAX}
            showCount
            autoSize={{ minRows: 2, maxRows: 5 }}
            placeholder="For example: HR ticket 88, the files Ada worked on are to be handed over to her team"
            onChange={(e) => set({ reason: e.target.value })}
            style={{ marginBottom: 20 }}
          />
        </div>
        <div>
          <Text strong>Covers</Text>
          <div>
            <Radio.Group value={values.covers} onChange={(e) => set({ covers: e.target.value })}>
              <Radio value="people">Named people</Radio>
              <Radio value="project" disabled={!scope.projectId}>
                Everyone in {scope.projectId ? `project ${scope.projectId}` : "a project"}
              </Radio>
            </Radio.Group>
          </div>
          {!scope.projectId ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              To cover everyone in a project, choose the project in the header first.
            </Text>
          ) : null}
          {values.covers === "people" ? (
            <Select
              mode="multiple"
              showSearch
              style={{ width: "100%", marginTop: 8 }}
              placeholder="Search people by name or email"
              filterOption={false}
              value={values.people}
              onSearch={setPersonQuery}
              loading={people.isFetching}
              notFoundContent={people.isError ? "Could not search people" : "No one matches"}
              options={options.map((p) => ({ value: p.principal_id, label: principalOptionLabel(p) }))}
              onChange={(ids: string[]) => {
                set({ people: ids });
                setPicked(options.filter((p) => ids.includes(p.principal_id)));
              }}
            />
          ) : null}
        </div>
        <div>
          <Text strong>Lasts</Text>
          <div>
            <InputNumber
              min={1}
              max={CASE_MAX_DAYS}
              precision={0}
              value={values.days}
              onChange={(days) => set({ days: days ?? null })}
              suffix="days"
            />{" "}
            <Text type="secondary">At most {CASE_MAX_DAYS}; you can renew it.</Text>
          </div>
        </div>
        <div>
          <Text strong>Parts</Text>
          <div>
            <Checkbox
              checked={!off && values.access !== false}
              disabled={off}
              onChange={(e) => set({ access: e.target.checked })}
            >
              Access: open the covered people's private files, conversations and memories
            </Checkbox>
            {off ? (
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  Admin data access is off in this organization: a case records diagnostics only.
                </Text>
              </div>
            ) : null}
          </div>
          <div style={{ marginTop: 4 }}>
            <Checkbox
              checked={values.diagnosticsHours != null}
              onChange={(e) => set({ diagnosticsHours: e.target.checked ? DIAGNOSTICS_DEFAULT_HOURS : null })}
            >
              Diagnostics: record every command in{" "}
              {values.covers === "project" && scope.projectId ? `project ${scope.projectId}` : "the organization"}
            </Checkbox>
            {values.diagnosticsHours != null ? (
              <InputNumber
                min={1}
                max={DIAGNOSTICS_MAX_HOURS}
                precision={0}
                value={values.diagnosticsHours}
                onChange={(hours) => set({ diagnosticsHours: hours ?? null })}
                suffix="hours"
              />
            ) : null}
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                Each command's data and result are kept sealed until 7 days after it ends; reading them still needs
                access. Allowed whatever the organization's setting.
              </Text>
            </div>
          </div>
        </div>
        {problem && (values.name || values.reason) ? <Text type="secondary">{problem}.</Text> : null}
        {opener.isError ? (
          <Alert type="error" showIcon title="The case was not opened" description={(opener.error as Error).message} />
        ) : null}
      </Space>
    </Modal>
  );
}

interface RenewCaseDialogProps {
  target: CaseView | null;
  scope: Scope;
  onCancel: () => void;
  onRenewed: (c: CaseView) => void;
}

function RenewCaseDialog({ target, scope, onCancel, onRenewed }: RenewCaseDialogProps) {
  const [days, setDays] = useState<number | null>(CASE_DEFAULT_DAYS);
  const valid = days !== null && Number.isInteger(days) && days >= 1 && days <= CASE_MAX_DAYS;
  const renew = useMutation({
    mutationFn: () => renewCase(scope, target?.case_id ?? "", days ?? CASE_DEFAULT_DAYS),
    onSuccess: (c) => {
      setDays(CASE_DEFAULT_DAYS);
      onRenewed(c);
    },
  });
  return (
    <Modal
      open={Boolean(target)}
      title={target ? `Renew "${target.name}"` : "Renew"}
      okText="Renew and record"
      okButtonProps={{ disabled: !valid, loading: renew.isPending }}
      onOk={() => renew.mutate()}
      onCancel={() => {
        renew.reset();
        onCancel();
      }}
      destroyOnHidden
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <Text>
          It now ends {when(target?.ends_at)}. Renewing moves the end to a number of days from now and is recorded in
          Audit.
        </Text>
        <div>
          <InputNumber min={1} max={CASE_MAX_DAYS} precision={0} value={days} onChange={setDays} suffix="days" />{" "}
          <Text type="secondary">from now (at most {CASE_MAX_DAYS})</Text>
        </div>
        {renew.isError ? (
          <Alert type="error" showIcon title="The case was not renewed" description={(renew.error as Error).message} />
        ) : null}
      </Space>
    </Modal>
  );
}

interface DiagnosticsDialogProps {
  target: CaseView | null;
  scope: Scope;
  onCancel: () => void;
  onDone: (c: CaseView) => void;
}

function DiagnosticsDialog({ target, scope, onCancel, onDone }: DiagnosticsDialogProps) {
  const [hours, setHours] = useState<number | null>(DIAGNOSTICS_DEFAULT_HOURS);
  const valid = hours !== null && Number.isInteger(hours) && hours >= 1 && hours <= DIAGNOSTICS_MAX_HOURS;
  const run = useMutation({
    mutationFn: () => renewDiagnostics(scope, target?.case_id ?? "", hours ?? DIAGNOSTICS_DEFAULT_HOURS),
    onSuccess: (c) => {
      setHours(DIAGNOSTICS_DEFAULT_HOURS);
      onDone(c);
    },
  });
  const renewing = Boolean(target?.diagnostics?.open);
  return (
    <Modal
      open={Boolean(target)}
      title={target ? `${renewing ? "Renew" : "Add"} diagnostics: "${target.name}"` : "Diagnostics"}
      okText={renewing ? "Renew and record" : "Start and record"}
      okButtonProps={{ disabled: !valid, loading: run.isPending }}
      onOk={() => run.mutate()}
      onCancel={() => {
        run.reset();
        onCancel();
      }}
      destroyOnHidden
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <Text>
          Every command in{" "}
          {target?.project_id ? `project ${target.project_id}` : "the organization"} is recorded with its data and
          result sealed, kept until 7 days after diagnostics ends. Reading them still needs access. This is recorded in
          Audit.
        </Text>
        <div>
          <InputNumber min={1} max={DIAGNOSTICS_MAX_HOURS} precision={0} value={hours} onChange={setHours} suffix="hours" />{" "}
          <Text type="secondary">from now (at most {DIAGNOSTICS_MAX_HOURS})</Text>
        </div>
        {run.isError ? (
          <Alert type="error" showIcon title="Diagnostics did not change" description={(run.error as Error).message} />
        ) : null}
      </Space>
    </Modal>
  );
}
