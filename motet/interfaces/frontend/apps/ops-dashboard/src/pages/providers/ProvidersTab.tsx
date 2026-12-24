/**
 * Motet - Ops Dashboard - Providers Tab
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     The Models page's Providers tab: one row per model provider for the
 *     selected organization: whose key a call would use (its own, the
 *     platform's, none), its own key's last four characters, endpoint,
 *     when it was set and last tested, and whether the platform's key may
 *     be used. Admins set, replace, test and remove the organization's keys;
 *     a key is stored only when the provider accepts it. Any admin may switch
 *     a provider to "own key only" for its organization; the allowance on
 *     platform-paid spend and the markup are shown, and a platform admin
 *     edits the platform's terms (the organization's override, or the
 *     default with the platform selected) in PolicyTermsModal.
 *
 *     Data: /api/v1/providers (see ../../api/providers.ts).
 *
 * Notes:
 *     A key is typed into a password field, sent once and cleared; it is
 *     never shown again. Prices are "model=input/output" lines in USD per
 *     million tokens.
 */
import { useState } from "react";
import { Alert, Button, Form, Input, Modal, Popconfirm, Space, Switch, Table, Tag, Tooltip, Typography } from "antd";
import { message } from "../../antdApp";
import { WarningOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ColumnsType } from "antd/es/table";
import { PolicyTermsModal } from "./PolicyTermsModal";
import { money } from "../../api/costRules";
import {
  fetchPolicy,
  fetchProviders,
  providersQueryKey,
  setTenantPolicy,
  removeProviderKey,
  setProviderKey,
  testProviderKey,
  type ModelPrice,
  type ProviderStatus,
} from "../../api/providers";

const { Text } = Typography;

interface ProvidersTabProps {
  /** The organization shown; null means the signed-in admin's own. */
  tenantId: string | null;
}

function when(iso: string | null): string {
  if (!iso) return "";
  return new Date(`${iso}${iso.endsWith("Z") ? "" : "Z"}`).toLocaleString();
}

export function sourceTag(source: ProviderStatus["key_source"]) {
  if (source === "tenant" || source === "principal") return <Tag color="blue">your key</Tag>;
  if (source === "platform") return <Tag>platform key</Tag>;
  return <Tag color="red">no key</Tag>;
}

function parsePrices(text: string): Record<string, ModelPrice> {
  const out: Record<string, ModelPrice> = {};
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    if (!line) continue;
    const match = /^([^=\s]+)\s*=\s*([0-9.]+)\s*\/\s*([0-9.]+)$/.exec(line);
    if (!match) throw new Error(`"${line}": expected model=input/output`);
    out[match[1]] = { input_per_mtok: Number(match[2]), output_per_mtok: Number(match[3]) };
  }
  return out;
}

function pricesText(models: Record<string, ModelPrice> | undefined): string {
  return Object.entries(models || {})
    .map(([model, p]) => `${model}=${p.input_per_mtok}/${p.output_per_mtok}`)
    .join("\n");
}

export function ProvidersTab({ tenantId }: ProvidersTabProps) {
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState<ProviderStatus | null>(null);
  const [termsOpen, setTermsOpen] = useState(false);
  const [form] = Form.useForm();

  const query = useQuery({
    queryKey: providersQueryKey(tenantId),
    queryFn: () => fetchProviders(tenantId),
    retry: false,
  });
  const refresh = () => queryClient.invalidateQueries({ queryKey: providersQueryKey(tenantId) });

  const save = useMutation({
    mutationFn: async (values: Record<string, string>) => {
      const models = parsePrices(values.prices || "");
      return setProviderKey(editing!.provider, tenantId, {
        api_key: values.api_key,
        base_url: values.base_url || null,
        organization: values.organization || null,
        project: values.project || null,
        models,
      });
    },
    onSuccess: async (answer) => {
      if (answer.ok) {
        message.success(answer.message);
        setEditing(null);
        form.resetFields();
      } else {
        message.error(`Not stored: ${answer.message}`);
      }
      await refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });
  const test = useMutation({
    mutationFn: (provider: string) => testProviderKey(provider, tenantId),
    onSuccess: async (answer) => {
      (answer.ok ? message.success : message.error)(answer.message);
      await refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });
  // "Own key only" is the organization's own choice; a platform admin's save keeps the rest of the override.
  const ownKeyOnly = useMutation({
    mutationFn: async ({ provider, on }: { provider: string; on: boolean }) => {
      const org = query.data!.tenant_id;
      const current = query.data!.providers.filter((p) => p.own_key_only).map((p) => p.provider);
      const next = on ? [...new Set([...current, provider])] : current.filter((p) => p !== provider);
      if (!query.data!.policy_editable) return setTenantPolicy(org, { own_keys_only: next });
      const policy = await fetchPolicy(org);
      return setTenantPolicy(org, { ...(policy.override || {}), own_keys_only: next });
    },
    onSuccess: refresh,
    onError: (err: Error) => message.error(err.message),
  });
  const remove = useMutation({
    mutationFn: (provider: string) => removeProviderKey(provider, tenantId),
    onSuccess: refresh,
    onError: (err: Error) => message.error(err.message),
  });

  const columns: ColumnsType<ProviderStatus> = [
    { title: "Provider", dataIndex: "label", key: "label", width: 110, render: (label: string) => <Text strong>{label}</Text> },
    {
      title: "Calls use",
      key: "key_source",
      width: 120,
      render: (_: unknown, row) => (
        <Tooltip title={row.refusal ? `No key: ${row.refusal.replace(/_/g, " ")}` : undefined}>
          {sourceTag(row.key_source)}
        </Tooltip>
      ),
    },
    {
      title: "Your key",
      key: "own_key",
      render: (_: unknown, row) => {
        const own = row.own_key;
        if (!own) return <Text type="secondary">not set</Text>;
        return (
          <Space direction="vertical" size={0}>
            <Space size={6} wrap>
              <Text code>…{own.last_four}</Text>
              {own.base_url ? <Tag color="purple">{own.base_url}</Tag> : null}
              {own.organization ? <Text type="secondary" style={{ fontSize: 12 }}>org {own.organization}</Text> : null}
            </Space>
            <Text type="secondary" style={{ fontSize: 12 }}>
              set {when(own.set_at)}{own.set_by ? ` by ${own.set_by}` : ""}
              {own.tested_at ? ` · tested ${when(own.tested_at)}` : ""}
            </Text>
            {Object.keys(own.models || {}).length > 0 ? (
              <Text type="secondary" style={{ fontSize: 12 }}>
                prices: {Object.keys(own.models).join(", ")}
              </Text>
            ) : null}
            {own.unpriced_models.length > 0 ? (
              <Tooltip title={`Calls to these are recorded without a cost: ${own.unpriced_models.join(", ")}`}>
                <Text type="warning" style={{ fontSize: 12 }}>
                  <WarningOutlined /> {own.unpriced_models.length} model(s) on this endpoint have no price
                </Text>
              </Tooltip>
            ) : null}
          </Space>
        );
      },
    },
    {
      title: "Platform key",
      key: "platform_fallback",
      width: 190,
      render: (_: unknown, row) =>
        query.data?.tenant_id === "platform" ? (
          row.platform_fallback ? <Tag color="green">allowed</Tag> : <Tag color="orange">own key only</Tag>
        ) : !row.platform_allowed ? (
          <Tooltip title="The platform's terms do not let this organization use the platform's key">
            <Tag color="orange">not offered</Tag>
          </Tooltip>
        ) : (
          <Space size={6}>
            {row.platform_fallback ? <Tag color="green">allowed</Tag> : <Tag color="orange">own key only</Tag>}
            <Tooltip title="Use only the organization's own key for this provider, never the platform's">
              <Switch
                size="small"
                checked={row.own_key_only}
                loading={ownKeyOnly.isPending && ownKeyOnly.variables?.provider === row.provider}
                onChange={(on) => ownKeyOnly.mutate({ provider: row.provider, on })}
              />
            </Tooltip>
          </Space>
        ),
    },
    {
      title: "",
      key: "actions",
      width: 220,
      render: (_: unknown, row) => (
        <Space size={4}>
          <Button
            size="small"
            onClick={() => {
              setEditing(row);
              form.setFieldsValue({
                api_key: "",
                base_url: row.own_key?.base_url || "",
                organization: row.own_key?.organization || "",
                project: row.own_key?.project || "",
                prices: pricesText(row.own_key?.models),
              });
            }}
          >
            {row.own_key ? "Replace" : "Set key"}
          </Button>
          {row.own_key ? (
            <>
              <Button size="small" loading={test.isPending && test.variables === row.provider} onClick={() => test.mutate(row.provider)}>
                Test
              </Button>
              <Popconfirm
                title={`Remove the ${row.label} key?`}
                description={row.platform_fallback ? "Calls then use the platform's key." : "Calls will have no key."}
                onConfirm={() => remove.mutate(row.provider)}
              >
                <Button size="small" danger>Remove</Button>
              </Popconfirm>
            </>
          ) : null}
        </Space>
      ),
    },
  ];

  return (
    <div>
      <Text type="secondary" style={{ display: "block", marginBottom: 12 }}>
        Whose key each provider's calls use. Your organization's own key always wins; if the provider rejects
        it, calls fail rather than move to the platform's key.
      </Text>
      {query.data ? (
        <Space style={{ display: "flex", justifyContent: "space-between", marginBottom: 12 }} wrap>
          <Text>
            {query.data.allowance ? (
              <>
                Platform-key allowance: <Text strong>{money(query.data.allowance_used_usd)}</Text> of $
                {query.data.allowance.usd.toFixed(2)} {query.data.allowance.period === "once" ? "in all" : "this month"},
                then {query.data.allowance.on_exhausted.replace("_", " ")}
              </>
            ) : (
              <>No allowance on platform-key spend</>
            )}
            {" · "}markup {query.data.markup_pct}%
          </Text>
          {query.data.policy_editable ? (
            <Button size="small" onClick={() => setTermsOpen(true)}>
              {query.data.tenant_id === "platform" ? "Edit default terms" : "Edit platform terms"}
            </Button>
          ) : null}
        </Space>
      ) : null}
      {query.data?.policy_editable ? (
        <PolicyTermsModal
          open={termsOpen}
          tenantId={query.data.tenant_id}
          onClose={() => setTermsOpen(false)}
          onSaved={() => {
            refresh();
            // The terms also say whether an organization may have model endpoints of its own.
            queryClient.invalidateQueries({ queryKey: ["model-endpoints"] });
          }}
        />
      ) : null}
      {query.error ? (
        <Alert type="error" showIcon title="Could not load providers" description={(query.error as Error).message}
               style={{ marginBottom: 12 }} />
      ) : null}
      <Table<ProviderStatus>
        size="small"
        rowKey="provider"
        loading={query.isLoading}
        dataSource={query.data?.providers || []}
        columns={columns}
        pagination={false}
      />
      <Modal
        open={editing !== null}
        title={editing ? `${editing.own_key ? "Replace" : "Set"} the ${editing.label} key` : ""}
        okText="Check and save"
        confirmLoading={save.isPending}
        onCancel={() => { setEditing(null); form.resetFields(); }}
        onOk={() => form.validateFields().then((values) => save.mutate(values))}
        destroyOnHidden
      >
        <Form form={form} layout="vertical">
          <Form.Item name="api_key" label="API key" rules={[{ required: true, message: "The key is required" }]}
                     extra="Checked with the provider before it is stored; never shown again.">
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          {editing?.endpoint_allowed ? (
            <Form.Item name="base_url" label="Endpoint (optional)"
                       extra="An OpenAI-compatible endpoint (https, public) such as your gateway. Calls to it run from your organization's own compute.">
              <Input placeholder="https://gateway.example.com/v1" />
            </Form.Item>
          ) : null}
          {editing?.provider === "openai" ? (
            <Space style={{ display: "flex" }}>
              <Form.Item name="organization" label="Organization (optional)"><Input /></Form.Item>
              <Form.Item name="project" label="Project (optional)"><Input /></Form.Item>
            </Space>
          ) : null}
          <Form.Item name="prices" label="Prices (optional)"
                     extra="One model per line, model=input/output in USD per million tokens, for models the catalog does not price as you pay."
                     rules={[{ validator: (_, v) => { try { parsePrices(v || ""); return Promise.resolve(); } catch (e) { return Promise.reject(e); } } }]}>
            <Input.TextArea rows={3} placeholder="my-llama=0.2/0.6" />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
