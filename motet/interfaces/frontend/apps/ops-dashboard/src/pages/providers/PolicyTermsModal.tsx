/**
 * Motet - Ops Dashboard - Provider Policy Terms Modal
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     A platform admin's editor for the platform's terms on model provider
 *     keys: with an organization selected, that organization's override
 *     ("inherit" leaves a field to the default); with the platform selected,
 *     the default every organization inherits. Per provider: may the
 *     platform's key be used; the allowance on platform-paid spend (USD,
 *     once or per month, then refuse, warn or bill the overage); the markup.
 *
 *     Data: GET /api/v1/providers/policy; PUT /api/v1/providers/policy;
 *     PUT and DELETE /api/v1/tenants/{id}/provider-policy.
 *
 * Notes:
 *     A save replaces the whole default or override with the form; an
 *     organization's own "own key only" choices are kept as they are.
 */
import { useEffect } from "react";
import { Alert, Button, Form, InputNumber, Modal, Select, Space, Typography } from "antd";
import { useMutation, useQuery } from "@tanstack/react-query";
import { message } from "../../antdApp";
import {
  clearTenantPolicy,
  fetchPolicy,
  setDefaultPolicy,
  setTenantPolicy,
  type PolicyDocument,
} from "../../api/providers";

const { Text } = Typography;

const PROVIDERS = ["openai", "anthropic", "gemini", "xai", "moonshot", "deepseek", "meta"];

type Tri = "inherit" | "allowed" | "denied";

function tri(value: boolean | null | undefined): Tri {
  if (value === true) return "allowed";
  if (value === false) return "denied";
  return "inherit";
}

function fromTri(value: Tri): boolean | null {
  return value === "allowed" ? true : value === "denied" ? false : null;
}

interface PolicyTermsModalProps {
  open: boolean;
  /** The organization whose override to edit, or "platform" for the default. */
  tenantId: string;
  onClose: () => void;
  onSaved: () => void;
}

export function PolicyTermsModal({ open, tenantId, onClose, onSaved }: PolicyTermsModalProps) {
  const isDefault = tenantId === "platform";
  const [form] = Form.useForm();
  const query = useQuery({
    queryKey: ["provider-policy", tenantId],
    queryFn: () => fetchPolicy(isDefault ? null : tenantId),
    enabled: open,
    retry: false,
  });
  const doc: PolicyDocument | null = isDefault ? query.data?.default ?? null : query.data?.override ?? null;

  useEffect(() => {
    if (!open || !query.data) return;
    const values: Record<string, unknown> = {
      default_fallback: tri(doc?.default?.platform_fallback),
      allowance: doc?.allowance
        ? (doc.allowance.usd === 0 && doc.allowance.on_exhausted === "bill_overage" ? "none" : "set")
        : isDefault ? "none" : "inherit",
      usd: doc?.allowance?.usd ?? 25,
      period: doc?.allowance?.period ?? "month",
      on_exhausted: doc?.allowance?.on_exhausted ?? "refuse",
      markup_pct: doc?.markup_pct ?? null,
      own_endpoints: tri(doc?.own_endpoints),
    };
    for (const p of PROVIDERS) values[`fb_${p}`] = tri(doc?.providers?.[p]?.platform_fallback);
    form.setFieldsValue(values);
  }, [open, query.data, doc, form, isDefault]);

  const save = useMutation({
    mutationFn: (values: Record<string, any>) => {
      const providers: Record<string, { platform_fallback: boolean }> = {};
      for (const p of PROVIDERS) {
        const chosen = fromTri(values[`fb_${p}`]);
        if (chosen !== null) providers[p] = { platform_fallback: chosen };
      }
      const body: PolicyDocument = {
        default: { platform_fallback: fromTri(values.default_fallback) },
        providers,
        // An override's "none" is an allowance of nothing with every dollar billed: null would inherit.
        allowance: values.allowance === "set"
          ? { usd: Number(values.usd), period: values.period, on_exhausted: values.on_exhausted }
          : values.allowance === "none" && !isDefault
            ? { usd: 0, period: "month", on_exhausted: "bill_overage" }
            : null,
        markup_pct: values.markup_pct === null || values.markup_pct === undefined ? null : Number(values.markup_pct),
        own_endpoints: fromTri(values.own_endpoints),
      };
      if (isDefault) return setDefaultPolicy(body);
      return setTenantPolicy(tenantId, { ...body, own_keys_only: query.data?.override?.own_keys_only ?? [] });
    },
    onSuccess: () => {
      message.success(isDefault ? "Default terms saved" : `Terms for ${tenantId} saved`);
      onSaved();
      onClose();
    },
    onError: (err: Error) => message.error(err.message),
  });
  const inherit = useMutation({
    mutationFn: () => clearTenantPolicy(tenantId),
    onSuccess: () => {
      message.success(`${tenantId} inherits the default terms`);
      onSaved();
      onClose();
    },
    onError: (err: Error) => message.error(err.message),
  });

  const fallbackOptions = (inheritLabel: string) => [
    { value: "inherit", label: inheritLabel },
    { value: "allowed", label: "allowed" },
    { value: "denied", label: "own key only" },
  ];

  return (
    <Modal
      open={open}
      title={isDefault ? "Default platform terms (every organization without its own)" : `Platform terms for ${tenantId}`}
      okText="Save"
      onOk={() => form.validateFields().then((values) => save.mutate(values))}
      confirmLoading={save.isPending}
      onCancel={onClose}
      destroyOnHidden
      footer={(origin) => (
        <Space>
          {!isDefault ? (
            <Button onClick={() => inherit.mutate()} loading={inherit.isPending}>Inherit the default</Button>
          ) : null}
          {origin}
        </Space>
      )}
    >
      {query.error ? <Alert type="error" showIcon title={(query.error as Error).message} /> : null}
      <Form form={form} layout="vertical">
        <Form.Item name="default_fallback" label="Platform key, every provider not listed below">
          <Select options={fallbackOptions(isDefault ? "allowed (shipping default)" : "inherit the default")} />
        </Form.Item>
        <Space wrap>
          {PROVIDERS.map((p) => (
            <Form.Item key={p} name={`fb_${p}`} label={p} style={{ width: 170 }}>
              <Select size="small" options={fallbackOptions(isDefault ? "as above" : "inherit")} />
            </Form.Item>
          ))}
        </Space>
        <Form.Item name="allowance" label="Allowance on spend the platform's keys pay">
          <Select options={[
            ...(isDefault ? [] : [{ value: "inherit", label: "inherit the default" }]),
            { value: "none", label: "none (no credit, no cap)" },
            { value: "set", label: "an allowance" },
          ]} />
        </Form.Item>
        <Form.Item noStyle shouldUpdate={(a, b) => a.allowance !== b.allowance}>
          {({ getFieldValue }) => getFieldValue("allowance") === "set" ? (
            <Space wrap>
              <Form.Item name="usd" label="USD" rules={[{ required: true }]}><InputNumber min={0} step={5} /></Form.Item>
              <Form.Item name="period" label="Per">
                <Select style={{ width: 120 }} options={[{ value: "month", label: "month" }, { value: "once", label: "all time" }]} />
              </Form.Item>
              <Form.Item name="on_exhausted" label="Then">
                <Select style={{ width: 170 }} options={[
                  { value: "refuse", label: "refuse the call" },
                  { value: "warn", label: "warn, don't bill" },
                  { value: "bill_overage", label: "bill the overage" },
                ]} />
              </Form.Item>
            </Space>
          ) : null}
        </Form.Item>
        <Form.Item name="markup_pct" label="Markup on platform-key spend (%)"
                   extra={isDefault ? "Empty means 0." : "Empty inherits the default."}>
          <InputNumber min={0} step={5} />
        </Form.Item>
        <Form.Item name="own_endpoints" label="Model endpoints of its own">
          <Select options={[
            { value: "inherit", label: isDefault ? "allowed (shipping default)" : "inherit the default" },
            { value: "allowed", label: "allowed" },
            { value: "denied", label: "not allowed" },
          ]} />
        </Form.Item>
        {!isDefault ? (
          <Text type="secondary" style={{ fontSize: 12 }}>
            The organization's own "own key only" choices are kept.
          </Text>
        ) : null}
      </Form>
    </Modal>
  );
}
