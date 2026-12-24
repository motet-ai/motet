/**
 * Motet - Ops Dashboard - Model Endpoints Card
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Credentials › Model keys, below the provider keys: the organization's
 *     model endpoints (its own servers, called over Chat Completions or
 *     Responses) and the platform's. An admin adds, changes and removes its
 *     own; a sign-in is typed once and only summarised afterwards.
 *
 *     Data: /api/v1/model-endpoints (see ../../api/modelEndpoints.ts).
 *
 * Notes:
 *     Editing keeps the stored sign-in unless "Change the sign-in" is on; a
 *     new address needs it given again, which the API says.
 */
import { useState } from "react";
import { Alert, Button, Card, Checkbox, Form, Input, InputNumber, Modal, Popconfirm, Select, Space, Switch, Table, Tag,
  Typography } from "antd";
import { MinusCircleOutlined, PlusOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ColumnsType } from "antd/es/table";
import { message } from "../../antdApp";
import {
  fetchModelEndpoints,
  modelEndpointsQueryKey,
  removeModelEndpoint,
  saveModelEndpoint,
  type OwnEndpoint,
} from "../../api/modelEndpoints";
import {
  CAPABILITY_LABELS,
  NEW_MODEL,
  PROTOCOL_LABELS,
  editForm,
  parseHeaders,
  saveBody,
  signInText,
  type EndpointForm,
} from "../../api/modelEndpointRules";

const { Text } = Typography;

const options = <K extends string>(labels: Record<K, string>) =>
  (Object.keys(labels) as K[]).map((value) => ({ value, label: labels[value] }));

export function ModelEndpointsCard({ tenantId }: { tenantId: string | null }) {
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState<"new" | OwnEndpoint | null>(null);
  const [form] = Form.useForm<EndpointForm>();
  const query = useQuery({
    queryKey: modelEndpointsQueryKey(tenantId),
    queryFn: () => fetchModelEndpoints(tenantId),
    retry: false,
  });
  const refresh = async () => {
    await queryClient.invalidateQueries({ queryKey: modelEndpointsQueryKey(tenantId) });
    await queryClient.invalidateQueries({ queryKey: ["models"] });
  };
  const close = () => { setEditing(null); form.resetFields(); };

  const save = useMutation({
    mutationFn: async (values: EndpointForm) => saveModelEndpoint(values.name!.trim(), tenantId, saveBody(values)),
    onSuccess: async () => { message.success("Endpoint saved"); close(); await refresh(); },
    onError: (err: Error) => message.error(err.message),
  });
  const remove = useMutation({
    mutationFn: (name: string) => removeModelEndpoint(name, tenantId),
    onSuccess: refresh,
    onError: (err: Error) => message.error(err.message),
  });

  const open = (endpoint: "new" | OwnEndpoint) => {
    setEditing(endpoint);
    form.resetFields();
    form.setFieldsValue(endpoint === "new"
      ? { protocol: "chat_completions", sign_in_kind: "api_key", keep_sign_in: false, models: [NEW_MODEL] }
      : editForm(endpoint));
  };

  const columns: ColumnsType<OwnEndpoint> = [
    { title: "Name", dataIndex: "name", key: "name", width: 140, render: (name: string) => <Text strong>{name}</Text> },
    {
      title: "Server",
      key: "server",
      render: (_: unknown, row) => (
        <Space direction="vertical" size={0}>
          <Text>{row.base_url}</Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {PROTOCOL_LABELS[row.protocol]} · {signInText(row.sign_in)}
          </Text>
          {row.not_used_reason ? <Text type="warning" style={{ fontSize: 12 }}>Not used: {row.not_used_reason}</Text> : null}
        </Space>
      ),
    },
    {
      title: "Models",
      key: "models",
      render: (_: unknown, row) => <Space size={4} wrap>{row.models.map((m) => <Tag key={m.name}>{m.display_name || m.name}</Tag>)}</Space>,
    },
    {
      title: "",
      key: "actions",
      width: 150,
      render: (_: unknown, row) => (
        <Space size={4}>
          <Button size="small" onClick={() => open(row)}>Edit</Button>
          <Popconfirm title={`Remove ${row.name}?`} description="Its models leave the model list and its sign-in is deleted."
                      onConfirm={() => remove.mutate(row.name)}>
            <Button size="small" danger>Remove</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const data = query.data;
  return (
    <Card
      size="small"
      title="Model endpoints"
      style={{ marginTop: 16 }}
      extra={data?.own_endpoints_allowed ? <Button size="small" onClick={() => open("new")}>Add endpoint</Button> : null}
    >
      <Text type="secondary" style={{ display: "block", marginBottom: 12 }}>
        Servers of your own that your organization's agents call: a model server or a gateway that answers Chat
        Completions or Responses, on a public https address.
      </Text>
      {query.error ? (
        <Alert type="error" showIcon title="Could not load model endpoints" description={(query.error as Error).message}
               style={{ marginBottom: 12 }} />
      ) : null}
      {data && !data.own_endpoints_allowed ? (
        <Alert type="info" showIcon title="The platform does not let this organization use endpoints of its own."
               style={{ marginBottom: 12 }} />
      ) : null}
      <Table<OwnEndpoint>
        size="small"
        rowKey="name"
        loading={query.isLoading}
        dataSource={data?.endpoints || []}
        columns={columns}
        pagination={false}
        locale={{ emptyText: "No endpoints of your own" }}
      />
      {data?.platform_endpoints.length ? (
        <div style={{ marginTop: 12 }}>
          <Text type="secondary">From the platform: </Text>
          {data.platform_endpoints.map((e) => (
            <Tag key={e.name}>{e.name}: {e.models.map((m) => m.display_name || m.name).join(", ")}</Tag>
          ))}
        </div>
      ) : null}
      <Modal
        open={editing !== null}
        title={editing === "new" ? "Add a model endpoint" : editing ? `Edit ${editing.name}` : ""}
        okText="Save"
        width={720}
        confirmLoading={save.isPending}
        onCancel={close}
        onOk={() => form.validateFields().then((values) => save.mutate(values))}
        destroyOnHidden
      >
        <Form form={form} layout="vertical">
          <Form.Item name="name" label="Name" rules={[{ required: true }]}
                     extra="Its models are picked as name:model. Lower-case letters, digits and hyphens.">
            <Input disabled={editing !== "new"} placeholder="acme-gpu" />
          </Form.Item>
          <Form.Item name="base_url" label="Address" rules={[{ required: true }]}>
            <Input placeholder="https://llm.example.com/v1" />
          </Form.Item>
          <Form.Item name="protocol" label="Protocol">
            <Select options={options(PROTOCOL_LABELS)} />
          </Form.Item>
          <Form.Item name="keep_sign_in" label="Change the sign-in" hidden={editing === "new"} valuePropName="checked"
                     getValueProps={(keep) => ({ checked: !keep })} getValueFromEvent={(change: boolean) => !change}>
            <Switch />
          </Form.Item>
          <Form.Item noStyle shouldUpdate>
            {({ getFieldValue }) => {
              if (getFieldValue("keep_sign_in")) return null;
              const kind = getFieldValue("sign_in_kind");
              return (
                <>
                  <Form.Item name="sign_in_kind" label="Sign in with">
                    <Select options={[
                      { value: "api_key", label: "an API key" },
                      { value: "password", label: "a username and password" },
                      { value: "headers", label: "secret headers only" },
                      { value: "none", label: "nothing" },
                    ]} />
                  </Form.Item>
                  {kind === "api_key" ? (
                    <Form.Item name="api_key" label="API key" rules={[{ required: true }]}>
                      <Input.Password autoComplete="new-password" />
                    </Form.Item>
                  ) : null}
                  {kind === "password" ? (
                    <Space style={{ display: "flex" }}>
                      <Form.Item name="username" label="Username" rules={[{ required: true }]}><Input autoComplete="off" /></Form.Item>
                      <Form.Item name="password" label="Password" rules={[{ required: true }]}>
                        <Input.Password autoComplete="new-password" />
                      </Form.Item>
                    </Space>
                  ) : null}
                  {kind !== "none" ? (
                    <Form.Item name="headers" label={kind === "headers" ? "Secret headers" : "Secret headers (optional)"}
                               extra="One per line, name: value. Never shown again."
                               rules={[{ required: kind === "headers" },
                                 { validator: (_, v) => { try { parseHeaders(v || ""); return Promise.resolve(); } catch (e) { return Promise.reject(e); } } }]}>
                      <Input.TextArea rows={2} autoComplete="off" placeholder="x-gateway-key: …" />
                    </Form.Item>
                  ) : null}
                </>
              );
            }}
          </Form.Item>
          <Form.List name="models">
            {(rows, { add, remove: drop }) => (
              <>
                {rows.map((row) => (
                  <Card key={row.key} size="small" style={{ marginBottom: 12 }} title={`Model ${row.name + 1}`}
                        extra={rows.length > 1 ? <Button size="small" type="text" icon={<MinusCircleOutlined />}
                                                         aria-label="Remove this model" onClick={() => drop(row.name)} /> : null}>
                    <Space wrap align="start">
                      <Form.Item name={[row.name, "name"]} label="Name on the server" rules={[{ required: true }]}>
                        <Input placeholder="qwen3:8b" />
                      </Form.Item>
                      <Form.Item name={[row.name, "display_name"]} label="Shown as (optional)"><Input /></Form.Item>
                      <Form.Item name={[row.name, "context_window_tokens"]} label="Context window (tokens)" rules={[{ required: true }]}>
                        <InputNumber min={1024} style={{ width: 160 }} />
                      </Form.Item>
                      <Form.Item name={[row.name, "max_output_tokens"]} label="Longest reply (tokens)">
                        <InputNumber min={1} style={{ width: 160 }} />
                      </Form.Item>
                    </Space>
                    <Form.Item name={[row.name, "capabilities"]} style={{ marginBottom: 8 }}>
                      <Checkbox.Group options={options(CAPABILITY_LABELS)} />
                    </Form.Item>
                    <Space wrap>
                      <Form.Item name={[row.name, "price_in"]} label="Input $/1M (optional)"><InputNumber min={0} /></Form.Item>
                      <Form.Item name={[row.name, "price_out"]} label="Output $/1M"><InputNumber min={0} /></Form.Item>
                      <Form.Item name={[row.name, "price_cached"]} label="Cached input $/1M"><InputNumber min={0} /></Form.Item>
                    </Space>
                  </Card>
                ))}
                <Button size="small" icon={<PlusOutlined />} onClick={() => add(NEW_MODEL)}>Add model</Button>
              </>
            )}
          </Form.List>
          <Text type="secondary" style={{ display: "block", marginTop: 12, fontSize: 12 }}>
            The context window must match what the server is set to. A model with no price is recorded without a cost
            and does not count against a dollar budget.
          </Text>
        </Form>
      </Modal>
    </Card>
  );
}
