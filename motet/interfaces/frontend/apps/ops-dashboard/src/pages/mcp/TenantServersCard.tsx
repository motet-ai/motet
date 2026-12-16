/**
 * Motet - Ops Dashboard - The Organization's Own MCP Servers
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-17
 *
 * Description:
 *     The card on Tools and skills › MCP servers that lists the servers an
 *     organization added itself (GET /api/v1/mcp/tenant-servers), one row
 *     each: its URL, its image with where its signature stands, or its
 *     package with its build's audit
 *     (``tenantServerRules.serverWhere``) and who shares its instances and
 *     how long they live (``instanceWords``), how it signs in, its status
 *     (needs review, tools changed, running, ready, failed to start,
 *     turned off) with what else its instances say (``serverNotes``),
 *     its tools on, the people connected to an OAuth server, and Review
 *     (Review changes when its tools changed since review), Replace key
 *     and Remove. **Add MCP server** opens the drawer that checks, signs
 *     in, reviews and turns one on, by URL or from an image.
 *
 * Usage:
 *     <TenantServersCard tenantId={scope.tenantId} health={healthById} />
 *
 * Notes:
 *     - Shown to the organization's admins; a platform admin picks an
 *       organization first.
 *     - Status joins the server's record with its row in the servers listing
 *       (``tenantServerRules.serverStatus``).
 *     - Closing the drawer keeps the server it showed until the next open,
 *       so it does not turn into Add MCP server while it slides out.
 *     - Below 1000 px the table scrolls sideways rather than squeezing the
 *       server's id and URL.
 */
import { useState } from "react";
import { Alert, Button, Card, Empty, Input, Modal, Popconfirm, Space, Table, Tag, Tooltip, Typography, message } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { PlusOutlined } from "@ant-design/icons";
import { listTenantServers, removeTenantServer, setTenantServerKey, type TenantServer } from "../../api/tenantServers";
import {
  authWord, changeCount, changeSummary, instanceWords, removeWhat, serverNotes, serverStatus, serverWhere, type ServerHealth,
} from "../../api/tenantServerRules";
import { TenantServerDrawer } from "./TenantServerDrawer";
import { errorText } from "../../api/http";

const { Text } = Typography;

const TONE_COLOR = { success: "success", warning: "warning", error: "error", default: "default" } as const;

interface Props {
  tenantId: string | null;
  health: Record<string, ServerHealth>;
}

export function TenantServersCard({ tenantId, health }: Props) {
  const queryClient = useQueryClient();
  const [drawer, setDrawer] = useState<{ open: boolean; server: TenantServer | null }>({ open: false, server: null });
  const [keyFor, setKeyFor] = useState<TenantServer | null>(null);
  const [newKey, setNewKey] = useState("");
  const { data, isLoading, error } = useQuery({
    queryKey: ["tenant-servers", tenantId],
    queryFn: () => listTenantServers(tenantId),
    refetchInterval: 15000,
  });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["tenant-servers"] });

  const remove = useMutation({
    mutationFn: (serverId: string) => removeTenantServer(tenantId, serverId),
    onSuccess: (_answer, serverId) => {
      message.success(`${serverId} removed`);
      refresh();
    },
    onError: (e) => message.error(errorText(e)),
  });
  const replaceKey = useMutation({
    mutationFn: ({ serverId, key }: { serverId: string; key: string }) => setTenantServerKey(tenantId, serverId, key),
    onSuccess: () => {
      message.success("Key replaced");
      setKeyFor(null);
      setNewKey("");
      refresh();
    },
    onError: (e) => message.error(errorText(e)),
  });

  const servers = data?.servers ?? [];
  const columns = [
    {
      title: "Server",
      key: "server",
      width: 280,
      render: (_: unknown, s: TenantServer) => (
        <Space orientation="vertical" size={0} style={{ maxWidth: 264 }}>
          <Text code style={{ whiteSpace: "nowrap" }}>{s.server_id}</Text>
          <Text type="secondary" style={{ fontSize: 12, maxWidth: 264 }} ellipsis={{ tooltip: serverWhere(s).text }}>
            {serverWhere(s).text}
          </Text>
          <Text type="secondary" style={{ fontSize: 12 }}>{instanceWords(s)}</Text>
          {serverWhere(s).tag && <Tag style={{ marginTop: 2 }}>{serverWhere(s).tag}</Tag>}
        </Space>
      ),
    },
    {
      title: "Signs in with",
      key: "auth",
      width: 140,
      render: (_: unknown, s: TenantServer) => <Text>{authWord(s.auth)}</Text>,
    },
    {
      title: "Status",
      key: "status",
      width: 140,
      render: (_: unknown, s: TenantServer) => {
        const found = health[s.server_id];
        const status = serverStatus(s, found);
        const changed = status.word === "Needs review" || status.word === "Tools changed";
        const why = changed ? changeSummary(s.changes) : found?.last_error;
        return (
          <Space orientation="vertical" size={2}>
            <Tooltip title={why || undefined}>
              <Tag color={TONE_COLOR[status.tone]}>{status.word}</Tag>
            </Tooltip>
            {serverNotes(found).map((note) => (
              <Text key={note} type="warning" style={{ fontSize: 12 }}>{note}</Text>
            ))}
            {s.trust_changes && (
              <Tooltip title="What this server lists while it runs is offered without a review">
                <Tag>Trusted to change</Tag>
              </Tooltip>
            )}
          </Space>
        );
      },
    },
    {
      title: "Tools on",
      key: "tools",
      width: 90,
      align: "center" as const,
      render: (_: unknown, s: TenantServer) => (
        <Text>{s.tools.filter((t) => t.state === "offered").length} / {s.tools.length}</Text>
      ),
    },
    {
      title: "People connected",
      key: "connected",
      width: 120,
      align: "center" as const,
      render: (_: unknown, s: TenantServer) => (s.connected === null ? <Text type="secondary">—</Text> : s.connected),
    },
    {
      title: "Actions",
      key: "actions",
      width: 230,
      render: (_: unknown, s: TenantServer) => (
        <Space size={4} wrap>
          <Button size="small" type={changeCount(s.changes) ? "primary" : "default"}
            onClick={() => setDrawer({ open: true, server: s })}>
            {changeCount(s.changes) ? "Review changes" : "Review"}
          </Button>
          {s.auth === "key" && <Button size="small" onClick={() => setKeyFor(s)}>Replace key</Button>}
          <Popconfirm
            title={`Remove ${s.server_id}?`}
            description={removeWhat(s.auth)}
            onConfirm={() => remove.mutate(s.server_id)}>
            <Button size="small" danger loading={remove.isPending && remove.variables === s.server_id}>Remove</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <Card size="small" style={{ marginBottom: 16 }}
      title="Your organization's servers"
      extra={
        <Button type="primary" icon={<PlusOutlined />} onClick={() => setDrawer({ open: true, server: null })}>
          Add MCP server
        </Button>
      }>
      {error && <Alert type="error" showIcon title="Could not load the organization's servers"
        description={errorText(error)} style={{ marginBottom: 12 }} />}
      {servers.length === 0 && !isLoading && !error ? (
        <Empty description="No servers added yet. Add a hosted MCP server by its URL; you review its tools before agents can use them." />
      ) : (
        <Table rowKey="server_id" size="small" dataSource={servers} columns={columns} loading={isLoading}
          scroll={{ x: 1000 }} pagination={{ pageSize: 25, hideOnSinglePage: true }} />
      )}
      <TenantServerDrawer open={drawer.open} tenantId={tenantId} server={drawer.server} sizeClasses={data?.size_classes}
        onClose={() => setDrawer((shown) => ({ ...shown, open: false }))}
        onDone={(done) => {
          message.success(`${done.server_id} is on`);
          setDrawer((shown) => ({ ...shown, open: false }));
          refresh();
        }} />
      <Modal open={keyFor !== null} title={`Replace ${keyFor?.server_id}'s key`} okText="Replace"
        okButtonProps={{ disabled: !newKey, loading: replaceKey.isPending }}
        onCancel={() => { setKeyFor(null); setNewKey(""); }}
        onOk={() => keyFor && replaceKey.mutate({ serverId: keyFor.server_id, key: newKey })}>
        <Text type="secondary">The key is stored only after the server lists its tools with it.</Text>
        <Input.Password style={{ marginTop: 8 }} value={newKey} onChange={(e) => setNewKey(e.target.value)} autoComplete="off" />
      </Modal>
    </Card>
  );
}
