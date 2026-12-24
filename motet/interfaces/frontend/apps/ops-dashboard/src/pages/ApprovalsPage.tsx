/**
 * Motet - Ops Dashboard - Approvals Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Calls waiting for approval under the organization's tool policy
 *     (GET /api/v1/approvals): the requests the caller decides (an admin
 *     sees every one of the organization's), waiting first.
 *
 *     - Metrics for the last 30 days (admins): approved, rejected, expired,
 *       waiting, the approval rate and the median time to a decision.
 *     - Review opens a request (GET /api/v1/approvals/{id}; the read is
 *       recorded in Audit): each call of the waiting step with its tool and
 *       arguments; the waiting calls' arguments can be edited before
 *       approving. A call its tool describes leads with that description (what
 *       it runs, when and how often), its arguments under "Details". Approve runs them as shown (the edit is recorded with the
 *       original); Reject refuses them with an optional note the agent
 *       reads. Either resumes the person's turn; the reply lands in their
 *       chat. A request nobody decides in 24 hours expires as a refusal.
 *     - A command on a person's own device is theirs to decide in their
 *       chat; an organization ``approve`` rule on it brings it here once the
 *       person approved (``deciders``). Its command is shown, never edited,
 *       with why it asks and, to run outside the device's sandbox, the
 *       agent's reason.
 *
 * Dependencies:
 *     - @tanstack/react-query: the queue, the metrics and the decisions
 *     - ../api/oversight: approvals calls and their pure rules
 *
 * Usage:
 *     <Route path="/oversight/approvals" element={<ApprovalsPage authority={authority} />} />
 *
 * Notes:
 *     - The queue refreshes every 15 seconds.
 */
import { useEffect, useState } from "react";
import { Alert, Button, Empty, Input, Modal, Radio, Space, Spin, Statistic, Table, Tag, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { CheckCircleOutlined, ReloadOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRecordsRefetch } from "../hooks/useRecordsRefetch";
import { CallSummaryView, type Authority } from "@motet/ui-common";
import { message } from "../antdApp";
import { PrincipalName } from "../components/PrincipalName";
import {
  STATUS_LABELS,
  approveRequest,
  approverEdits,
  decidersText,
  durationText,
  editsFrom,
  fetchApprovalMetrics,
  fetchApprovals,
  openApproval,
  rejectRequest,
  type ApprovalCall,
  type ApprovalDetail,
  type ApprovalView,
} from "../api/oversight";
import { GUIDES, PageIntro } from "../components/PageIntro";

const { Title, Text, Paragraph } = Typography;

const STATUS_COLORS: Record<string, string> = { pending: "gold", approved: "green", rejected: "red", expired: "default" };

function when(value?: string | null): string {
  return value ? new Date(value).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "—";
}

interface ApprovalsPageProps {
  authority: Authority;
}

export function ApprovalsPage({ authority }: ApprovalsPageProps) {
  const queryClient = useQueryClient();
  const [status, setStatus] = useState<string>("pending");
  const [reviewing, setReviewing] = useState<string | null>(null);
  // Not the open request's detail: opening one is recorded.
  const { every } = useRecordsRefetch(["approvals"], [["approvals", "list"], ["approvals", "metrics"]]);
  const list = useQuery({
    queryKey: ["approvals", "list", status],
    queryFn: () => fetchApprovals(status === "all" ? null : status),
    refetchInterval: every(15_000),
  });
  const metrics = useQuery({
    queryKey: ["approvals", "metrics"],
    queryFn: () => fetchApprovalMetrics(30),
    enabled: authority.tenantAdmin && !authority.platformAdmin,
    retry: false,
  });
  const labels = list.data?.principals ?? {};

  const columns: ColumnsType<ApprovalView> = [
    { title: "Person", key: "who", render: (_: unknown, a: ApprovalView) => <PrincipalName id={a.principal_id} labels={labels} /> },
    {
      title: "Tools",
      key: "tools",
      render: (_: unknown, a: ApprovalView) => (
        <Space size={4} wrap>
          {a.tool_names.map((t) => (
            <Text code key={t}>
              {t}
            </Text>
          ))}
        </Space>
      ),
    },
    {
      title: "Where",
      key: "where",
      render: (_: unknown, a: ApprovalView) =>
        `${a.project_id || "default"} · ${a.agent_id || "—"}${a.waits === "subagent" ? " · sub-agent" : a.waits === "workflow" ? " · workflow" : ""}`,
    },
    { title: "Asked", key: "asked", render: (_: unknown, a: ApprovalView) => when(a.created_at) },
    {
      title: "Status",
      key: "status",
      render: (_: unknown, a: ApprovalView) => (
        <Space orientation="vertical" size={0}>
          <Tag color={STATUS_COLORS[a.status] ?? "default"}>{STATUS_LABELS[a.status] ?? a.status}</Tag>
          {a.status === "pending" ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              {a.deciders && a.deciders !== "approvers" ? `${decidersText(a)} · ` : ""}Expires {when(a.expires_at)}
            </Text>
          ) : a.decided_by ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              {a.decided_by === "system" ? "No decision" : <PrincipalName id={a.decided_by} labels={labels} fontSize={12} />}
              {a.edited ? " · edited" : ""}
            </Text>
          ) : null}
        </Space>
      ),
    },
    {
      title: "",
      key: "actions",
      render: (_: unknown, a: ApprovalView) =>
        a.can_decide ? (
          <Button size="small" type="primary" onClick={() => setReviewing(a.approval_id)}>
            Review
          </Button>
        ) : (
          <Button size="small" onClick={() => setReviewing(a.approval_id)}>
            Details
          </Button>
        ),
    },
  ];

  const m = metrics.data;
  return (
    <div>
      <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
        <div
          className="page-header"
          style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 16, flexWrap: "wrap" }}
        >
          <Title level={2}>
            <CheckCircleOutlined style={{ marginRight: 12 }} />
            Approvals
          </Title>
          <Space wrap>
            <Radio.Group value={status} onChange={(e) => setStatus(e.target.value)} optionType="button" size="small"
              options={[{ value: "pending", label: "Waiting" }, { value: "all", label: "All" }]} />
            <Button icon={<ReloadOutlined />} loading={list.isFetching} onClick={() => void list.refetch()}>
              Refresh
            </Button>
          </Space>
        </div>
        <PageIntro guide={GUIDES.toolPolicy}>
          Tool calls waiting for a decision. A request nobody decides in 24 hours is refused.
        </PageIntro>
        {m ? (
          <Space size="large" wrap>
            <Statistic title="Approved (30 days)" value={m.approved} />
            <Statistic title="Rejected" value={m.rejected} />
            <Statistic title="Expired" value={m.expired} />
            <Statistic title="Waiting" value={m.pending} />
            <Statistic title="Approval rate" value={m.approval_rate == null ? "—" : `${Math.round(m.approval_rate * 100)}%`} />
            <Statistic title="Median decision" value={durationText(m.median_seconds)} />
          </Space>
        ) : null}
        {list.isError ? (
          <Alert type="error" showIcon title="Could not load approvals" description={(list.error as Error).message} />
        ) : null}
        <Table<ApprovalView>
          rowKey="approval_id"
          size="small"
          columns={columns}
          dataSource={list.data?.approvals ?? []}
          loading={list.isLoading}
          pagination={{ pageSize: 50, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="Nothing waiting for you" /> }}
        />
      </Space>
      <ReviewDialog
        approvalId={reviewing}
        labels={labels}
        onClose={() => setReviewing(null)}
        onDecided={() => {
          setReviewing(null);
          void queryClient.invalidateQueries({ queryKey: ["approvals"] });
        }}
      />
    </div>
  );
}

interface ReviewDialogProps {
  approvalId: string | null;
  labels: Record<string, { principal_id: string; display_name?: string | null; email?: string | null }>;
  onClose: () => void;
  onDecided: () => void;
}

/** A call's arguments, to read or to edit; a call its tool describes leads with those words, arguments under "Details". */
function CallArguments({ call, editable, text, onChange }: {
  call: ApprovalCall;
  editable: boolean;
  text: string;
  onChange: (value: string) => void;
}) {
  const written = JSON.stringify(call.parameters, null, 2);
  const args = editable ? (
    <Input.TextArea
      aria-label={`Arguments of ${call.tool_name}`}
      value={text}
      onChange={(e) => onChange(e.target.value)}
      autoSize={{ minRows: 3, maxRows: 14 }}
      style={{ fontFamily: "monospace", marginTop: 4 }}
    />
  ) : (
    <pre style={{ whiteSpace: "pre-wrap", margin: "4px 0 0" }}>{written}</pre>
  );
  if (!call.summary) return args;
  return (
    <div style={{ marginTop: 4 }}>
      <CallSummaryView
        summary={call.summary}
        note={editable && text && text !== written ? (
          <div>
            <Text type="warning">You changed the arguments; the lines above describe what the agent wrote.</Text>
          </div>
        ) : null}
      >
        {args}
      </CallSummaryView>
    </div>
  );
}

function ReviewDialog({ approvalId, labels, onClose, onDecided }: ReviewDialogProps) {
  const [texts, setTexts] = useState<Record<string, string>>({});
  const [note, setNote] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const detail = useQuery({
    queryKey: ["approvals", "detail", approvalId],
    queryFn: () => openApproval(approvalId ?? ""),
    enabled: Boolean(approvalId),
    staleTime: Infinity,
    retry: false,
  });
  useEffect(() => {
    const calls = detail.data?.calls ?? [];
    setTexts(Object.fromEntries(calls.filter((c) => c.gated).map((c) => [c.tool_call_id, JSON.stringify(c.parameters, null, 2)])));
    setNote("");
    setProblem(null);
  }, [detail.data]);

  const decided = (verb: string) => () => {
    message.success(`${verb}; the person's turn continues`);
    onDecided();
  };
  const approve = useMutation({
    mutationFn: (d: ApprovalDetail) => {
      const parsed = editsFrom(d.calls, texts);
      if ("error" in parsed) throw new Error(parsed.error);
      return approveRequest(d.approval.approval_id, { edits: parsed.edits, note });
    },
    onSuccess: decided("Approved"),
    onError: (err: Error) => setProblem(err.message),
  });
  const reject = useMutation({
    mutationFn: (d: ApprovalDetail) => rejectRequest(d.approval.approval_id, note),
    onSuccess: decided("Rejected"),
    onError: (err: Error) => setProblem(err.message),
  });

  const d = detail.data;
  const decides = Boolean(d?.approval.can_decide);
  const edits = decides && Boolean(d && approverEdits(d.approval));
  return (
    <Modal
      open={approvalId !== null}
      onCancel={onClose}
      title={d ? <>Request from <PrincipalName id={d.approval.principal_id} labels={labels} /></> : "Request"}
      width={760}
      destroyOnHidden
      footer={
        decides && d
          ? [
              <Button key="reject" danger loading={reject.isPending} onClick={() => reject.mutate(d)}>
                Reject
              </Button>,
              <Button key="approve" type="primary" loading={approve.isPending} onClick={() => approve.mutate(d)}>
                Approve
              </Button>,
            ]
          : [
              <Button key="close" onClick={onClose}>
                Close
              </Button>,
            ]
      }
    >
      {detail.isLoading ? <Spin /> : null}
      {detail.isError ? <Alert type="error" showIcon title={(detail.error as Error).message} /> : null}
      {d ? (
        <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
          <Text type="secondary">
            Asked {when(d.approval.created_at)} · {d.approval.project_id || "default"} · {d.approval.agent_id || "—"}
            {d.approval.status === "pending" ? ` · expires ${when(d.approval.expires_at)}` : ""}. Opening this request is
            recorded in Audit.
          </Text>
          {d.approval.deciders && d.approval.deciders !== "approvers" ? <Text>{decidersText(d.approval)}.</Text> : null}
          {d.calls.length === 0 ? (
            <Paragraph type="secondary">You see this request's status; its approvers see its calls.</Paragraph>
          ) : null}
          {d.calls.map((c) => (
            <div key={c.tool_call_id}>
              <Space>
                <Text code>{c.tool_name}</Text>
                {c.gated ? <Tag color="gold">Needs approval</Tag> : <Tag>Runs when the turn continues</Tag>}
              </Space>
              {c.shell ? (
                <div>
                  {c.shell.escalate ? (
                    <Text type="warning">Runs outside the person's device sandbox{c.shell.reason ? `: ${c.shell.reason}` : ""}</Text>
                  ) : null}
                  {c.shell.asks.map((why) => (
                    <div key={why}>
                      <Text type="secondary">Asks because {why}.</Text>
                    </div>
                  ))}
                </div>
              ) : null}
              <CallArguments
                call={c}
                editable={c.gated && edits}
                text={texts[c.tool_call_id] ?? ""}
                onChange={(value) => setTexts((t) => ({ ...t, [c.tool_call_id]: value }))}
              />
            </div>
          ))}
          {decides ? (
            <div>
              <Text strong>Note</Text>
              <Input value={note} maxLength={500} placeholder="Optional; the agent reads it" onChange={(e) => setNote(e.target.value)} />
            </div>
          ) : d.approval.decision_note ? (
            <Text>Note: {d.approval.decision_note}</Text>
          ) : null}
          {problem ? <Alert type="error" showIcon title={problem} /> : null}
        </Space>
      ) : null}
    </Modal>
  );
}
