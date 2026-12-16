/**
 * Motet - Ops Dashboard - Handlers Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     A tenant's handlers: one row per event handler (@motet.on) of
 *     each installed bundle (GET /api/v1/handlers, the tenant from the
 *     organization selector). Each row shows the bundle and handler, the kinds
 *     and filter it receives, who it runs as, paused or active, events
 *     delivered and failed, what waits (queued, by project on hover; to
 *     retry; in flight) and
 *     why its batches were held (its bundle's seat waking, or past the
 *     invocation rate; the last hold's reason and time), the dead letter
 *     and the last delivery or error. Pause and resume
 *     (PATCH /api/v1/handlers/{id}) stop and restart deliveries without
 *     touching the bundle; a row expands to its dead letter
 *     (GET /api/v1/handlers/{id}): each dead batch names the project its
 *     events came from, where a replay runs it; it replays as a whole or
 *     batch by batch (POST /api/v1/handlers/{id}/replay). Handlers that left the
 *     organization (bundle uninstalled, or a version without them) are
 *     listed below while their counters and dead letter are kept.
 *
 *     Below them, the tenant's webhook sources (GET /api/v1/webhooks): each
 *     sender's URL, kind, project, event kinds, what it accepted and
 *     refused; add one in one of the organization's projects
 *     (POST /api/v1/webhooks; the projects from GET /api/v1/tenants/{id}), rotate its secret (POST .../rotate),
 *     enable or disable it (PATCH) and remove it (DELETE). A secret the
 *     platform generates is shown once, in a dialog, when it is set.
 *
 * Notes:
 *     A tenant admin sees their own tenant; a platform admin picks one in
 *     the organization selector ("All organizations" asks for one). Event payloads are
 *     not shown: a dead batch lists its events' ids and kinds.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import {
  Alert, Badge, Button, Card, Empty, Form, Input, Modal, Popconfirm, Select, Space, Switch, Table, Tag, Tooltip,
  Typography, message,
} from "antd";
import {
  ApiOutlined, KeyOutlined, NodeIndexOutlined, PauseCircleOutlined, PlayCircleOutlined, PlusOutlined, RedoOutlined,
} from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { getAuthHeaders } from "../api/http";
import { scopedPath, scopedUrl } from "../api/scope";
import { fetchTenant } from "../api/tenants";
import type { Scope } from "../hooks/useScope";

const { Title, Text } = Typography;

interface HandlersPageProps {
  scope: Scope;
}

interface Handler {
  id: string;
  bundle_id: string;
  handler: string;
  kinds: string[];
  where: Record<string, unknown>;
  batch: number;
  window_seconds: number;
  run_as: string;
  concurrency: number;
  scope: string;
  event_model: string;
  paused: boolean;
  paused_by?: string | null;
  matched: number;
  delivered: number;
  invocations: number;
  failed_tries: number;
  dead: number;
  queued: number;
  queued_by_project?: Record<string, number>;
  retrying: number;
  in_flight: number;
  dead_letter: number;
  held_waking: number;
  held_invoke_rate: number;
  last_held_reason?: string | null;
  last_held_at?: number | null;
  last_delivery_at?: number | null;
  last_status?: string | null;
  last_error?: string | null;
  last_failure_at?: number | null;
}

interface DeadBatch {
  batch_id: string;
  project_id?: string;
  attempts: number;
  error: string;
  at?: number | null;
  events: { event_id?: string | null; kind?: string | null }[];
}

interface HandlerDetail extends Handler {
  dead_batches: DeadBatch[];
}

interface RemovedHandler {
  id: string;
  bundle_id: string;
  handler: string;
  removed_at: number;
  kept_until: number;
  delivered: number;
  dead_letter: number;
  dropped_removed: number;
  last_error?: string | null;
}

interface HandlerList {
  tenant_id: string;
  handlers: Handler[];
  stream_backlog: number;
  dropped_depth: number;
  held_publish_rate: number;
  removed: RemovedHandler[];
}

const HELD_REASON: Record<string, string> = {
  waking: "its bundle was starting",
  invoke_rate: "it was past its invocations per minute",
};

function Waiting({ row }: { row: Handler }) {
  const held = row.held_waking + row.held_invoke_rate;
  return (
    <Space direction="vertical" size={0}>
      <Tooltip
        title={
          row.queued
            ? Object.entries(row.queued_by_project ?? {})
                .map(([project, n]) => `${project}: ${n}`)
                .join(", ")
            : undefined
        }
      >
        <Text type={row.queued + row.retrying > 0 ? "warning" : "secondary"}>
          {row.queued} queued · {row.retrying} retrying · {row.in_flight} in flight
        </Text>
      </Tooltip>
      {held > 0 ? (
        <Tooltip
          title={
            row.last_held_reason
              ? `Last held ${when(row.last_held_at)}: ${HELD_REASON[row.last_held_reason] ?? row.last_held_reason}`
              : undefined
          }
        >
          <Text type="secondary" style={{ fontSize: 12 }}>
            held {row.held_waking}× seat waking · {row.held_invoke_rate}× rate
          </Text>
        </Tooltip>
      ) : null}
    </Space>
  );
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, {
    ...init,
    headers: { ...getAuthHeaders(), ...(init?.body ? { "Content-Type": "application/json" } : {}) },
  });
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    try {
      const body = await response.json();
      if (body?.detail) detail = String(body.detail);
    } catch {
      /* keep the status line */
    }
    throw new Error(detail);
  }
  return response.json();
}

const when = (seconds?: number | null) => (seconds ? new Date(seconds * 1000).toLocaleString() : "");

function DeadLetter({ scope, handler }: { scope: Scope; handler: Handler }) {
  const client = useQueryClient();
  const detail = useQuery({
    queryKey: ["handler", scope.tenantId, handler.id, handler.dead_letter],
    queryFn: () => request<HandlerDetail>(scopedUrl(`/api/v1/handlers/${encodeURIComponent(handler.id)}`, scope)),
  });
  const replay = useMutation({
    mutationFn: (batchIds?: string[]) =>
      request<{ replayed: number }>(scopedUrl(`/api/v1/handlers/${encodeURIComponent(handler.id)}/replay`, scope), {
        method: "POST",
        body: JSON.stringify({ batch_ids: batchIds ?? null }),
      }),
    onSuccess: (out) => {
      message.success(`${out.replayed} batch(es) back on the queue`);
      client.invalidateQueries({ queryKey: ["handlers"] });
      client.invalidateQueries({ queryKey: ["handler"] });
    },
    onError: (err: Error) => message.error(err.message),
  });
  if (detail.error) return <Alert type="error" showIcon message={(detail.error as Error).message} />;
  const batches = detail.data?.dead_batches ?? [];
  return (
    <Space direction="vertical" style={{ width: "100%" }}>
      <Space wrap>
        <Text type="secondary">
          Filter: <code>{Object.keys(handler.where).length ? JSON.stringify(handler.where) : "none"}</code> · batch{" "}
          {handler.batch}, window {handler.window_seconds}s, concurrency {handler.concurrency} · model{" "}
          <code>{handler.event_model}</code> · scope {handler.scope}
        </Text>
        {handler.last_error ? <Text type="danger">Last error: {handler.last_error}</Text> : null}
      </Space>
      {batches.length === 0 ? (
        <Text type="secondary">The dead letter is empty.</Text>
      ) : (
        <>
          <Popconfirm title={`Replay all ${batches.length} dead batch(es)?`} onConfirm={() => replay.mutate(undefined)}>
            <Button size="small" icon={<RedoOutlined />} loading={replay.isPending}>
              Replay all
            </Button>
          </Popconfirm>
          <Table
            size="small"
            rowKey="batch_id"
            pagination={false}
            dataSource={batches}
            columns={[
              { title: "Dead since", dataIndex: "at", key: "at", width: 180, render: when },
              {
                title: "Project",
                dataIndex: "project_id",
                key: "project_id",
                width: 120,
                render: (project?: string) => <Tag>{project || "default"}</Tag>,
              },
              { title: "Tries", dataIndex: "attempts", key: "attempts", width: 60 },
              {
                title: "Events",
                key: "events",
                render: (_: unknown, batch: DeadBatch) => (
                  <Tooltip title={batch.events.map((e) => `${e.kind} ${e.event_id}`).join("\n")}>
                    <span>
                      {batch.events.length} × {Array.from(new Set(batch.events.map((e) => e.kind))).join(", ")}
                    </span>
                  </Tooltip>
                ),
              },
              { title: "Error", dataIndex: "error", key: "error", ellipsis: true },
              {
                title: "",
                key: "replay",
                width: 90,
                render: (_: unknown, batch: DeadBatch) => (
                  <Button size="small" onClick={() => replay.mutate([batch.batch_id])} loading={replay.isPending}>
                    Replay
                  </Button>
                ),
              },
            ]}
          />
        </>
      )}
    </Space>
  );
}

function RemovedHandlers({ rows }: { rows: RemovedHandler[] }) {
  return (
    <div style={{ marginTop: 16 }}>
      <Text strong>Removed handlers</Text>{" "}
      <Text type="secondary">
        Their bundle was uninstalled or its version no longer declares them. Their counters and dead letter are kept
        until the date shown; a handler that comes back before then keeps them.
      </Text>
      <Table
        style={{ marginTop: 8 }}
        size="small"
        rowKey="id"
        pagination={false}
        dataSource={rows}
        columns={[
          {
            title: "Handler",
            key: "id",
            render: (_: unknown, row: RemovedHandler) => (
              <Space direction="vertical" size={0}>
                <Text>{row.handler}</Text>
                <Text type="secondary">{row.bundle_id}</Text>
              </Space>
            ),
          },
          { title: "Removed", dataIndex: "removed_at", key: "removed_at", width: 180, render: when },
          { title: "Kept until", dataIndex: "kept_until", key: "kept_until", width: 180, render: when },
          { title: "Delivered", dataIndex: "delivered", key: "delivered", width: 100 },
          {
            title: "Dropped on removal",
            dataIndex: "dropped_removed",
            key: "dropped_removed",
            width: 150,
            render: (count: number) => (count ? <Text type="warning">{count} events</Text> : <Text type="secondary">0</Text>),
          },
          {
            title: "Dead letter",
            dataIndex: "dead_letter",
            key: "dead_letter",
            width: 100,
            render: (count: number) => (count ? <Tag color="red">{count}</Tag> : <Text type="secondary">0</Text>),
          },
        ]}
      />
    </div>
  );
}

interface WebhookSource {
  name: string;
  kind: string;
  project_id?: string;
  description: string;
  enabled: boolean;
  url: string;
  event_kinds: string;
  accepted: number;
  refused: number;
  duplicates: number;
  last_received_at?: number | null;
  last_type?: string | null;
  last_refusal?: string | null;
  secret?: string | null;
}

function WebhookSources({ scope }: { scope: Scope }) {
  const client = useQueryClient();
  const [adding, setAdding] = useState(false);
  const [shownSecret, setShownSecret] = useState<WebhookSource | null>(null);
  const [form] = Form.useForm();
  const tenant = useQuery({
    queryKey: ["tenant-projects", scope.tenantId],
    queryFn: () => fetchTenant(scope.tenantId as string, true),
    enabled: Boolean(scope.tenantId) && adding,
  });
  const projectOptions = (tenant.data?.projects ?? [])
    .filter((p) => (p.status ?? "active") === "active")
    .map((p) => ({ value: p.id, label: p.name && p.name !== p.id ? `${p.name} (${p.id})` : p.id }));
  const list = useQuery({
    queryKey: ["webhooks", scope.tenantId],
    queryFn: () => request<{ sources: WebhookSource[] }>(scopedUrl("/api/v1/webhooks", scope)),
    enabled: Boolean(scope.tenantId),
    refetchInterval: 15_000,
  });
  const refresh = () => client.invalidateQueries({ queryKey: ["webhooks"] });
  const showSecret = (source: WebhookSource) => {
    if (source.secret) setShownSecret(source);
    else message.success(`${source.name}: secret set`);
    refresh();
  };
  const create = useMutation({
    mutationFn: (body: { name: string; kind: string; project_id?: string; description?: string; secret?: string }) =>
      request<WebhookSource>(scopedUrl("/api/v1/webhooks", scope), { method: "POST", body: JSON.stringify(body) }),
    onSuccess: (source) => {
      setAdding(false);
      form.resetFields();
      showSecret(source);
    },
    onError: (err: Error) => message.error(err.message),
  });
  const rotate = useMutation({
    mutationFn: (name: string) =>
      request<WebhookSource>(scopedUrl(`/api/v1/webhooks/${encodeURIComponent(name)}/rotate`, scope), {
        method: "POST",
        body: JSON.stringify({}),
      }),
    onSuccess: showSecret,
    onError: (err: Error) => message.error(err.message),
  });
  const toggle = useMutation({
    mutationFn: ({ name, enabled }: { name: string; enabled: boolean }) =>
      request<WebhookSource>(scopedUrl(`/api/v1/webhooks/${encodeURIComponent(name)}`, scope), {
        method: "PATCH",
        body: JSON.stringify({ enabled }),
      }),
    onSuccess: refresh,
    onError: (err: Error) => message.error(err.message),
  });
  const remove = useMutation({
    mutationFn: (name: string) =>
      request<{ deleted: string }>(scopedUrl(`/api/v1/webhooks/${encodeURIComponent(name)}`, scope), { method: "DELETE" }),
    onSuccess: (out) => {
      message.success(`${out.deleted} removed`);
      refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });

  return (
    <Card
      style={{ marginTop: 16 }}
      title={
        <Space>
          <ApiOutlined /> Webhook sources
        </Space>
      }
      extra={
        <Button size="small" icon={<PlusOutlined />} onClick={() => setAdding(true)} disabled={!scope.tenantId}>
          Add source
        </Button>
      }
    >
      <Text type="secondary">
        Senders whose requests reach this organization's handlers as <code>webhook.&lt;source&gt;.&lt;type&gt;</code>. A
        bundle's handler subscribes with <code>@motet.on("webhook.&lt;source&gt;.&lt;type&gt;")</code>.
      </Text>
      {list.error ? (
        <Alert style={{ marginTop: 12 }} type="error" showIcon message={(list.error as Error).message} />
      ) : (
        <Table
          style={{ marginTop: 12 }}
          size="small"
          rowKey="name"
          loading={list.isLoading}
          dataSource={list.data?.sources ?? []}
          pagination={false}
          locale={{ emptyText: "No webhook sources" }}
          columns={[
            {
              title: "Source",
              key: "name",
              render: (_: unknown, s: WebhookSource) => (
                <Space direction="vertical" size={0}>
                  <Space>
                    <Text strong>{s.name}</Text>
                    <Tag>{s.kind}</Tag>
                    <Tooltip title="The project its deliveries belong to: the handlers that receive them run there">
                      <Tag color="blue">{s.project_id || "default"}</Tag>
                    </Tooltip>
                  </Space>
                  {s.description ? <Text type="secondary">{s.description}</Text> : null}
                </Space>
              ),
            },
            {
              title: "URL",
              dataIndex: "url",
              key: "url",
              render: (url: string, s: WebhookSource) => (
                <Space direction="vertical" size={0}>
                  <Text copyable={{ text: url }} style={{ fontFamily: "monospace", fontSize: 12 }}>
                    {url}
                  </Text>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {s.event_kinds}
                  </Text>
                </Space>
              ),
            },
            {
              title: "Received",
              key: "received",
              width: 220,
              render: (_: unknown, s: WebhookSource) => (
                <Space direction="vertical" size={0}>
                  <Text>
                    {s.accepted} accepted · {s.duplicates} duplicates
                  </Text>
                  {s.refused ? (
                    <Tooltip title={s.last_refusal ?? undefined}>
                      <Text type="danger">{s.refused} refused</Text>
                    </Tooltip>
                  ) : null}
                  {s.last_received_at ? (
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      last {s.last_type} {when(s.last_received_at)}
                    </Text>
                  ) : null}
                </Space>
              ),
            },
            {
              title: "Enabled",
              key: "enabled",
              width: 90,
              render: (_: unknown, s: WebhookSource) => (
                <Switch size="small" checked={s.enabled} onChange={(enabled) => toggle.mutate({ name: s.name, enabled })} />
              ),
            },
            {
              title: "",
              key: "actions",
              width: 190,
              render: (_: unknown, s: WebhookSource) => (
                <Space>
                  <Popconfirm title="Set a new signing secret? The old one stops working at once." onConfirm={() => rotate.mutate(s.name)}>
                    <Button size="small" icon={<KeyOutlined />}>
                      Rotate
                    </Button>
                  </Popconfirm>
                  <Popconfirm title={`Remove ${s.name} and its secret?`} onConfirm={() => remove.mutate(s.name)}>
                    <Button size="small" danger>
                      Remove
                    </Button>
                  </Popconfirm>
                </Space>
              ),
            },
          ]}
        />
      )}
      <Modal
        title="Add a webhook source"
        open={adding}
        onCancel={() => setAdding(false)}
        onOk={() => form.submit()}
        confirmLoading={create.isPending}
        okText="Add"
      >
        <Form
          form={form}
          layout="vertical"
          initialValues={{ kind: "github", project_id: scope.projectId || "default" }}
          onFinish={(values) => create.mutate(values)}
        >
          <Form.Item name="name" label="Name" rules={[{ required: true, pattern: /^[a-z0-9][a-z0-9-]{0,39}$/, message: "a-z, 0-9 and -" }]}>
            <Input placeholder="github" />
          </Form.Item>
          <Form.Item name="kind" label="Kind (the sender's signature)">
            <Select
              options={[
                { value: "github", label: "GitHub (X-Hub-Signature-256)" },
                { value: "stripe", label: "Stripe (Stripe-Signature)" },
                { value: "generic", label: "Generic (X-Motet-Signature)" },
              ]}
            />
          </Form.Item>
          <Form.Item
            name="project_id"
            label="Project"
            extra="Its deliveries belong to this project: the handlers that receive them run there."
          >
            <Select
              loading={tenant.isLoading}
              options={projectOptions.length ? projectOptions : [{ value: "default", label: "default" }]}
            />
          </Form.Item>
          <Form.Item name="description" label="Description">
            <Input placeholder="What the source is for" />
          </Form.Item>
          <Form.Item name="secret" label="Signing secret" extra="Leave empty to generate one; Stripe issues its own (whsec_...).">
            <Input.Password placeholder="generated when empty" />
          </Form.Item>
        </Form>
      </Modal>
      <Modal
        title={`Signing secret for ${shownSecret?.name ?? ""}`}
        open={Boolean(shownSecret)}
        onCancel={() => setShownSecret(null)}
        footer={<Button onClick={() => setShownSecret(null)}>Done</Button>}
      >
        <Space direction="vertical" style={{ width: "100%" }}>
          <Alert type="warning" showIcon message="Shown once. Give it to the sender now; it is never shown again." />
          <Text copyable={{ text: shownSecret?.secret ?? "" }} style={{ fontFamily: "monospace" }}>
            {shownSecret?.secret}
          </Text>
          <Text type="secondary">Sender URL:</Text>
          <Text copyable={{ text: shownSecret?.url ?? "" }} style={{ fontFamily: "monospace", fontSize: 12 }}>
            {shownSecret?.url}
          </Text>
        </Space>
      </Modal>
    </Card>
  );
}

export function HandlersPage({ scope }: HandlersPageProps) {
  const client = useQueryClient();
  const [expanded, setExpanded] = useState<string[]>([]);
  const list = useQuery({
    queryKey: ["handlers", scope.tenantId],
    queryFn: () => request<HandlerList>(scopedUrl("/api/v1/handlers", scope)),
    enabled: Boolean(scope.tenantId),
    refetchInterval: 10_000,
  });
  const pause = useMutation({
    mutationFn: ({ id, paused }: { id: string; paused: boolean }) =>
      request<Handler>(scopedUrl(`/api/v1/handlers/${encodeURIComponent(id)}`, scope), {
        method: "PATCH",
        body: JSON.stringify({ paused }),
      }),
    onSuccess: (row) => {
      message.success(`${row.id} ${row.paused ? "paused" : "resumed"}`);
      client.invalidateQueries({ queryKey: ["handlers"] });
    },
    onError: (err: Error) => message.error(err.message),
  });

  const columns = [
    {
      title: "Handler",
      key: "id",
      render: (_: unknown, row: Handler) => (
        <Space direction="vertical" size={0}>
          <Text strong>{row.handler}</Text>
          <Link to={scopedPath("/tools/bundles", scope)}>
            <Text type="secondary">{row.bundle_id}</Text>
          </Link>
        </Space>
      ),
    },
    {
      title: "When",
      dataIndex: "kinds",
      key: "kinds",
      render: (kinds: string[], row: Handler) => (
        <Space size={[4, 4]} wrap>
          {kinds.map((kind) => (
            <Tag key={kind}>{kind}</Tag>
          ))}
          {Object.keys(row.where).length ? (
            <Tooltip title={JSON.stringify(row.where)}>
              <Tag color="blue">filtered</Tag>
            </Tooltip>
          ) : null}
          {row.scope === "tenant" ? <Tag color="orange">organization-wide</Tag> : null}
        </Space>
      ),
    },
    { title: "Runs as", dataIndex: "run_as", key: "run_as", width: 160, ellipsis: true },
    {
      title: "State",
      key: "state",
      width: 110,
      render: (_: unknown, row: Handler) =>
        row.paused ? (
          <Tooltip title={row.paused_by ? `Paused by ${row.paused_by}` : undefined}>
            <Badge status="warning" text="paused" />
          </Tooltip>
        ) : (
          <Badge status="success" text="active" />
        ),
    },
    {
      title: "Delivered",
      key: "delivered",
      width: 140,
      render: (_: unknown, row: Handler) => (
        <Space direction="vertical" size={0}>
          <Text>{row.delivered} events</Text>
          {row.failed_tries ? <Text type="danger">{row.failed_tries} failed tries</Text> : null}
        </Space>
      ),
    },
    {
      title: "Waiting",
      key: "waiting",
      width: 200,
      render: (_: unknown, row: Handler) => <Waiting row={row} />,
    },
    {
      title: "Dead letter",
      dataIndex: "dead_letter",
      key: "dead_letter",
      width: 100,
      render: (count: number) => (count ? <Tag color="red">{count}</Tag> : <Text type="secondary">0</Text>),
    },
    {
      title: "Last delivery",
      key: "last",
      width: 180,
      render: (_: unknown, row: Handler) => (
        <Tooltip title={row.last_error ?? undefined}>
          <Text type={row.last_status === "failed" ? "danger" : undefined}>
            {when(row.last_status === "failed" ? row.last_failure_at : row.last_delivery_at) || "never"}
          </Text>
        </Tooltip>
      ),
    },
    {
      title: "",
      key: "actions",
      width: 110,
      render: (_: unknown, row: Handler) => (
        <Button
          size="small"
          icon={row.paused ? <PlayCircleOutlined /> : <PauseCircleOutlined />}
          loading={pause.isPending && pause.variables?.id === row.id}
          onClick={() => pause.mutate({ id: row.id, paused: !row.paused })}
        >
          {row.paused ? "Resume" : "Pause"}
        </Button>
      ),
    },
  ];

  return (
    <div>
      <Title level={3}>
        <NodeIndexOutlined /> Handlers
      </Title>
      <Text type="secondary">
        The event handlers of this organization's bundles: what wakes each one, who it runs as, and how its deliveries went.
        Delivery is at least once; a batch that fails three tries goes to the dead letter, where you can replay it.
      </Text>
      <Card style={{ marginTop: 16 }}>
        {!scope.tenantId ? (
          <Empty description="Choose an organization in the header: handlers are read one organization at a time" />
        ) : list.error ? (
          <Alert type="error" showIcon message={(list.error as Error).message} />
        ) : (
          <>
            {list.data &&
            (list.data.stream_backlog > 0 || list.data.dropped_depth > 0 || list.data.held_publish_rate > 0) ? (
              <Alert
                style={{ marginBottom: 12 }}
                type={list.data.dropped_depth > 0 ? "warning" : "info"}
                showIcon
                message={`${list.data.stream_backlog} event(s) waiting to be matched · ${list.data.dropped_depth} dropped past the handler depth cap · matching held ${list.data.held_publish_rate}× by a bundle's publish rate`}
              />
            ) : null}
            <Table
              rowKey="id"
              loading={list.isLoading}
              dataSource={list.data?.handlers ?? []}
              columns={columns}
              pagination={false}
              locale={{ emptyText: "No installed bundle declares an event handler" }}
              expandable={{
                expandedRowKeys: expanded,
                onExpandedRowsChange: (keys) => setExpanded(keys as string[]),
                expandedRowRender: (row: Handler) => <DeadLetter scope={scope} handler={row} />,
              }}
            />
            {list.data?.removed?.length ? <RemovedHandlers rows={list.data.removed} /> : null}
          </>
        )}
      </Card>
      {scope.tenantId ? <WebhookSources scope={scope} /> : null}
    </div>
  );
}
