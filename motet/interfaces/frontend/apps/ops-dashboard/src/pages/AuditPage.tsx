/**
 * Motet - Ops Dashboard - Audit Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Last Modified: 2026-11-13
 * Notes: The command audit record (GET /api/v1/audit), newest first.
 *        What a caller sees is decided by the API: a user their own
 *        commands, a tenant admin their tenant, a platform admin any
 *        tenant or every tenant under "All organizations".
 *        Activity › Audit. The time range is the one Activity's tabs share
 *        (the picker in the tab bar); the filters are a person picked by name or email
 *        (GET /api/v1/audit/principals), command type, status,
 *        conversation and task; "Load more" follows the API's keyset
 *        cursor. ?taskId= and ?commandType= in the URL open the page
 *        filtered to that task and command type, over any time unless the
 *        link names a range.
 *        People show by name from the page's ``principals`` map, with email
 *        and id on hover. Times are local and the column names the zone.
 *        A row's task link opens the task flow for an admin; for anyone
 *        else it narrows the page to that task's commands. "logs" opens the command's seat log
 *        lines on the Logs page, offered only on rows whose command can
 *        have lines (``may_have_log_lines``).
 *        A row of type api.platform_action is the platform changing
 *        something in this tenant: it is tagged "platform" with the
 *        request's method and route, and has no flow or logs.
 *        Every read of a person's content by someone else is an access row,
 *        with the reader, whose data (subject_id; ?subjectId= filters to
 *        one person), the basis and its case, and the reason.
 *        "Access to people's data" (?view=access, reads=exceptions) keeps
 *        the exceptions to privacy (a case, a reason, a support share, an
 *        approval, a review), filterable by person, reader, basis and case.
 *        "File activity" (?view=files, reads=files) keeps every open and
 *        download of a file by anyone but its owner, shared files included.
 *        "Credential reads" (?view=credentials, reads=credentials) keeps
 *        every read of a credential: each use of a person's lockbox entry
 *        (who, which entry, its kind, what used it, in which project) and
 *        a bundle's read of a vault row. It is filterable by person, entry
 *        and what used it; no row carries a value.
 *        ?grantId= filters to one case: in the access view, what was read
 *        under it; in the full record, also its opening, renewals and
 *        close (tagged "case"). Case names come from GET /api/v1/cases.
 *        A change to the organization's admin data access is tagged
 *        "privacy". The page refreshes every 10 seconds, so a row just
 *        recorded appears without a reload.
 *        In the full record an access row is tagged "access", names
 *        the person and the reason, and links to that person on the Memory
 *        page for a memory action and on the Conversations page for a
 *        conversation action (an open, export, delete or a search inside a
 *        case). Deleting all of a person's data reads "Deleted the data
 *        of" the person. A row of
 *        type memory.project_fact_* is a bundle's project fact written,
 *        approved or rejected (or an admin forgetting a bundle's facts):
 *        tagged "memory", it names the bundle (task id bundle:<name>) and
 *        the fact's id, kind, subject and state, never its text, and
 *        links to the Project facts tab.
 *        The worker column is shown to platform admins only. Links keep
 *        the page's scope in the URL.
 */
import { useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Alert, Button, Card, Input, Segmented, Select, Space, Table, Tag, Tooltip, Typography } from "antd";
import { AuditOutlined } from "@ant-design/icons";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import { getAuthHeaders, readHttpError } from "../api/http";
import { scopedPath, scopedUrl } from "../api/scope";
import {
  principalOptionLabel,
  searchPrincipals,
  type PrincipalLabel,
  type PrincipalLabels,
} from "../api/principals";
import { PrincipalName } from "../components/PrincipalName";
import { memoryActionLabel, projectFactAuditBundle } from "../api/memoryFacts";
import {
  ACCESS_BASES,
  accessActionLabel,
  accessActionOf,
  accessBasisLabel,
  accessItemKindLabel,
  accessSubjectLink,
  privacyChangeLabel,
} from "../api/accessRows";
import { fetchCases } from "../api/cases";
import { credentialRead, entryFilter, entryOfFilter, usedByFilter } from "../api/credentialReadRules";
import type { Scope } from "../hooks/useScope";
import { useActivityRange } from "../hooks/useActivityRange";
import { useRecordsRefetch } from "../hooks/useRecordsRefetch";
import { RANGE_PARAMS } from "../api/activityRange";

const { Title, Text } = Typography;

interface AuditPageProps {
  scope: Scope;
  authority: Authority;
}

interface AuditEvent {
  created_at: string;
  command_id: string;
  command_type?: string | null;
  status: string;
  tenant_id: string;
  principal_id?: string | null;
  project_id?: string | null;
  task_id?: string | null;
  conversation_id?: string | null;
  parent_command_id?: string | null;
  root_command_id?: string | null;
  worker_id?: string | null;
  agent_id?: string | null;
  model_provider?: string | null;
  model_name?: string | null;
  dispatched_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  duration_ms?: number | null;
  resume_epoch?: number | null;
  error_class?: string | null;
  recorded_by: string[];
  detail?: string | null;
  subject_id?: string | null;
  access_basis?: string | null;
  grant_id?: string | null;
  item_ref?: string | null;
  may_have_log_lines?: boolean;
}

interface AuditEventList {
  events: AuditEvent[];
  count: number;
  next_cursor?: string | null;
  tenant_id?: string | null;
  principal_id?: string | null;
  principals?: PrincipalLabels;
}

interface Filters {
  principal_id?: string;
  command_type?: string;
  status?: string;
  conversation_id?: string;
  task_id?: string;
  subject_id?: string;
  access_basis?: string;
  grant_id?: string;
  reads?: string;
  used_by?: string;
  since?: string;
  until?: string;
}

type View = "all" | "access" | "files" | "credentials";

/** The API's ``reads`` filter for each view of the record. */
const VIEW_READS: Record<View, string | undefined> = {
  all: undefined, access: "exceptions", files: "files", credentials: "credentials",
};

const STATUSES = ["dispatched", "started", "suspended", "completed", "failed", "cancelled"];
/** The API's row for a platform admin's change in this tenant (task_id is "METHOD /route"). */
const PLATFORM_ACTION_TYPE = "api.platform_action";

const STATUS_COLORS: Record<string, string> = {
  dispatched: "default",
  started: "processing",
  suspended: "purple",
  completed: "success",
  failed: "error",
  cancelled: "warning",
};

/** The viewer's time zone as the browser abbreviates it (e.g. "EDT"), else its IANA name. */
function localZoneLabel(): string {
  try {
    const part = new Intl.DateTimeFormat(undefined, { timeZoneName: "short" })
      .formatToParts(new Date())
      .find((p) => p.type === "timeZoneName");
    return part?.value || Intl.DateTimeFormat().resolvedOptions().timeZone || "local";
  } catch {
    return "local";
  }
}

async function fetchPage(scope: Scope, filters: Filters, cursor?: string): Promise<AuditEventList> {
  const response = await fetch(scopedUrl("/api/v1/audit", scope, { ...filters, limit: 50, cursor }), {
    headers: getAuthHeaders(),
  });
  if (!response.ok) throw await readHttpError(response);
  return response.json();
}

/** The command's seat log lines: from a minute before it was created to five after it finished. */
function logsLink(record: AuditEvent, scope: Scope) {
  const start = new Date(new Date(record.created_at).getTime() - 60_000);
  const endBase = record.finished_at ? new Date(record.finished_at) : new Date(record.created_at);
  const end = new Date(Math.min(endBase.getTime() + 300_000, Date.now()));
  return scopedPath("/activity/logs", scope, {
    commandId: record.command_id, since: start.toISOString(), until: end.toISOString(),
  });
}

function taskFlowLink(record: AuditEvent, scope: Scope) {
  if (!record.task_id) return null;
  // The task flow reads one organization: the row's, when none is selected.
  const rowScope = { ...scope, tenantId: scope.tenantId ?? record.tenant_id ?? null };
  return scopedPath("/task-flow", rowScope, { taskId: record.task_id, commandId: record.command_id });
}

export function AuditPage({ scope, authority }: AuditPageProps) {
  const [searchParams] = useSearchParams();
  const linkedTask = searchParams.get("taskId") || undefined;
  const linkedType = searchParams.get("commandType") || undefined;
  const linkedSubject = searchParams.get("subjectId") || undefined;
  const linkedGrant = searchParams.get("grantId") || undefined;
  const viewParam = searchParams.get("view");
  const initialView: View =
    viewParam === "access" || viewParam === "files" || viewParam === "credentials" ? viewParam : "all";
  const linked: Filters = {
    task_id: linkedTask, command_type: linkedType, subject_id: linkedSubject, grant_id: linkedGrant,
    reads: VIEW_READS[initialView],
  };
  const linkedAny = Boolean(linkedTask || linkedType || linkedSubject || linkedGrant);
  // A link to one task, type, person or case looks at any time unless it names a range.
  const { rangeId, resolve, setRange } = useActivityRange(linkedAny ? "all" : undefined);
  const rangeNamed = RANGE_PARAMS.some((name) => searchParams.has(name));
  useEffect(() => {
    if (linkedAny && !rangeNamed) setRange("all");
  }, [linkedAny, rangeNamed, setRange]);

  const [view, setView] = useState<View>(initialView);
  // The two views of reads of people's data; "Credential reads" has its own columns and filters.
  const reading = view === "access" || view === "files";
  const credentials = view === "credentials";
  const [draft, setDraft] = useState<Filters>(linked);
  const [filters, setFilters] = useState<Filters>(linked);
  const [personQuery, setPersonQuery] = useState("");
  const [picked, setPicked] = useState<PrincipalLabel | null>(null);
  const [subjectQuery, setSubjectQuery] = useState("");
  const [pickedSubject, setPickedSubject] = useState<PrincipalLabel | null>(null);
  const zone = useMemo(localZoneLabel, []);

  const { every } = useRecordsRefetch(["runs"], [["audit"]]);
  const query = useInfiniteQuery({
    queryKey: ["audit", scope.tenantId, scope.projectId, filters, rangeId],
    queryFn: ({ pageParam }) => {
      const { since, until } = resolve();
      return fetchPage(scope, { ...filters, since, until }, pageParam);
    },
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    // A row just recorded (an open, a case) appears without a reload.
    refetchInterval: every(10_000),
  });
  const rows = query.data?.pages.flatMap((page) => page.events) ?? [];
  const caseNames = useQuery({
    queryKey: ["cases", "list", scope.tenantId, scope.projectId],
    queryFn: () => fetchCases(scope),
    enabled: Boolean(scope.tenantId) && (authority.platformAdmin || authority.tenantAdmin),
    staleTime: 60_000,
    retry: false,
  });
  const caseName = (grantId?: string | null) =>
    grantId ? caseNames.data?.cases.find((c) => c.case_id === grantId)?.name ?? null : null;
  const labels: PrincipalLabels = Object.assign({}, ...(query.data?.pages.map((page) => page.principals ?? {}) ?? []));
  const limitedTo = query.data?.pages[0]?.principal_id;

  const people = useQuery({
    queryKey: ["audit-principals", scope.tenantId, personQuery],
    queryFn: () => searchPrincipals(scope, personQuery),
    staleTime: 60_000,
  });
  const personOptions = [...(people.data ?? [])];
  if (picked && !personOptions.some((p) => p.principal_id === picked.principal_id)) personOptions.unshift(picked);
  const subjects = useQuery({
    queryKey: ["audit-principals", scope.tenantId, subjectQuery],
    queryFn: () => searchPrincipals(scope, subjectQuery),
    staleTime: 60_000,
    enabled: reading,
  });
  const subjectOptions = [...(subjects.data ?? [])];
  if (pickedSubject && !subjectOptions.some((p) => p.principal_id === pickedSubject.principal_id)) {
    subjectOptions.unshift(pickedSubject);
  }

  const apply = (next: Filters = draft) => setFilters(next);

  /** Switch between the full record and the access views, keeping the window and the reader filter. */
  const changeView = (next: View) => {
    setView(next);
    const nextDraft: Filters = next === "credentials"
      ? { principal_id: draft.principal_id, reads: VIEW_READS[next],
          command_type: entryOfFilter(draft.command_type) ? draft.command_type : undefined, used_by: draft.used_by }
      : next !== "all"
      ? { principal_id: draft.principal_id, subject_id: draft.subject_id,
          command_type: entryOfFilter(draft.command_type) ? undefined : draft.command_type,
          grant_id: next === "files" ? undefined : draft.grant_id, reads: VIEW_READS[next] }
      : { principal_id: draft.principal_id, grant_id: draft.grant_id };
    setDraft(nextDraft);
    apply(nextDraft);
  };

  /** Narrow the page to one task's commands (any time). */
  const showTask = (taskId: string) => {
    const next = { ...draft, task_id: taskId };
    setDraft(next);
    setRange("all");
    apply(next);
  };

  const createdColumn = {
    title: `Created (${zone})`,
    dataIndex: "created_at",
    key: "created_at",
    width: 190,
    render: (value: string) => (
      <Tooltip title={`${new Date(value).toISOString().replace("T", " ").replace(/\.\d+Z$/, "")} UTC`}>
        {new Date(value).toLocaleString()}
      </Tooltip>
    ),
  };
  const organizationColumns = scope.tenantId ? [] : [{ title: "Organization", dataIndex: "tenant_id", key: "tenant_id", width: 120 }];

  /** The person's facts on Memory or conversations on Conversations, for an access row about them; else null. */
  const subjectLink = (record: AuditEvent) => {
    const link = accessSubjectLink(record, scope);
    return link ? <Link to={link.to}>{link.label}</Link> : null;
  };

  const credentialColumns = [
    createdColumn,
    ...organizationColumns,
    {
      title: "Person",
      dataIndex: "principal_id",
      key: "principal_id",
      width: 200,
      ellipsis: true,
      render: (id: string | null) => <PrincipalName id={id} labels={labels} />,
    },
    {
      title: "Credential",
      key: "credential",
      render: (_: unknown, record: AuditEvent) => {
        const read = credentialRead(record);
        if (!read) return <Text type="secondary">{record.command_type}</Text>;
        return (
          <Tooltip title={[record.command_type, record.detail].filter(Boolean).join(" · ")}>
            <Space size={4} wrap>
              <Text>{read.lockbox ? "Lockbox entry" : "Vault row"}</Text>
              <Text code>{read.what}</Text>
              {read.kind ? <Tag>{read.kind}</Tag> : null}
              {read.scope ? <Text type="secondary">{read.scope}</Text> : null}
            </Space>
          </Tooltip>
        );
      },
    },
    {
      title: "Used by",
      key: "used_by",
      width: 240,
      render: (_: unknown, record: AuditEvent) => <Text>{credentialRead(record)?.usedBy || "—"}</Text>,
    },
    { title: "Project", dataIndex: "project_id", key: "project_id", width: 140 },
    {
      title: "Task",
      key: "task",
      width: 110,
      render: (_: unknown, record: AuditEvent) => {
        const flow = taskFlowLink(record, scope);
        return flow && (authority.platformAdmin || authority.tenantAdmin)
          ? <Link to={flow}>task flow</Link> : <Text type="secondary">—</Text>;
      },
    },
  ];

  const accessColumns = [
    createdColumn,
    ...organizationColumns,
    {
      title: "Reader",
      dataIndex: "principal_id",
      key: "principal_id",
      width: 180,
      ellipsis: true,
      render: (id: string | null) => <PrincipalName id={id} labels={labels} />,
    },
    {
      title: "Whose data",
      dataIndex: "subject_id",
      key: "subject_id",
      width: 180,
      ellipsis: true,
      render: (id: string | null) => <PrincipalName id={id} labels={labels} />,
    },
    {
      title: "Action",
      key: "action",
      render: (_: unknown, record: AuditEvent) => (
        <Tooltip title={[record.command_type, record.item_ref].filter(Boolean).join(" · ")}>
          <Space size={4} wrap>
            <Text>{accessActionLabel(record.command_type)}</Text>
            {accessItemKindLabel(record.item_ref) ? <Tag>{accessItemKindLabel(record.item_ref)}</Tag> : null}
          </Space>
        </Tooltip>
      ),
    },
    {
      title: "Basis",
      key: "basis",
      width: 150,
      render: (_: unknown, record: AuditEvent) => (
        <Space size={4} wrap>
          <Tag color="volcano">{accessBasisLabel(record.access_basis)}</Tag>
          {record.grant_id ? (
            <Tooltip title={`Case ${record.grant_id}`}>
              {caseName(record.grant_id) ? (
                <Text>{caseName(record.grant_id)}</Text>
              ) : (
                <Text code>…{record.grant_id.slice(-5)}</Text>
              )}
            </Tooltip>
          ) : null}
        </Space>
      ),
    },
    {
      title: "Reason",
      dataIndex: "detail",
      key: "detail",
      ellipsis: true,
      render: (detail: string | null) => (detail ? <Text>{detail}</Text> : <Text type="secondary">—</Text>),
    },
    { title: "", key: "link", width: 110, render: (_: unknown, record: AuditEvent) => subjectLink(record) },
  ];

  const columns = [
    createdColumn,
    ...organizationColumns,
    {
      title: "Person",
      dataIndex: "principal_id",
      key: "principal_id",
      width: 180,
      ellipsis: true,
      render: (id: string | null) => <PrincipalName id={id} labels={labels} />,
    },
    {
      title: "Command",
      dataIndex: "command_type",
      key: "command_type",
      ellipsis: true,
      render: (type: string, record: AuditEvent) => {
        const memoryAction = memoryActionLabel(type);
        const factBundle = projectFactAuditBundle(record.task_id);
        if (memoryAction && factBundle) {
          return (
            <Space orientation="vertical" size={0} style={{ whiteSpace: "normal" }}>
              <Tooltip title={type}>
                <Space size={4} wrap>
                  <Tag color="geekblue">memory</Tag>
                  <Text>{memoryAction}</Text>
                  <Tag>{factBundle}</Tag>
                </Space>
              </Tooltip>
              {record.detail ? <Text type="secondary">{record.detail}</Text> : null}
            </Space>
          );
        }
        if (record.access_basis && record.subject_id) {
          return (
            <Space orientation="vertical" size={0} style={{ whiteSpace: "normal" }}>
              <Tooltip title={[type, record.item_ref].filter(Boolean).join(" · ")}>
                <Space size={4} wrap>
                  <Tag color="volcano">access</Tag>
                  <Text>{accessActionOf(type)}</Text>
                  <PrincipalName id={record.subject_id} labels={labels} />
                  <Tag>{accessBasisLabel(record.access_basis)}</Tag>
                </Space>
              </Tooltip>
              {record.detail ? <Text type="secondary">Reason: {record.detail}</Text> : null}
            </Space>
          );
        }
        const privacyChange = privacyChangeLabel(type);
        if (privacyChange) {
          const name = caseName(record.grant_id);
          return (
            <Space orientation="vertical" size={0} style={{ whiteSpace: "normal" }}>
              <Tooltip title={[type, record.grant_id ? `case ${record.grant_id}` : null].filter(Boolean).join(" · ")}>
                <Space size={4} wrap>
                  <Tag color="volcano">{record.grant_id ? "case" : "privacy"}</Tag>
                  <Text>{privacyChange}</Text>
                  {name ? <Tag>{name}</Tag> : null}
                </Space>
              </Tooltip>
              {record.detail ? <Text type="secondary">{record.detail}</Text> : null}
            </Space>
          );
        }
        return type === PLATFORM_ACTION_TYPE ? (
          <Tooltip title="A platform admin changed something in this organization">
            <Space size={4}>
              <Tag color="purple">platform</Tag>
              <Text>{record.task_id}</Text>
            </Space>
          </Tooltip>
        ) : (
          type
        );
      },
    },
    {
      title: "Agent · model",
      key: "agent_model",
      width: 180,
      ellipsis: true,
      render: (_: unknown, record: AuditEvent) => {
        const parts = [record.agent_id, record.model_name].filter(Boolean);
        if (!parts.length) return <Text type="secondary">—</Text>;
        const full = [record.agent_id, record.model_provider ? `${record.model_provider}/${record.model_name}` : record.model_name]
          .filter(Boolean)
          .join(" · ");
        return (
          <Tooltip title={full}>
            <Text style={{ fontSize: 12 }}>{parts.join(" · ")}</Text>
          </Tooltip>
        );
      },
    },
    {
      title: "Status",
      dataIndex: "status",
      key: "status",
      width: 120,
      render: (status: string, record: AuditEvent) => (
        <Space size={4}>
          <Tag color={STATUS_COLORS[status] ?? "default"}>{status}</Tag>
          {record.error_class ? (
            <Tooltip title={record.error_class}>
              <Text type="danger">!</Text>
            </Tooltip>
          ) : null}
        </Space>
      ),
    },
    ...(authority.platformAdmin
      ? [{ title: "Worker", dataIndex: "worker_id", key: "worker_id", width: 170, ellipsis: true }]
      : []),
    {
      title: "Duration",
      dataIndex: "duration_ms",
      key: "duration_ms",
      width: 100,
      render: (ms?: number | null) => (ms == null ? "" : `${ms} ms`),
    },
    {
      title: "Task",
      key: "task",
      width: 110,
      render: (_: unknown, record: AuditEvent) => {
        if (record.command_type === PLATFORM_ACTION_TYPE) {
          return null;
        }
        if (record.access_basis) {
          return subjectLink(record);
        }
        if (memoryActionLabel(record.command_type || "") && projectFactAuditBundle(record.task_id)) {
          return <Link to={scopedPath("/data/memory", scope, { tab: "project" })}>memory</Link>;
        }
        const flow = authority.platformAdmin || authority.tenantAdmin ? taskFlowLink(record, scope) : null;
        const taskId = record.task_id;
        return (
          <Space size={8}>
            {flow ? <Link to={flow}>flow</Link> : null}
            {!flow && taskId && filters.task_id !== taskId ? (
              <Tooltip title="Show this task's commands">
                <Button type="link" size="small" style={{ padding: 0, height: "auto" }} onClick={() => showTask(taskId)}>
                  task
                </Button>
              </Tooltip>
            ) : null}
            {record.may_have_log_lines ? <Link to={logsLink(record, scope)}>logs</Link> : null}
          </Space>
        );
      },
    },
  ];

  return (
    <div>
      <Title level={3}>
        <AuditOutlined /> Audit
      </Title>
      <Text type="secondary">
        {view === "access"
          ? "Every time someone read another person's private data in an exception to privacy (their files, memories, conversations, a call waiting for approval or an agent action record entry): who, whose, on what basis and why. Opening your own data, or a file shared with the project, is under File activity or not recorded."
          : view === "files"
          ? "Every time someone opened or downloaded a file that is not theirs, shared files included: who, whose file, which file and when. Opening your own files is not recorded."
          : view === "credentials"
          ? "Every read of a credential. A use of a person's lockbox entry names the person, the entry, its kind, what used it and the project; it is recorded when a tool starts for them, not on each call. No row holds a value, a token's last characters or an account name."
          : "Every command that ran: who it ran for, where, when and how it ended. Payloads and results are not recorded. Reads of a person's data by someone else are listed too, tagged \"access\"."}
      </Text>
      <div style={{ marginTop: 16 }}>
        <Segmented<View>
          value={view}
          onChange={changeView}
          options={[
            { value: "all", label: "All commands" },
            { value: "access", label: "Access to people's data" },
            { value: "files", label: "File activity" },
            { value: "credentials", label: "Credential reads" },
          ]}
        />
      </div>
      <Card style={{ marginTop: 16 }}>
        <Space wrap>
          <Select
            showSearch
            allowClear
            placeholder={reading ? "Reader (name or email)" : "Person (name or email)"}
            style={{ width: 260 }}
            filterOption={false}
            value={draft.principal_id}
            onSearch={setPersonQuery}
            loading={people.isFetching}
            notFoundContent={people.isError ? "Could not search people" : "No one matches"}
            options={personOptions.map((p) => ({ value: p.principal_id, label: principalOptionLabel(p) }))}
            onChange={(value?: string) => {
              setPicked(personOptions.find((p) => p.principal_id === value) ?? null);
              setDraft({ ...draft, principal_id: value || undefined });
            }}
          />
          {reading ? (
            <Select
              showSearch
              allowClear
              placeholder={view === "files" ? "Whose file (name or email)" : "Whose data (name or email)"}
              style={{ width: 260 }}
              filterOption={false}
              value={draft.subject_id}
              onSearch={setSubjectQuery}
              loading={subjects.isFetching}
              notFoundContent={subjects.isError ? "Could not search people" : "No one matches"}
              options={subjectOptions.map((p) => ({ value: p.principal_id, label: principalOptionLabel(p) }))}
              onChange={(value?: string) => {
                setPickedSubject(subjectOptions.find((p) => p.principal_id === value) ?? null);
                setDraft({ ...draft, subject_id: value || undefined });
              }}
            />
          ) : null}
          {view === "access" ? (
            <>
              <Select
                placeholder="Basis"
                allowClear
                style={{ width: 160 }}
                value={draft.access_basis}
                options={ACCESS_BASES.map((b) => ({ value: b, label: accessBasisLabel(b) }))}
                onChange={(value) => setDraft({ ...draft, access_basis: value || undefined })}
              />
            </>
          ) : null}
          {view !== "files" && !credentials ? (
            <Input
              placeholder="Case id"
              allowClear
              style={{ width: 200 }}
              value={draft.grant_id}
              onChange={(e) => setDraft({ ...draft, grant_id: e.target.value || undefined })}
            />
          ) : null}
          {credentials ? (
            <>
              <Input
                placeholder="Entry (github)"
                aria-label="Lockbox entry"
                allowClear
                style={{ width: 200 }}
                value={entryOfFilter(draft.command_type)}
                onChange={(e) => setDraft({ ...draft, command_type: entryFilter(e.target.value) })}
              />
              <Input
                placeholder="Used by (an MCP server's id)"
                aria-label="What used the entry"
                allowClear
                style={{ width: 240 }}
                value={(draft.used_by ?? "").replace(/^mcp:/, "")}
                onChange={(e) => setDraft({ ...draft, used_by: usedByFilter(e.target.value) })}
              />
            </>
          ) : (
          <Input
            placeholder="Command type"
            allowClear
            style={{ width: 220 }}
            value={draft.command_type}
            onChange={(e) => setDraft({ ...draft, command_type: e.target.value || undefined })}
          />
          )}
          {reading || credentials ? null : (
          <>
          <Select
            placeholder="Status"
            allowClear
            style={{ width: 150 }}
            value={draft.status}
            options={STATUSES.map((s) => ({ value: s, label: s }))}
            onChange={(value) => setDraft({ ...draft, status: value || undefined })}
          />
          <Input
            placeholder="Conversation"
            allowClear
            style={{ width: 200 }}
            value={draft.conversation_id}
            onChange={(e) => setDraft({ ...draft, conversation_id: e.target.value || undefined })}
          />
          <Input
            placeholder="Task"
            allowClear
            style={{ width: 200 }}
            value={draft.task_id}
            onChange={(e) => setDraft({ ...draft, task_id: e.target.value || undefined })}
          />
          </>
          )}
          <Button type="primary" onClick={() => apply()}>
            Apply
          </Button>
        </Space>
        {filters.grant_id ? (
          <div style={{ marginTop: 8 }}>
            <Text type="secondary">
              {view === "access" ? "Reads under case " : "Case "}
              <Text strong>{caseName(filters.grant_id) ?? filters.grant_id}</Text>
              {view === "access" ? "" : ": when it was opened, renewed and closed, and every read under it"}.{" "}
              <Link to={scopedPath("/privacy/cases", scope)}>All cases</Link>
            </Text>
          </div>
        ) : null}
        {limitedTo ? (
          <div style={{ marginTop: 8 }}>
            <Text type="secondary">
              Showing your own commands (<PrincipalName id={limitedTo} labels={labels} />).
            </Text>
          </div>
        ) : null}
      </Card>
      {query.isError ? (
        <Alert style={{ marginTop: 16 }} type="error" showIcon message={(query.error as Error).message} />
      ) : null}
      <Card style={{ marginTop: 16 }}>
        <Table
          rowKey={(record: AuditEvent) => `${record.tenant_id}:${record.command_id}:${record.created_at}`}
          columns={credentials ? credentialColumns : reading ? accessColumns : columns}
          dataSource={rows}
          loading={query.isLoading}
          pagination={false}
          size="small"
        />
        <div style={{ marginTop: 12, textAlign: "center" }}>
          {query.hasNextPage ? (
            <Button onClick={() => query.fetchNextPage()} loading={query.isFetchingNextPage}>
              Load more
            </Button>
          ) : rows.length ? (
            <Text type="secondary">{rows.length} rows, end of the record for these filters</Text>
          ) : null}
        </div>
      </Card>
    </div>
  );
}
