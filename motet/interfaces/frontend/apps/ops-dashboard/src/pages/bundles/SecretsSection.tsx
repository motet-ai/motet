/**
 * Motet - Ops Dashboard - Bundle secrets section
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-08
 *
 * Description:
 *     The Secrets section of the bundle drawer: each secret the installed
 *     version's manifest declares (``secrets:``), with its description,
 *     whether it is required, and whether this tenant has set it (when, by
 *     whom, the last four characters; never the value), with set, replace
 *     and clear. A bundle with a required secret unset says it needs setup.
 *
 *     Data: GET /api/v1/bundles/{bundle}/secrets?tenant_id=; PUT and DELETE
 *     /api/v1/bundles/{bundle}/secrets/{name}?tenant_id=.
 *
 * Notes:
 *     A value is typed into a password field and sent once; the field is
 *     cleared after a save. ``SecretInputs`` is the same field set for the
 *     install form.
 */
import { useState } from "react";
import { Alert, Button, Input, Popconfirm, Space, Table, Tag, Tooltip, Typography } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ColumnsType } from "antd/es/table";
import {
  bundleSecretsQueryKey,
  clearBundleSecret,
  fetchBundleSecrets,
  setBundleSecret,
  type SecretStatus,
} from "../../api/bundleSecrets";
import { DEPLOY_QUERY_KEY, type DeclaredSecret } from "../../api/deploy";

const { Text } = Typography;

interface SecretsSectionProps {
  bundleId: string;
  tenantId: string | null;
}

function setLine(s: SecretStatus) {
  if (!s.set) return <Text type="secondary">not set</Text>;
  return (
    <Space size={4} wrap>
      <Tag color="green">set</Tag>
      {s.last_four ? <Text code>…{s.last_four}</Text> : null}
      <Text type="secondary" style={{ fontSize: 12 }}>
        {s.set_at ? new Date(`${s.set_at}${s.set_at.endsWith("Z") ? "" : "Z"}`).toLocaleString() : ""}
        {s.set_by ? ` · ${s.set_by}` : ""}
      </Text>
    </Space>
  );
}

export function SecretsSection({ bundleId, tenantId }: SecretsSectionProps) {
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState<string | null>(null);
  const [value, setValue] = useState("");

  const query = useQuery({
    queryKey: bundleSecretsQueryKey(bundleId, tenantId),
    queryFn: () => fetchBundleSecrets(bundleId, tenantId),
    retry: false,
  });
  const refresh = async () => {
    await queryClient.invalidateQueries({ queryKey: bundleSecretsQueryKey(bundleId, tenantId) });
    await queryClient.invalidateQueries({ queryKey: DEPLOY_QUERY_KEY });
  };
  const save = useMutation({
    mutationFn: ({ name, secret }: { name: string; secret: string }) => setBundleSecret(bundleId, tenantId, name, secret),
    onSuccess: async () => {
      setEditing(null);
      setValue("");
      await refresh();
    },
  });
  const clear = useMutation({
    mutationFn: (name: string) => clearBundleSecret(bundleId, tenantId, name),
    onSuccess: refresh,
  });

  const data = query.data;
  const error = (query.error ?? save.error ?? clear.error) as Error | null;

  const columns: ColumnsType<SecretStatus> = [
    {
      title: "Secret",
      key: "name",
      render: (_, s) => (
        <Space size={2} orientation="vertical">
          <Space size={4}>
            <Text code>{s.name}</Text>
            {s.required ? <Tag color="orange">required</Tag> : <Tag>optional</Tag>}
          </Space>
          {s.description ? (
            <Text type="secondary" style={{ fontSize: 12 }}>
              {s.description}
            </Text>
          ) : null}
        </Space>
      ),
    },
    { title: "Status", key: "status", render: (_, s) => setLine(s) },
    {
      title: "",
      key: "actions",
      width: 260,
      render: (_, s) =>
        editing === s.name ? (
          <Space.Compact style={{ width: "100%" }}>
            <Input.Password
              autoFocus
              size="small"
              placeholder={`Value for ${s.name}`}
              value={value}
              onChange={(e) => setValue(e.target.value)}
              onPressEnter={() => value && save.mutate({ name: s.name, secret: value })}
              autoComplete="new-password"
            />
            <Button size="small" type="primary" disabled={!value} loading={save.isPending}
              onClick={() => save.mutate({ name: s.name, secret: value })}>
              Save
            </Button>
            <Button size="small" onClick={() => { setEditing(null); setValue(""); }}>
              Cancel
            </Button>
          </Space.Compact>
        ) : (
          <Space size={4}>
            <Button size="small" onClick={() => { setEditing(s.name); setValue(""); }}>
              {s.set ? "Replace" : "Set"}
            </Button>
            {s.set ? (
              <Popconfirm
                title={`Clear ${s.name}?`}
                description={s.required ? "It is required: the bundle will need setup again." : undefined}
                onConfirm={() => clear.mutate(s.name)}
              >
                <Button size="small" danger loading={clear.isPending && clear.variables === s.name}>
                  Clear
                </Button>
              </Popconfirm>
            ) : null}
          </Space>
        ),
    },
  ];

  return (
    <section>
      <Space align="baseline">
        <Text strong>Secrets</Text>
        <Text type="secondary" style={{ fontSize: 12 }}>
          values the bundle's manifest asks an admin to set; stored in its own credential space, never shown again
        </Text>
        {data?.needs_setup ? (
          <Tooltip title={`Not set: ${data.missing.join(", ")}`}>
            <Tag color="red">needs setup</Tag>
          </Tooltip>
        ) : null}
      </Space>
      {error ? (
        <Alert type="error" showIcon style={{ marginTop: 8 }} title="Secrets" description={error.message} />
      ) : null}
      <Table<SecretStatus>
        rowKey="name"
        size="small"
        columns={columns}
        dataSource={data?.secrets ?? []}
        loading={query.isLoading}
        pagination={false}
        style={{ marginTop: 8 }}
        locale={{ emptyText: "The bundle declares no secrets" }}
      />
    </section>
  );
}

interface SecretInputsProps {
  secrets: DeclaredSecret[];
  values: Record<string, string>;
  onChange: (values: Record<string, string>) => void;
}

/** The install form's secret fields: one password field per declared secret, required ones marked. */
export function SecretInputs({ secrets, values, onChange }: SecretInputsProps) {
  if (!secrets.length) return null;
  const missing = secrets.filter((s) => s.required && !values[s.name]);
  return (
    <div>
      <Text strong style={{ display: "block", marginBottom: 4 }}>
        Secrets
      </Text>
      <Space orientation="vertical" size={6} style={{ width: "100%" }}>
        {secrets.map((s) => (
          <div key={s.name}>
            <Space size={4} style={{ marginBottom: 2 }}>
              <Text code>{s.name}</Text>
              {s.required ? <Tag color="orange">required</Tag> : <Tag>optional</Tag>}
              {s.description ? (
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {s.description}
                </Text>
              ) : null}
            </Space>
            <Input.Password
              size="small"
              value={values[s.name] ?? ""}
              placeholder={s.required ? "Required" : "Optional"}
              onChange={(e) => onChange({ ...values, [s.name]: e.target.value })}
              autoComplete="new-password"
            />
          </div>
        ))}
      </Space>
      {missing.length ? (
        <Text type="warning" style={{ fontSize: 12, display: "block", marginTop: 4 }}>
          Without {missing.map((s) => s.name).join(", ")} the bundle installs but needs setup: its commands are told which
          secret is missing until an admin sets it in the bundle's drawer.
        </Text>
      ) : null}
    </div>
  );
}
