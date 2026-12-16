/**
 * Motet - Ops Dashboard - Agent actions Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-29
 *
 * Description:
 *     The action record: what the organization's agents did, one entry per
 *     tool call and one per turn. Two parts, each a tab of its own entry:
 *     ``entries`` (Activity › Agent actions) and ``settings`` (Oversight ›
 *     Action record: where it is kept and who reviews it).
 *
 *     - Entries (GET /api/v1/action-record/entries), over the time range
 *       Activity's tabs share: when, who, the agent,
 *       the tool and the system it reached, the outcome, the approval it ran
 *       under. An admin sees the organization's, a reviewer the projects
 *       they review, a member their own. Open reads the entry's content (a
 *       call's arguments and result, a turn's message and reply) through
 *       the access check: a reviewer's read and an admin's read (with a
 *       reason, or inside a case) are recorded in Audit. ``?conversation=``
 *       shows one conversation's entries (the Checks page links a flag here).
 *     - Where it is kept (admins; GET /api/v1/action-record/scopes): the
 *       organization, a project or an agent, and for how many days (7 to
 *       365). Turn on and Turn off write an Audit row first.
 *     - Reviewers (admins; GET /api/v1/action-record/reviewers): members who
 *       read the record in a project or for an agent without a case. Only
 *       under the organization's with_reason setting.
 *
 * Dependencies:
 *     - @tanstack/react-query: the lists and the changes
 *     - ../api/actionRecord: the calls and their pure rules
 *     - ../api/principals: searchPrincipals for the reviewer picker
 *
 * Usage:
 *     <ActionRecordPage part="entries" scope={scope} authority={authority} ownTenantId={userTenantId} />
 *     <ActionRecordPage part="settings" scope={scope} authority={authority} ownTenantId={userTenantId} />
 *
 * Notes:
 *     - Under off, entries keep their clear part only (no content to open)
 *       and reviewers cannot be assigned.
 */
import { useState, useEffect } from "react";
import { Alert, Button, Empty, Input, InputNumber, Modal, Popconfirm, Select, Space, Table, Tag, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { EyeOutlined, PlusOutlined, ReloadOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import type { Authority } from "@motet/ui-common";
import { message } from "../antdApp";
import type { Scope } from "../hooks/useScope";
import { useActivityRange } from "../hooks/useActivityRange";
import { useRecordsRefetch } from "../hooks/useRecordsRefetch";
import { principalOptionLabel, searchPrincipals, type PrincipalLabel } from "../api/principals";
import { PrincipalName } from "../components/PrincipalName";
import { ruleWhere } from "../api/oversight";
import {
  BASIS_LABELS,
  DEFAULT_RETENTION_DAYS,
  MAX_RETENTION_DAYS,
  MIN_RETENTION_DAYS,
  addRecordScope,
  assignReviewer,
  entryWhat,
  fetchActionEntries,
  fetchRecordScopes,
  fetchReviewers,
  nextBefore,
  openActionEntry,
  removeRecordScope,
  removeReviewer,
  retentionProblem,
  type ActionEntry,
  type ActionEntryDetail,
  type RecordScope,
  type Reviewer,
} from "../api/actionRecord";

const { Title, Text, Paragraph } = Typography;
const PAGE = 50;
const STATUS_COLORS: Record<string, string> = { completed: "green", failed: "red", cancelled: "default" };

interface ActionRecordPageProps {
  /** The entries (Activity), or where the record is kept and who reviews it (Oversight). */
  part: "entries" | "settings";
  scope: Scope;
  authority: Authority;
  ownTenantId?: string | null;
}

export function ActionRecordPage({ part, scope, authority, ownTenantId }: ActionRecordPageProps) {
  const admin = authority.tenantAdmin || authority.platformAdmin;
  const tenantId = authority.platformAdmin ? scope.tenantId : ownTenantId || scope.tenantId;
  const orgScope: Scope = { tenantId, projectId: scope.projectId };
  const queryClient = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const conversation = searchParams.get("conversation");
  const [person, setPerson] = useState("");
  const [cursors, setCursors] = useState<string[]>([]);
  const [opening, setOpening] = useState<ActionEntry | null>(null);
  const [turningOn, setTurningOn] = useState(false);
  const [assigning, setAssigning] = useState(false);
  const { rangeId, resolve } = useActivityRange();
  // A new range starts again from its newest page.
  useEffect(() => setCursors([]), [rangeId]);
  const before = cursors.length ? cursors[cursors.length - 1] : null;
  useRecordsRefetch(["actions"], [["action-record", "entries"]]);
  useRecordsRefetch(["policy"], [["action-record", "scopes"], ["action-record", "reviewers"]]);

  const entries = useQuery({
    queryKey: ["action-record", "entries", tenantId, scope.projectId, person, conversation, before, rangeId],
    queryFn: () => {
      // The first page ends where the range does; older pages follow the cursor.
      const { since, until } = resolve();
      return fetchActionEntries(orgScope, {
        principalId: person.trim() || null, conversationId: conversation, before: before ?? until, since, limit: PAGE,
      });
    },
    enabled: Boolean(tenantId) && part === "entries",
  });
  const settings = part === "settings" && admin;
  const scopes = useQuery({
    queryKey: ["action-record", "scopes", tenantId],
    queryFn: () => fetchRecordScopes(orgScope),
    enabled: Boolean(tenantId) && settings,
  });
  const reviewers = useQuery({
    queryKey: ["action-record", "reviewers", tenantId],
    queryFn: () => fetchReviewers(orgScope),
    enabled: Boolean(tenantId) && settings,
  });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["action-record"] });
  const labels = {
    ...(entries.data?.principals ?? {}),
    ...(scopes.data?.principals ?? {}),
    ...(reviewers.data?.principals ?? {}),
  };
  const off = scopes.data?.admin_data_access === "off";

  const turnOff = useMutation({
    mutationFn: (s: RecordScope) => removeRecordScope(orgScope, s.scope_id),
    onSuccess: () => {
      message.success("Action record turned off there");
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });
  const unassign = useMutation({
    mutationFn: (r: Reviewer) => removeReviewer(orgScope, r.grant_id),
    onSuccess: () => {
      message.success("Reviewer removed");
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });

  const header = (
    <Title level={2}>
      <EyeOutlined style={{ marginRight: 12 }} />
      {part === "entries" ? "Agent actions" : "Action record"}
    </Title>
  );
  if (!tenantId) {
    return (
      <div>
        {header}
        <Empty description="Choose an organization in the header to see its agents' actions." />
      </div>
    );
  }

  const entryColumns: ColumnsType<ActionEntry> = [
    { title: "When", key: "when", render: (_: unknown, e: ActionEntry) => new Date(e.created_at).toLocaleString() },
    { title: "Person", key: "who", render: (_: unknown, e: ActionEntry) => <PrincipalName id={e.principal_id} labels={labels} /> },
    { title: "Agent", key: "agent", render: (_: unknown, e: ActionEntry) => <Text code>{e.agent_id || "—"}</Text> },
    { title: "What", key: "what", render: (_: unknown, e: ActionEntry) => entryWhat(e) },
    {
      title: "Outcome",
      key: "status",
      render: (_: unknown, e: ActionEntry) => (
        <Space size={4}>
          <Tag color={STATUS_COLORS[e.status] ?? "default"}>{e.status || "—"}</Tag>
          {e.error_class ? <Text type="secondary">{e.error_class}</Text> : null}
        </Space>
      ),
    },
    {
      title: "Approval",
      key: "approval",
      render: (_: unknown, e: ActionEntry) => (e.approval_id ? <Tag color="gold">Approved</Tag> : <Text type="secondary">—</Text>),
    },
    { title: "Project", key: "project", render: (_: unknown, e: ActionEntry) => e.project_id },
    {
      title: "",
      key: "open",
      render: (_: unknown, e: ActionEntry) =>
        e.content_kept ? (
          <Button size="small" onClick={() => setOpening(e)}>
            Open
          </Button>
        ) : (
          <Text type="secondary">No content kept</Text>
        ),
    },
  ];

  const scopeColumns: ColumnsType<RecordScope> = [
    { title: "Where", key: "where", render: (_: unknown, s: RecordScope) => ruleWhere(s) },
    { title: "Kept", key: "kept", render: (_: unknown, s: RecordScope) => `${s.retention_days} days` },
    { title: "Turned on by", key: "by", render: (_: unknown, s: RecordScope) => <PrincipalName id={s.created_by} labels={labels} /> },
    {
      title: "",
      key: "actions",
      render: (_: unknown, s: RecordScope) => (
        <Popconfirm
          title="Stop recording there? Entries already kept stay until their retention."
          okText="Turn off"
          onConfirm={() => turnOff.mutate(s)}
        >
          <Button size="small">Turn off</Button>
        </Popconfirm>
      ),
    },
  ];

  const reviewerColumns: ColumnsType<Reviewer> = [
    { title: "Reviewer", key: "who", render: (_: unknown, r: Reviewer) => <PrincipalName id={r.principal_id} labels={labels} /> },
    { title: "Where", key: "where", render: (_: unknown, r: Reviewer) => ruleWhere(r) },
    { title: "Assigned by", key: "by", render: (_: unknown, r: Reviewer) => <PrincipalName id={r.assigned_by} labels={labels} /> },
    {
      title: "",
      key: "actions",
      render: (_: unknown, r: Reviewer) => (
        <Popconfirm title="Remove this reviewer?" okText="Remove" onConfirm={() => unassign.mutate(r)}>
          <Button size="small">Remove</Button>
        </Popconfirm>
      ),
    },
  ];

  const page = entries.data?.entries ?? [];
  const next = nextBefore(page, PAGE);

  return (
    <div>
      <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
        <div
          className="page-header"
          style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 16, flexWrap: "wrap" }}
        >
          <div>
            {header}
            <Text type="secondary">{tenantId}</Text>
          </div>
          <Space wrap>
            {part === "entries" ? (
            <Input
              allowClear
              style={{ width: 220 }}
              placeholder="Person id"
              value={person}
              onChange={(e) => {
                setPerson(e.target.value);
                setCursors([]);
              }}
            />
            ) : null}
            <Button icon={<ReloadOutlined />} loading={entries.isFetching || scopes.isFetching} onClick={() => void refresh()}>
              Refresh
            </Button>
          </Space>
        </div>
        {part === "entries" ? (
          <>
        <Paragraph type="secondary" style={{ marginBottom: 0, maxWidth: 820 }}>
          What your organization's agents did where the action record is on: one entry per tool call and one per turn.
          The list shows what happened; opening an entry reads what was sent and returned, and a reviewer's or an admin's
          read is recorded in Audit and shown to the person.
        </Paragraph>
        {conversation ? (
          <Alert
            type="info"
            showIcon
            title={`Showing one conversation's entries (${conversation})`}
            action={
              <Button size="small" onClick={() => { searchParams.delete("conversation"); setSearchParams(searchParams); setCursors([]); }}>
                Show all
              </Button>
            }
          />
        ) : null}
        {entries.isError ? (
          <Alert type="error" showIcon title="Could not load the entries" description={(entries.error as Error).message} />
        ) : null}
        <Table<ActionEntry>
          rowKey="entry_id"
          size="small"
          columns={entryColumns}
          dataSource={page}
          loading={entries.isLoading}
          pagination={false}
          locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No entries" /> }}
        />
        <Space>
          <Button disabled={!cursors.length} onClick={() => setCursors(cursors.slice(0, -1))}>
            Newer
          </Button>
          <Button disabled={!next} onClick={() => next && setCursors([...cursors, next])}>
            Older
          </Button>
        </Space>
          </>
        ) : null}

        {settings ? (
          <>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 16, flexWrap: "wrap" }}>
              <Title level={4} style={{ margin: 0 }}>
                Where it is kept
              </Title>
              <Button icon={<PlusOutlined />} onClick={() => setTurningOn(true)}>
                Turn on
              </Button>
            </div>
            <Paragraph type="secondary" style={{ marginBottom: 0, maxWidth: 820 }}>
              Off until you turn it on.
              {off ? " Admin data access is off, so entries keep what was done, not what was said." : null}
            </Paragraph>
            <Table<RecordScope>
              rowKey="scope_id"
              size="small"
              columns={scopeColumns}
              dataSource={scopes.data?.scopes ?? []}
              loading={scopes.isLoading}
              pagination={false}
              locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="Off everywhere" /> }}
            />

            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 16, flexWrap: "wrap" }}>
              <Title level={4} style={{ margin: 0 }}>
                Reviewers
              </Title>
              <Button icon={<PlusOutlined />} disabled={off} onClick={() => setAssigning(true)}>
                Assign reviewer
              </Button>
            </div>
            <Paragraph type="secondary" style={{ marginBottom: 0, maxWidth: 820 }}>
              {off
                ? "Admin data access is off, so reviewers open nothing."
                : "Reviewers read entries in their project or for their agent without a case; each read is recorded."}
            </Paragraph>
            <Table<Reviewer>
              rowKey="grant_id"
              size="small"
              columns={reviewerColumns}
              dataSource={reviewers.data?.reviewers ?? []}
              loading={reviewers.isLoading}
              pagination={false}
              locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No reviewers" /> }}
            />
          </>
        ) : null}
      </Space>

      <OpenEntryDialog entry={opening} scope={orgScope} admin={admin} labels={labels} onClose={() => setOpening(null)} />
      <TurnOnDialog open={turningOn} scope={orgScope} onClose={() => setTurningOn(false)} onDone={() => void refresh()} />
      <AssignReviewerDialog open={assigning} scope={orgScope} onClose={() => setAssigning(false)} onDone={() => void refresh()} />
    </div>
  );
}

function OpenEntryDialog({
  entry,
  scope,
  admin,
  labels,
  onClose,
}: {
  entry: ActionEntry | null;
  scope: Scope;
  admin: boolean;
  labels: Record<string, PrincipalLabel>;
  onClose: () => void;
}) {
  const [reason, setReason] = useState("");
  const [detail, setDetail] = useState<ActionEntryDetail | null>(null);
  const opener = useMutation({
    mutationFn: () => openActionEntry(scope, entry?.entry_id ?? "", reason.trim()),
    onSuccess: setDetail,
  });
  const close = () => {
    setReason("");
    setDetail(null);
    opener.reset();
    onClose();
  };
  return (
    <Modal open={Boolean(entry)} title={entry ? entryWhat(entry) : ""} footer={null} onCancel={close} destroyOnHidden width={720}>
      {entry ? (
        <Space orientation="vertical" size={12} style={{ width: "100%" }}>
          <Text type="secondary">
            <PrincipalName id={entry.principal_id} labels={labels} /> · {entry.agent_id} · {new Date(entry.created_at).toLocaleString()}
          </Text>
          {detail ? (
            <>
              <Tag>{BASIS_LABELS[detail.basis] ?? detail.basis}</Tag>
              <div>
                <Text strong>{entry.tool_name ? "Arguments" : "Message"}</Text>
                <pre style={{ whiteSpace: "pre-wrap", maxHeight: 240, overflow: "auto" }}>{JSON.stringify(detail.data, null, 2)}</pre>
              </div>
              <div>
                <Text strong>{entry.tool_name ? "Result" : "Reply"}</Text>
                <pre style={{ whiteSpace: "pre-wrap", maxHeight: 320, overflow: "auto" }}>{JSON.stringify(detail.outcome, null, 2)}</pre>
              </div>
            </>
          ) : (
            <>
              <Paragraph style={{ marginBottom: 0 }}>
                Opening reads what was sent and returned. Unless it is your own, the read is recorded in Audit and the person
                can see it.
              </Paragraph>
              {admin ? (
                <Input.TextArea
                  value={reason}
                  maxLength={500}
                  rows={2}
                  placeholder="Reason (5 to 500 characters), unless a case or a reviewer role covers this entry"
                  onChange={(e) => setReason(e.target.value)}
                />
              ) : null}
              {opener.isError ? <Alert type="error" showIcon title={(opener.error as Error).message} /> : null}
              <Button type="primary" loading={opener.isPending} onClick={() => opener.mutate()}>
                Open and record
              </Button>
            </>
          )}
        </Space>
      ) : null}
    </Modal>
  );
}

interface DialogProps {
  open: boolean;
  scope: Scope;
  onClose: () => void;
  onDone: () => void;
}

function TurnOnDialog({ open, scope, onClose, onDone }: DialogProps) {
  const [project, setProject] = useState("");
  const [agent, setAgent] = useState("");
  const [days, setDays] = useState<number | null>(DEFAULT_RETENTION_DAYS);
  const problem = retentionProblem(days);
  const adder = useMutation({
    mutationFn: () =>
      addRecordScope(scope, { project_id: project.trim() || null, agent_id: agent.trim() || null, retention_days: days ?? 0 }),
    onSuccess: () => {
      message.success("Action record turned on");
      setProject("");
      setAgent("");
      onDone();
      onClose();
    },
  });
  return (
    <Modal
      open={open}
      title="Turn the action record on"
      okText="Turn on and record"
      okButtonProps={{ disabled: Boolean(problem), loading: adder.isPending }}
      onOk={() => adder.mutate()}
      onCancel={() => {
        adder.reset();
        onClose();
      }}
      destroyOnHidden
      width={560}
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <div>
          <Text strong>Project</Text>
          <Input value={project} placeholder={scope.projectId ?? "Every project"} onChange={(e) => setProject(e.target.value)} />
        </div>
        <div>
          <Text strong>Agent</Text>
          <Input value={agent} placeholder="Every agent (or an agent id, such as core.default)" onChange={(e) => setAgent(e.target.value)} />
        </div>
        <div>
          <Text strong>Keep entries for</Text>
          <div>
            <InputNumber min={MIN_RETENTION_DAYS} max={MAX_RETENTION_DAYS} value={days} onChange={(v) => setDays(v)} /> days
          </div>
          {problem ? <Text type="danger" style={{ fontSize: 12 }}>{problem}</Text> : null}
        </div>
        {adder.isError ? <Alert type="error" showIcon title={(adder.error as Error).message} /> : null}
      </Space>
    </Modal>
  );
}

function AssignReviewerDialog({ open, scope, onClose, onDone }: DialogProps) {
  const [query, setQuery] = useState("");
  const [person, setPerson] = useState<string | null>(null);
  const [picked, setPicked] = useState<PrincipalLabel | null>(null);
  const [project, setProject] = useState("");
  const [agent, setAgent] = useState("");
  const people = useQuery({
    queryKey: ["audit-principals", scope.tenantId, query],
    queryFn: () => searchPrincipals(scope, query),
    staleTime: 60_000,
    enabled: open,
  });
  const options = [...(people.data ?? [])];
  if (picked && !options.some((o) => o.principal_id === picked.principal_id)) options.unshift(picked);
  const assigner = useMutation({
    mutationFn: () =>
      assignReviewer(scope, { principal_id: person ?? "", project_id: project.trim() || null, agent_id: agent.trim() || null }),
    onSuccess: () => {
      message.success("Reviewer assigned");
      setPerson(null);
      setPicked(null);
      onDone();
      onClose();
    },
  });
  return (
    <Modal
      open={open}
      title="Assign a reviewer"
      okText="Assign and record"
      okButtonProps={{ disabled: !person, loading: assigner.isPending }}
      onOk={() => assigner.mutate()}
      onCancel={() => {
        assigner.reset();
        onClose();
      }}
      destroyOnHidden
      width={560}
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <div>
          <Text strong>Who</Text>
          <Select
            showSearch
            style={{ width: "100%" }}
            placeholder="Search people by name or email"
            filterOption={false}
            value={person ?? undefined}
            onSearch={setQuery}
            loading={people.isFetching}
            notFoundContent={people.isError ? "Could not search people" : "No one matches"}
            options={options.map((p) => ({ value: p.principal_id, label: principalOptionLabel(p) }))}
            onChange={(id: string) => {
              setPerson(id);
              setPicked(options.find((p) => p.principal_id === id) ?? null);
            }}
          />
        </div>
        <div>
          <Text strong>Project</Text>
          <Input value={project} placeholder={scope.projectId ?? "Every project"} onChange={(e) => setProject(e.target.value)} />
        </div>
        <div>
          <Text strong>Agent</Text>
          <Input value={agent} placeholder="Every agent" onChange={(e) => setAgent(e.target.value)} />
        </div>
        {assigner.isError ? <Alert type="error" showIcon title={(assigner.error as Error).message} /> : null}
      </Space>
    </Modal>
  );
}
