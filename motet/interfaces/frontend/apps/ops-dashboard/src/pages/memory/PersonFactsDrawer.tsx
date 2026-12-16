/**
 * Motet - Ops Dashboard - A person's memory (Manage › Memory)
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     The drawer an admin opens on one person from Manage › Memory. It lists
 *     the person's facts in the project as rows without text: kind, source,
 *     status, pinned, sensitivity and dates (GET /facts/people/{id}). Three
 *     actions, each recorded in Audit by the API before it happens:
 *
 *     - View: the dialog says the view is recorded; the text then shows in
 *       the rows until the drawer closes or the page reloads (all facts, or
 *       the selected ones).
 *     - Export: for the person's own request; the browser saves the
 *       returned JSON file. The text is not shown.
 *     - Forget: the selected facts or all of them, after a confirmation
 *       that names the count and the person.
 *
 *     Each dialog reads the open cases that cover the person (GET
 *     /api/v1/cases?subject_id=): inside an open case of the caller's it
 *     says "Recorded under case <name>" and asks no reason; otherwise it
 *     asks for a reason of 5 to 500 characters.
 *
 *     When the organization's admin data access is off, the per-person
 *     listing is refused (403 ``admin_access_off``): the drawer shows the
 *     person's counts and says that nobody but the person reads their
 *     facts, with no actions. An action refused with ``reason_needed``
 *     (the case offered has ended) asks for a reason instead; refusals are
 *     read from the API's code, never its message.
 *
 *     After each action a notice links to the Audit page's access view
 *     filtered to that person and action. A failed action (the Audit row could not be
 *     written: 503) shows the API's message in its dialog and changes
 *     nothing.
 *
 * Usage:
 *     <PersonFactsDrawer scope={scope} personId={id} labels={summary.principals}
 *                        summary={row} onClose={close} />
 *
 * Notes:
 *     - Fact text is component state only (never React Query's cache, never
 *       browser storage). The content is keyed by person, so closing the
 *       drawer or opening another person drops it.
 */
import { useMemo, useState, type Key } from "react";
import { Link } from "react-router-dom";
import {
  Alert,
  Button,
  Checkbox,
  Descriptions,
  Drawer,
  Empty,
  Modal,
  Radio,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { DeleteOutlined, DownloadOutlined, EyeInvisibleOutlined, EyeOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { message } from "../../antdApp";
import {
  FACT_KINDS,
  FACT_SOURCES,
  MEMORY_EXPORT_ACTION,
  MEMORY_FORGET_ACTION,
  MEMORY_VIEW_ACTION,
  downloadJson,
  exportFileName,
  exportPersonFacts,
  fetchPersonFacts,
  forgetPersonFacts,
  memoryAuditPath,
  viewPersonFacts,
  type Fact,
  type FactMeta,
  type MemoryAuditAction,
  type PersonFactSummary,
} from "../../api/memoryFacts";
import { principalText, type PrincipalLabels } from "../../api/principals";
import { scopedPath } from "../../api/scope";
import { ADMIN_ACCESS_OFF, accessBody, reasonReady, refusalCode, type AccessNeed } from "../../api/cases";
import { CaseOrReason, useCoveringCase } from "../../components/CaseOrReason";
import type { Scope } from "../../hooks/useScope";
import { CountTags, KindTag, SourceTag, StatusTag, When } from "./FactTags";

const { Paragraph, Text } = Typography;

interface PersonFactsDrawerProps {
  scope: Scope;
  personId: string | null;
  labels: PrincipalLabels;
  summary?: PersonFactSummary;
  onClose: () => void;
}

export function PersonFactsDrawer({ scope, personId, labels, summary, onClose }: PersonFactsDrawerProps) {
  const label = personId ? labels[personId] : undefined;
  return (
    <Drawer
      open={Boolean(personId)}
      onClose={onClose}
      size={960}
      destroyOnHidden
      title={
        personId ? (
          <Space orientation="vertical" size={0}>
            <span>{principalText(personId, labels)}</span>
            <Text type="secondary" style={{ fontSize: 12, fontWeight: "normal" }}>
              {label?.email && label.email !== label.display_name ? `${label.email} · ` : ""}
              <Text type="secondary" copyable={{ text: personId }} style={{ fontSize: 12, fontFamily: "monospace" }}>
                {personId}
              </Text>
            </Text>
          </Space>
        ) : null
      }
    >
      {personId ? <PersonFacts key={personId} scope={scope} personId={personId} labels={labels} summary={summary} /> : null}
    </Drawer>
  );
}

interface Recorded {
  action: MemoryAuditAction;
  at: Date;
  text: string;
}

interface Shown {
  facts: Map<string, Fact>;
}

type ForgetTarget = { all: true; count: number } | { all: false; ids: string[] };

interface PersonFactsProps {
  scope: Scope;
  personId: string;
  labels: PrincipalLabels;
  summary?: PersonFactSummary;
}

function PersonFacts({ scope, personId, labels, summary }: PersonFactsProps) {
  const queryClient = useQueryClient();
  const name = principalText(personId, labels);
  const [selected, setSelected] = useState<Key[]>([]);
  const [shown, setShown] = useState<Shown | null>(null);
  const [recorded, setRecorded] = useState<Recorded | null>(null);
  const [viewOpen, setViewOpen] = useState(false);
  const [exportOpen, setExportOpen] = useState(false);
  const [forgetTarget, setForgetTarget] = useState<ForgetTarget | null>(null);

  const facts = useQuery({
    queryKey: ["memory-person-facts", scope.tenantId, scope.projectId, personId],
    queryFn: () => fetchPersonFacts(scope, personId),
    placeholderData: undefined,
  });
  const rows = facts.data?.facts ?? [];
  const access = useCoveringCase(scope, personId);
  const off = access.need.kind === "off" || refusalCode(facts.error) === ADMIN_ACCESS_OFF;
  const underCase = access.need.kind === "case" ? ` under case "${access.need.case.name}"` : "";

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["memory-person-facts", scope.tenantId, scope.projectId, personId] });
    void queryClient.invalidateQueries({ queryKey: ["memory-fact-summary", scope.tenantId, scope.projectId] });
  };

  const columns = useMemo<ColumnsType<FactMeta>>(() => {
    const textColumn: ColumnsType<FactMeta> = shown
      ? [
          {
            title: "Fact",
            key: "text",
            render: (_: unknown, row: FactMeta) => {
              const fact = shown.facts.get(row.id);
              if (!fact) {
                return <Text type="secondary">Not in this view</Text>;
              }
              return (
                <Space orientation="vertical" size={0}>
                  <Text>{fact.text}</Text>
                  {fact.subject ? (
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      About: {fact.subject}
                    </Text>
                  ) : null}
                </Space>
              );
            },
          },
        ]
      : [];
    return [
      ...textColumn,
      { title: "Kind", dataIndex: "kind", key: "kind", width: 120, render: (kind: string) => <KindTag kind={kind} /> },
      {
        title: "Source",
        dataIndex: "source",
        key: "source",
        width: 100,
        render: (source: string) => <SourceTag source={source} />,
      },
      {
        title: "Status",
        dataIndex: "status",
        key: "status",
        width: 160,
        render: (status: string, row: FactMeta) => (
          <Space size={[0, 4]} wrap>
            <StatusTag status={status} />
            {row.pinned ? (
              <Tooltip title="Given to the agent on every turn">
                <Tag color="purple">Pinned</Tag>
              </Tooltip>
            ) : null}
            {row.sensitivity === "sensitive" ? <Tag color="red">Sensitive</Tag> : null}
          </Space>
        ),
      },
      {
        title: "Dates",
        key: "dates",
        width: 200,
        render: (_: unknown, row: FactMeta) => <FactDates fact={row} />,
      },
    ];
  }, [shown]);

  const selectedIds = selected.map(String);
  const currentCount = rows.filter((r) => r.status === "current").length;

  return (
    <Space orientation="vertical" size={16} style={{ width: "100%" }}>
      <Paragraph type="secondary" style={{ margin: 0 }}>
        What agents remember about {name} in this project. You see what kind each fact is, where it came from and
        when, but not what it says. {name} can see, edit and forget these facts in Chat Explorer.
      </Paragraph>

      {summary ? (
        <Descriptions size="small" column={2} bordered>
          <Descriptions.Item label="Facts">
            {summary.current} current
            {summary.held ? `, ${summary.held} held` : ""}
            {summary.superseded ? `, ${summary.superseded} replaced` : ""}
          </Descriptions.Item>
          <Descriptions.Item label="Last updated">
            <When value={summary.last_at} />
          </Descriptions.Item>
          <Descriptions.Item label="Kinds">
            <CountTags counts={summary.kinds} order={FACT_KINDS} kind="kind" />
          </Descriptions.Item>
          <Descriptions.Item label="Sources">
            <CountTags counts={summary.sources} order={FACT_SOURCES} kind="source" />
          </Descriptions.Item>
        </Descriptions>
      ) : null}

      {off ? (
        <Alert
          type="info"
          showIcon
          title="Admin access to people's data is off in this organization"
          description={
            <span>
              Nobody but {name} reads their facts, so you see their counts and no list. {name} can see, export and forget
              them in Chat Explorer. An admin changes this on{" "}
              <Link to={scopedPath("/privacy", scope)}>Privacy</Link>.
            </span>
          }
        />
      ) : (
      <>
      <Space wrap>
        {shown ? (
          <Button icon={<EyeInvisibleOutlined />} onClick={() => setShown(null)}>
            Hide text
          </Button>
        ) : (
          <Button icon={<EyeOutlined />} disabled={!rows.length} onClick={() => setViewOpen(true)}>
            View facts…
          </Button>
        )}
        <Button icon={<DownloadOutlined />} disabled={!rows.length} onClick={() => setExportOpen(true)}>
          Export…
        </Button>
        <Button
          danger
          icon={<DeleteOutlined />}
          disabled={!selectedIds.length}
          onClick={() => setForgetTarget({ all: false, ids: selectedIds })}
        >
          Forget selected{selectedIds.length ? ` (${selectedIds.length})` : ""}
        </Button>
        <Button danger disabled={!rows.length} onClick={() => setForgetTarget({ all: true, count: rows.length })}>
          Forget all…
        </Button>
      </Space>

      {recorded ? (
        <Alert
          type="info"
          showIcon
          closable
          onClose={() => setRecorded(null)}
          title={recorded.text}
          description={
            <span>
              Recorded in Audit at {recorded.at.toLocaleTimeString()}.{" "}
              <Link to={memoryAuditPath(scope, personId, recorded.action, facts.data?.tenant_id)}>Open the record</Link>
            </span>
          }
        />
      ) : null}

      {shown ? (
        <Alert
          type="warning"
          showIcon
          title={`Showing ${name}'s facts for this visit only`}
          description="The text is not saved in this browser. Closing this panel, opening another person or reloading the page hides it; seeing it again is a new recorded view."
        />
      ) : null}

      {facts.isError ? (
        <Alert
          type="error"
          showIcon
          title={`Could not load ${name}'s facts`}
          description={(facts.error as Error).message}
          action={<Button size="small" onClick={() => facts.refetch()}>Retry</Button>}
        />
      ) : null}

      <Table<FactMeta>
        rowKey="id"
        size="small"
        columns={columns}
        dataSource={rows}
        loading={facts.isLoading}
        pagination={{ pageSize: 50, hideOnSinglePage: true }}
        rowSelection={{ selectedRowKeys: selected, onChange: setSelected }}
        locale={{
          emptyText: facts.isError ? (
            " "
          ) : (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={`${name} has no facts in this project.`}
            />
          ),
        }}
      />
      {rows.length ? (
        <Text type="secondary" style={{ fontSize: 12 }}>
          {currentCount} current{rows.length > currentCount ? `, ${rows.length - currentCount} replaced` : ""}. Forgetting a
          fact also forgets the older facts it replaced.
        </Text>
      ) : null}
      </>
      )}

      <ViewDialog
        open={viewOpen}
        scope={scope}
        personId={personId}
        name={name}
        need={access.need}
        onRefused={access.noteRefusal}
        selectedIds={selectedIds}
        onCancel={() => setViewOpen(false)}
        onShown={(list) => {
          setViewOpen(false);
          setShown({ facts: new Map(list.map((f) => [f.id, f])) });
          setRecorded({ action: MEMORY_VIEW_ACTION, at: new Date(), text: `You viewed ${name}'s facts${underCase}` });
        }}
      />
      <ExportDialog
        open={exportOpen}
        scope={scope}
        personId={personId}
        name={name}
        need={access.need}
        onRefused={access.noteRefusal}
        onCancel={() => setExportOpen(false)}
        onExported={(count) => {
          setExportOpen(false);
          setRecorded({
            action: MEMORY_EXPORT_ACTION,
            at: new Date(),
            text: `You exported ${count} of ${name}'s facts${underCase}`,
          });
        }}
      />
      <ForgetDialog
        target={forgetTarget}
        scope={scope}
        personId={personId}
        name={name}
        need={access.need}
        onRefused={access.noteRefusal}
        onCancel={() => setForgetTarget(null)}
        onForgot={(deleted, cascaded) => {
          setForgetTarget(null);
          setSelected([]);
          refresh();
          if (deleted > 0) {
            setRecorded({
              action: MEMORY_FORGET_ACTION,
              at: new Date(),
              text:
                `You forgot ${deleted} of ${name}'s facts` +
                (cascaded ? `, including ${cascaded} older ${cascaded === 1 ? "fact" : "facts"} they replaced` : ""),
            });
          } else {
            message.info("Nothing was forgotten: those facts were already gone.");
          }
        }}
      />
    </Space>
  );
}

/** Stored, replaced and changed dates, one per line, and where the fact was learned. */
function FactDates({ fact }: { fact: FactMeta }) {
  const line = (label: string, value?: string | null) =>
    value ? (
      <div>
        <Text type="secondary">{label} </Text>
        <When value={value} />
      </div>
    ) : null;
  return (
    <div style={{ fontSize: 12, lineHeight: 1.6 }}>
      {line("Stored", fact.created_at)}
      {line("Replaced", fact.valid_to)}
      {fact.updated_at && fact.updated_at !== fact.valid_to ? line("Changed", fact.updated_at) : null}
      {fact.evidence?.conversation_id ? (
        <Tooltip title={`Conversation ${fact.evidence.conversation_id}`}>
          <Text type="secondary">Learned in a conversation</Text>
        </Tooltip>
      ) : null}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Dialogs
// ---------------------------------------------------------------------------

/** How the action is recorded, in a sentence: under the case, or with the reason given here. */
function recordedHow(need: AccessNeed): string {
  return need.kind === "case" ? `under case "${need.case.name}"` : "with the reason you give here";
}

interface ViewDialogProps {
  open: boolean;
  scope: Scope;
  personId: string;
  name: string;
  need: AccessNeed;
  onRefused: (error: unknown) => void;
  selectedIds: string[];
  onCancel: () => void;
  onShown: (facts: Fact[]) => void;
}

function ViewDialog({ open, scope, personId, name, need, onRefused, selectedIds, onCancel, onShown }: ViewDialogProps) {
  const [reason, setReason] = useState("");
  const [which, setWhich] = useState<"all" | "selected">("all");
  const [includeReplaced, setIncludeReplaced] = useState(true);
  const onlySelected = which === "selected" && selectedIds.length > 0;
  const view = useMutation({
    mutationFn: () =>
      viewPersonFacts(scope, personId, {
        ...accessBody(need, reason),
        include_superseded: includeReplaced,
        fact_ids: onlySelected ? selectedIds : undefined,
      }),
    onSuccess: (list) => {
      setReason("");
      onShown(list.facts);
    },
    onError: onRefused,
  });
  return (
    <Modal
      open={open}
      title={`View ${name}'s facts`}
      okText="View and record"
      okButtonProps={{ disabled: !reasonReady(need, reason), loading: view.isPending, icon: <EyeOutlined /> }}
      onOk={() => view.mutate()}
      onCancel={() => {
        view.reset();
        setReason("");
        onCancel();
      }}
      destroyOnHidden
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <Paragraph style={{ margin: 0 }}>
          These facts belong to {name}. Reading them is recorded: the Audit page will show that you viewed {name}'s
          facts in this project, when, {recordedHow(need)}.
        </Paragraph>
        <Paragraph type="secondary" style={{ margin: 0 }}>
          The text shows in this panel until you close it or reload the page. It is not saved in your browser.
        </Paragraph>
        <CaseOrReason
          need={need}
          reason={reason}
          onReason={setReason}
          scope={scope}
          placeholder="For example: support ticket 4411, the person asked what is stored about them"
        />
        {selectedIds.length ? (
          <Radio.Group value={which} onChange={(e) => setWhich(e.target.value)}>
            <Radio value="all">All of {name}'s facts</Radio>
            <Radio value="selected">Only the {selectedIds.length} selected</Radio>
          </Radio.Group>
        ) : null}
        <Checkbox checked={includeReplaced} onChange={(e) => setIncludeReplaced(e.target.checked)}>
          Include facts a newer one replaced
        </Checkbox>
        {view.isError ? (
          <Alert type="error" showIcon title="Nothing was shown" description={(view.error as Error).message} />
        ) : null}
      </Space>
    </Modal>
  );
}

interface ExportDialogProps {
  open: boolean;
  scope: Scope;
  personId: string;
  name: string;
  need: AccessNeed;
  onRefused: (error: unknown) => void;
  onCancel: () => void;
  onExported: (count: number) => void;
}

function ExportDialog({ open, scope, personId, name, need, onRefused, onCancel, onExported }: ExportDialogProps) {
  const [reason, setReason] = useState("");
  const exporter = useMutation({
    mutationFn: () => exportPersonFacts(scope, personId, accessBody(need, reason)),
    onSuccess: (exported) => {
      downloadJson(exportFileName(exported), exported);
      setReason("");
      onExported(exported.facts.length);
    },
    onError: onRefused,
  });
  return (
    <Modal
      open={open}
      title={`Export ${name}'s facts`}
      okText="Export and record"
      okButtonProps={{ disabled: !reasonReady(need, reason), loading: exporter.isPending, icon: <DownloadOutlined /> }}
      onOk={() => exporter.mutate()}
      onCancel={() => {
        exporter.reset();
        setReason("");
        onCancel();
      }}
      destroyOnHidden
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <Paragraph style={{ margin: 0 }}>
          Use this when {name} asks for a copy of what agents remember about them. Your browser saves a JSON file with
          the text of every fact, replaced ones included. The text is not shown here.
        </Paragraph>
        <Paragraph type="secondary" style={{ margin: 0 }}>
          The export is recorded in Audit {recordedHow(need)}. Give the file to {name} and do not keep a copy.
        </Paragraph>
        <CaseOrReason
          need={need}
          reason={reason}
          onReason={setReason}
          scope={scope}
          placeholder="For example: the person asked for their data by email on 12 October"
        />
        {exporter.isError ? (
          <Alert type="error" showIcon title="Nothing was exported" description={(exporter.error as Error).message} />
        ) : null}
      </Space>
    </Modal>
  );
}

interface ForgetDialogProps {
  target: ForgetTarget | null;
  scope: Scope;
  personId: string;
  name: string;
  need: AccessNeed;
  onRefused: (error: unknown) => void;
  onCancel: () => void;
  onForgot: (deleted: number, cascaded: number) => void;
}

function ForgetDialog({ target, scope, personId, name, need, onRefused, onCancel, onForgot }: ForgetDialogProps) {
  const [reason, setReason] = useState("");
  const count = target ? (target.all ? target.count : target.ids.length) : 0;
  const forget = useMutation({
    mutationFn: () =>
      forgetPersonFacts(scope, personId, {
        ...(target?.all ? { all: true } : { fact_ids: target && !target.all ? target.ids : [] }),
        ...accessBody(need, reason),
      }),
    onSuccess: (result) => {
      setReason("");
      onForgot(result.deleted, result.cascaded);
    },
    onError: onRefused,
  });
  const plural = count === 1 ? "fact" : "facts";
  return (
    <Modal
      open={Boolean(target)}
      title={target?.all ? `Forget all ${count} of ${name}'s facts?` : `Forget ${count} of ${name}'s facts?`}
      okText={target?.all ? `Forget all ${count}` : `Forget ${count} ${plural}`}
      okButtonProps={{ danger: true, loading: forget.isPending, icon: <DeleteOutlined />, disabled: !reasonReady(need, reason) }}
      onOk={() => forget.mutate()}
      onCancel={() => {
        forget.reset();
        setReason("");
        onCancel();
      }}
      destroyOnHidden
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <Paragraph style={{ margin: 0 }}>
          {target?.all
            ? `Every fact agents remember about ${name} in this project is deleted, and agents stop using them.`
            : `The selected ${plural} and the older facts ${count === 1 ? "it" : "they"} replaced are deleted, and agents stop using them.`}{" "}
          This cannot be undone.
        </Paragraph>
        <Paragraph type="secondary" style={{ margin: 0 }}>
          The Audit page records that you forgot {name}'s facts, {recordedHow(need)}. {name}'s conversations are not
          deleted.
        </Paragraph>
        <CaseOrReason
          need={need}
          reason={reason}
          onReason={setReason}
          scope={scope}
          placeholder="For example: the person asked to be forgotten"
        />
        {forget.isError ? (
          <Alert type="error" showIcon title="Nothing was forgotten" description={(forget.error as Error).message} />
        ) : null}
      </Space>
    </Modal>
  );
}
