/**
 * Motet - Ops Dashboard - MCP Server Gallery Card
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-17
 *
 * Description:
 *     The card on Tools and skills › MCP servers that lists the servers an
 *     organization may install from their publishers, the operator's first
 *     (GET /api/v1/mcp/gallery): each one's name and publisher, how it
 *     signs in, who shares an instance, and whether the organization runs
 *     it (Installed, or Update to review; Trusted to change when the
 *     organization said so; Tools changed when its running instances
 *     listed differently from the review; Failed to start, with the
 *     reason, when none of its instances serves; and how many instances
 *     did not start or people must sign in again). Install, Review or Review update
 *     opens the drawer that reviews it; Remove uninstalls it.
 *
 * Usage:
 *     <GalleryCard tenantId={scope.tenantId} health={healthByServerId} />
 *
 * Notes:
 *     - Shown to the organization's admins; a platform admin picks an
 *       organization first.
 */
import { useState } from "react";
import { Alert, Button, Card, Empty, Popconfirm, Space, Table, Tag, Tooltip, Typography, message } from "antd";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { listGallery, removeGalleryServer, type GalleryServer } from "../../api/gallery";
import { mcpInstanceCommitment, publisherName } from "../../api/bundleRules";
import { errorText } from "../../api/http";
import {
  FAILED_TO_START, changeCount, changeSummary, failedToStart, galleryScope, gallerySignIn, instanceWords, serverNotes,
  type ServerHealth,
} from "../../api/tenantServerRules";
import { GalleryDrawer } from "./GalleryDrawer";

const { Text } = Typography;

export function GalleryCard({ tenantId, health }: {
  tenantId: string | null;
  /** Each server's row from the servers listing: whether its last start failed, who must sign in again. */
  health?: Record<string, ServerHealth>;
}) {
  const queryClient = useQueryClient();
  const [drawer, setDrawer] = useState<GalleryServer | null>(null);
  const [open, setOpen] = useState(false);
  const key = ["mcp-gallery", tenantId];
  const { data: servers = [], isLoading, error } = useQuery({ queryKey: key, queryFn: () => listGallery(tenantId) });
  const remove = useMutation({
    mutationFn: (serverId: string) => removeGalleryServer(tenantId, serverId),
    onSuccess: (_done, serverId) => {
      message.success(`${serverId} removed`);
      void queryClient.invalidateQueries({ queryKey: key });
    },
    onError: (e) => message.error(errorText(e)),
  });

  const review = (server: GalleryServer) => {
    setDrawer(server);
    setOpen(true);
  };

  const columns = [
    {
      title: "Server", key: "server",
      render: (_: unknown, s: GalleryServer) => (
        <Space orientation="vertical" size={0}>
          <Text strong>{s.name}</Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {publisherName(s.publisher)} · <Text code style={{ fontSize: 12 }}>{s.server_id}</Text>
          </Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {instanceWords(galleryScope(s))}
            {galleryScope(s).lifecycle_duration === "conversation"
              ? `: ${mcpInstanceCommitment(s.newest.size_class || "small", "conversation")}` : ""}
          </Text>
        </Space>
      ),
    },
    {
      title: "Signs in with", key: "auth", width: 200,
      render: (_: unknown, s: GalleryServer) => (
        <Text>{gallerySignIn(s.newest)}</Text>
      ),
    },
    {
      title: "Status", key: "status", width: 160,
      render: (_: unknown, s: GalleryServer) => {
        if (!s.installed) return <Text type="secondary">Not installed</Text>;
        const changed = changeCount(s.installed.changes ?? null);
        const found = health?.[s.server_id];
        return (
          <Space orientation="vertical" size={2}>
            {s.installed.update ? <Tag color="gold">Update to review</Tag> : <Tag color="green">Installed</Tag>}
            {failedToStart(found) && (
              <Tooltip title={found?.last_error || undefined}>
                <Tag color="error">{FAILED_TO_START}</Tag>
              </Tooltip>
            )}
            {serverNotes(found).map((note) => (
              <Text key={note} type="warning" style={{ fontSize: 12 }}>{note}</Text>
            ))}
            {s.installed.trust_changes && (
              <Tooltip title="What this server lists while it runs is offered without a review">
                <Tag>Trusted to change</Tag>
              </Tooltip>
            )}
            {changed > 0 && (
              <Tooltip title={changeSummary(s.installed.changes ?? null)}>
                <Tag color="orange">Tools changed</Tag>
              </Tooltip>
            )}
          </Space>
        );
      },
    },
    {
      title: "Actions", key: "actions", width: 230,
      render: (_: unknown, s: GalleryServer) => (
        <Space>
          <Button size="small" type={s.installed?.update || !s.installed ? "primary" : "default"}
            onClick={() => review(s)}>
            {!s.installed ? "Install" : s.installed.update ? "Review update" : "Review"}
          </Button>
          {s.installed && (
            <Popconfirm title={`Remove ${s.name} from the organization?`}
              description="Its tools go; it stays here to install again."
              onConfirm={() => remove.mutate(s.server_id)}>
              <Button size="small" danger>Remove</Button>
            </Popconfirm>
          )}
        </Space>
      ),
    },
  ];

  return (
    <Card size="small" style={{ marginBottom: 16 }} title="Gallery"
      extra={<Text type="secondary">Servers you install from their publishers</Text>}>
      {error && <Alert type="error" showIcon title="Could not load the gallery"
        description={errorText(error)} style={{ marginBottom: 12 }} />}
      {servers.length === 0 && !isLoading && !error ? (
        <Empty description="Nothing to install" />
      ) : (
        <Table rowKey="server_id" size="small" loading={isLoading} dataSource={servers} columns={columns}
          pagination={false} scroll={{ x: 700 }} />
      )}
      <GalleryDrawer open={open} tenantId={tenantId} server={drawer} onClose={() => setOpen(false)}
        onDone={(done) => {
          // What the drawer did: a first install, the publisher's update, or the same version reviewed again.
          message.success(!drawer?.installed ? `${done.name} installed`
            : drawer.installed.update ? `${done.name} updated` : `${done.name}: review saved`);
          setOpen(false);
          void queryClient.invalidateQueries({ queryKey: key });
        }} />
    </Card>
  );
}
