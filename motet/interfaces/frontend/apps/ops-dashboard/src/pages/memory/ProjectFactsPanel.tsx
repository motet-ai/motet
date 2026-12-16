/**
 * Motet - Ops Dashboard - Project facts (Manage › Memory)
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-13
 *
 * Description:
 *     The Project facts tab of Manage › Memory: facts every agent in the
 *     project uses for every person ("Our fiscal year starts in April").
 *     An admin's are taken as true; a bundle's (``memory: project_write``)
 *     reach agents labelled with the bundle's name. Lists them with their
 *     text and writer (GET /facts/project), filtered by bundle, replaced
 *     ones on request; adds one (POST /facts/project: text, kind, subject,
 *     pinned) and forgets one (DELETE /facts/project/{id}). A new fact with
 *     the subject of a current one replaces it; the same text again stores
 *     nothing, and the page says which happened.
 *
 *     "Waiting for review" lists a bundle's facts held until an admin
 *     approves (POST /facts/project/{id}/approve: it becomes current) or
 *     rejects them (POST /facts/project/{id}/reject: it is deleted). A fact
 *     held because it would replace an admin's or another bundle's says
 *     so. With a bundle chosen in the filter, "Forget every fact from this
 *     bundle" deletes them all (POST /facts/project/forget-bundle), and a
 *     link opens the bundle's Audit rows (task ``bundle:<name>``). Each of
 *     these writes an Audit row first.
 *
 * Usage:
 *     <ProjectFactsPanel scope={scope} />
 *
 * Notes:
 *     - Project facts are the organization's, not a person's, so they are
 *       readable here without the recorded View.
 *     - One read (replaced facts included) feeds every section; the
 *       sections are filtered here.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Empty,
  Form,
  Input,
  Popconfirm,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { CheckOutlined, CloseOutlined, DeleteOutlined, PlusOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { message } from "../../antdApp";
import {
  FACT_KINDS,
  FACT_TEXT_MAX,
  approveProjectFact,
  bundleFactsAuditPath,
  createProjectFact,
  factBundles,
  fetchProjectFacts,
  forgetBundleProjectFacts,
  forgetProjectFact,
  kindLabel,
  projectFactGroup,
  projectFactWriter,
  rejectProjectFact,
  type Fact,
  type FactKind,
  type NewProjectFact,
} from "../../api/memoryFacts";
import type { Scope } from "../../hooks/useScope";
import { KindTag, StatusTag, When } from "./FactTags";

const { Paragraph, Text } = Typography;
const { TextArea } = Input;

interface FormValues {
  text: string;
  kind: FactKind;
  subject?: string;
  pinned: boolean;
}

export function ProjectFactsPanel({ scope }: { scope: Scope }) {
  const queryClient = useQueryClient();
  const [form] = Form.useForm<FormValues>();
  const [showReplaced, setShowReplaced] = useState(false);
  const [bundle, setBundle] = useState<string | null>(null);
  const queryKey = ["memory-project-facts", scope.tenantId, scope.projectId];

  const facts = useQuery({
    queryKey,
    queryFn: () => fetchProjectFacts(scope, true),
  });
  const all = facts.data?.facts ?? [];
  const bundles = factBundles(all);
  const ofBundle = bundle ? all.filter((f) => f.bundle_id === bundle) : all;
  const waiting = ofBundle.filter((f) => projectFactGroup(f) === "review");
  const rows = ofBundle.filter((f) => {
    const group = projectFactGroup(f);
    return group === "current" || (showReplaced && group === "superseded");
  });

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["memory-project-facts", scope.tenantId, scope.projectId] });
    void queryClient.invalidateQueries({ queryKey: ["memory-fact-summary", scope.tenantId, scope.projectId] });
  };

  const create = useMutation({
    mutationFn: (fact: NewProjectFact) => createProjectFact(scope, fact),
    onSuccess: (result) => {
      if (result.duplicate_of) {
        message.info("That fact is already a current project fact; nothing new was stored.");
      } else if (result.superseded.length) {
        const n = result.superseded.length;
        message.success(`Added. It replaces ${n} older project ${n === 1 ? "fact" : "facts"} with the same subject.`);
      } else {
        message.success("Added. Agents in this project use it from the next turn.");
      }
      form.resetFields();
      refresh();
    },
  });

  const forget = useMutation({
    mutationFn: (factId: string) => forgetProjectFact(scope, factId),
    onSuccess: (result) => {
      const older = result.cascaded.length;
      message.success(
        older ? `Forgotten, with ${older} older ${older === 1 ? "fact" : "facts"} it replaced.` : "Forgotten.",
      );
      refresh();
    },
    onError: (error) => message.error(`Could not forget the project fact: ${(error as Error).message}`),
  });

  const approve = useMutation({
    mutationFn: (factId: string) => approveProjectFact(scope, factId),
    onSuccess: (result) => {
      const n = result.superseded.length;
      message.success(
        n ? `Approved. It replaces ${n} older project ${n === 1 ? "fact" : "facts"}.` : "Approved. Agents use it from the next turn.",
      );
      refresh();
    },
    onError: (error) => message.error(`Could not approve the fact: ${(error as Error).message}`),
  });

  const reject = useMutation({
    mutationFn: (factId: string) => rejectProjectFact(scope, factId),
    onSuccess: () => {
      message.success("Rejected. No agent ever used it.");
      refresh();
    },
    onError: (error) => message.error(`Could not reject the fact: ${(error as Error).message}`),
  });

  const forgetBundle = useMutation({
    mutationFn: (bundleId: string) => forgetBundleProjectFacts(scope, bundleId),
    onSuccess: (result) => {
      message.success(`Forgot ${result.deleted} project ${result.deleted === 1 ? "fact" : "facts"} from the bundle.`);
      setBundle(null);
      refresh();
    },
    onError: (error) => message.error(`Could not forget the bundle's facts: ${(error as Error).message}`),
  });

  const textColumn = {
    title: "Fact",
    key: "text",
    render: (_: unknown, row: Fact) => (
      <Space orientation="vertical" size={0}>
        <Text delete={row.status === "superseded"}>{row.text}</Text>
        {row.subject ? (
          <Text type="secondary" style={{ fontSize: 12 }}>
            About: {row.subject}
          </Text>
        ) : null}
      </Space>
    ),
  };
  const writerColumn = {
    title: "Written by",
    key: "writer",
    width: 160,
    render: (_: unknown, row: Fact) =>
      row.source === "bundle" ? (
        <Tooltip title="Agents see it labelled with the bundle's name, as the bundle's claim">
          <Tag color="geekblue">{projectFactWriter(row)}</Tag>
        </Tooltip>
      ) : (
        <Tag>{projectFactWriter(row)}</Tag>
      ),
  };

  const reviewColumns: ColumnsType<Fact> = [
    textColumn,
    writerColumn,
    { title: "Kind", dataIndex: "kind", key: "kind", width: 120, render: (kind: string) => <KindTag kind={kind} /> },
    {
      title: "Why it waits",
      key: "why",
      width: 200,
      render: (_: unknown, row: Fact) =>
        row.conflicts_with?.length ? (
          <Text type="warning">It would replace a fact an admin or another bundle wrote</Text>
        ) : (
          <Text type="secondary">Your memory policy reviews this bundle's facts</Text>
        ),
    },
    { title: "Written", dataIndex: "created_at", key: "created_at", width: 110, render: (v: string) => <When value={v} /> },
    {
      title: "",
      key: "actions",
      width: 190,
      render: (_: unknown, row: Fact) => (
        <Space size={4}>
          <Button
            size="small"
            type="primary"
            icon={<CheckOutlined />}
            loading={approve.isPending && approve.variables === row.id}
            onClick={() => approve.mutate(row.id)}
          >
            Approve
          </Button>
          <Popconfirm
            title="Reject this fact?"
            description="It is deleted. No agent has used it."
            okText="Reject"
            okButtonProps={{ danger: true }}
            onConfirm={() => reject.mutateAsync(row.id).catch(() => undefined)}
          >
            <Button size="small" danger icon={<CloseOutlined />} loading={reject.isPending && reject.variables === row.id}>
              Reject
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const columns: ColumnsType<Fact> = [
    textColumn,
    writerColumn,
    { title: "Kind", dataIndex: "kind", key: "kind", width: 120, render: (kind: string) => <KindTag kind={kind} /> },
    {
      title: "Status",
      dataIndex: "status",
      key: "status",
      width: 170,
      render: (status: string, row: Fact) => (
        <Space size={[0, 4]} wrap>
          <StatusTag status={status} />
          {row.pinned ? (
            <Tooltip title="Given to the agent on every turn">
              <Tag color="purple">Pinned</Tag>
            </Tooltip>
          ) : null}
        </Space>
      ),
    },
    { title: "Added", dataIndex: "created_at", key: "created_at", width: 110, render: (v: string) => <When value={v} /> },
    {
      title: "",
      key: "actions",
      width: 100,
      render: (_: unknown, row: Fact) => (
        <Popconfirm
          title="Forget this project fact?"
          description="Agents stop using it. Older project facts it replaced are forgotten with it."
          okText="Forget"
          okButtonProps={{ danger: true }}
          onConfirm={() => forget.mutateAsync(row.id).catch(() => undefined)}
        >
          <Button size="small" danger type="text" icon={<DeleteOutlined />} loading={forget.isPending && forget.variables === row.id}>
            Forget
          </Button>
        </Popconfirm>
      ),
    },
  ];

  return (
    <Space orientation="vertical" size={16} style={{ width: "100%" }}>
      <Paragraph type="secondary" style={{ margin: 0 }}>
        Project facts are what every agent in this project should know about your organization. Agents take the facts
        you write as true for everyone in the project, so write them as plain statements: "Our fiscal year starts in
        April." A bundle allowed to write project facts adds its own; agents see those labelled with the bundle's name.
      </Paragraph>

      {waiting.length ? (
        <Card size="small" title={`Waiting for review (${waiting.length})`}>
          <Paragraph type="secondary" style={{ marginTop: 0 }}>
            Bundles wrote these facts. No agent uses them until you approve them. Approving or rejecting is recorded in
            Audit.
          </Paragraph>
          <Table<Fact>
            rowKey="id"
            size="small"
            columns={reviewColumns}
            dataSource={waiting}
            pagination={{ pageSize: 20, hideOnSinglePage: true }}
          />
        </Card>
      ) : null}

      <Card size="small" title="Add a project fact">
        <Form<FormValues>
          form={form}
          layout="vertical"
          initialValues={{ kind: "knowledge", pinned: false }}
          onFinish={(values) =>
            create.mutate({
              text: values.text.trim(),
              kind: values.kind,
              subject: values.subject?.trim() || undefined,
              pinned: values.pinned,
            })
          }
        >
          <Form.Item
            name="text"
            label="Fact"
            rules={[{ required: true, whitespace: true, message: "Write the fact" }]}
            style={{ marginBottom: 12 }}
          >
            <TextArea
              maxLength={FACT_TEXT_MAX}
              autoSize={{ minRows: 2, maxRows: 6 }}
              placeholder="Our fiscal year starts in April."
            />
          </Form.Item>
          <Space wrap align="start" size={16}>
            <Form.Item name="kind" label="Kind" style={{ marginBottom: 12 }}>
              <Select
                style={{ width: 170 }}
                options={FACT_KINDS.map((k) => ({ value: k, label: kindLabel(k) }))}
              />
            </Form.Item>
            <Form.Item
              name="subject"
              label="About (optional)"
              tooltip="A short topic such as 'fiscal year'. A new project fact about the same topic replaces this one."
              style={{ marginBottom: 12 }}
            >
              <Input style={{ width: 240 }} maxLength={200} placeholder="fiscal year" />
            </Form.Item>
            <Form.Item
              name="pinned"
              label="Every turn"
              valuePropName="checked"
              tooltip="Pinned facts are given to the agent on every turn, not only when they match the question. Keep these few and short."
              style={{ marginBottom: 12 }}
            >
              <Switch />
            </Form.Item>
          </Space>
          {create.isError ? (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 12 }}
              title="The fact was not added"
              description={(create.error as Error).message}
            />
          ) : null}
          <div>
            <Button type="primary" htmlType="submit" icon={<PlusOutlined />} loading={create.isPending}>
              Add fact
            </Button>
          </div>
        </Form>
      </Card>

      <Card
        size="small"
        title={`Project facts${facts.data ? ` (${rows.length})` : ""}`}
        extra={
          <Space wrap>
            {bundles.length ? (
              <Select
                allowClear
                size="small"
                style={{ width: 200 }}
                placeholder="Every writer"
                value={bundle ?? undefined}
                onChange={(value?: string) => setBundle(value ?? null)}
                options={bundles.map((b) => ({ value: b, label: `Bundle ${b}` }))}
              />
            ) : null}
            {bundle ? (
              <Link to={bundleFactsAuditPath(scope, bundle, facts.data?.tenant_id)}>Its Audit rows</Link>
            ) : null}
            {bundle ? (
              <Popconfirm
                title={`Forget every fact from ${bundle}?`}
                description="Its current, waiting and replaced project facts are deleted. Recorded in Audit."
                okText="Forget all"
                okButtonProps={{ danger: true }}
                onConfirm={() => forgetBundle.mutateAsync(bundle).catch(() => undefined)}
              >
                <Button size="small" danger icon={<DeleteOutlined />} loading={forgetBundle.isPending}>
                  Forget every fact from this bundle
                </Button>
              </Popconfirm>
            ) : null}
            <Checkbox checked={showReplaced} onChange={(e) => setShowReplaced(e.target.checked)}>
              Show replaced facts
            </Checkbox>
          </Space>
        }
      >
        {facts.isError ? (
          <Alert
            type="error"
            showIcon
            style={{ marginBottom: 12 }}
            title="Could not load the project facts"
            description={(facts.error as Error).message}
            action={<Button size="small" onClick={() => facts.refetch()}>Retry</Button>}
          />
        ) : null}
        <Table<Fact>
          rowKey="id"
          size="small"
          columns={columns}
          dataSource={rows}
          loading={facts.isLoading}
          pagination={{ pageSize: 50, hideOnSinglePage: true }}
          locale={{
            emptyText: facts.isError ? (
              " "
            ) : (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description="No project facts yet. Add the facts every agent here should know, such as when your fiscal year starts or which office a team works from."
              />
            ),
          }}
        />
      </Card>
    </Space>
  );
}
