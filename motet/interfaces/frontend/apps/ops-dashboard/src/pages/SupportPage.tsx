/**
 * Motet - Ops Dashboard - Support Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-29
 *
 * Description:
 *     The organization's support requests, for its own admins (GET
 *     /api/v1/support/requests). A person sends part of a conversation to
 *     support from Chat Explorer: a turn, the turns up to it or the whole
 *     conversation, the files they ticked, and a message.
 *
 *     - The queue: open requests, then those ended in the last 30 days,
 *       with who sent it, when, how much it shares, the message, and who
 *       picked it up.
 *     - Open: the first admin to open a request picks it up, and only they
 *       read it after (the API records the pick-up and each read in Audit,
 *       under either admin data access setting: the person chose to share).
 *       The request shows the shared turns, a note when some of them are
 *       no longer in the conversation, and the shared files; Open on a file
 *       opens it with no reason (the share covers it).
 *     - Close (any of the organization's admins): the request ends now.
 *       The person can also withdraw it; it ends after 30 days otherwise.
 *
 * Dependencies:
 *     - @tanstack/react-query: the queue and the changes
 *     - ../api/support: fetchSupportRequests, openSupportRequest, closeSupportRequest and the rules
 *     - ../api/peopleFiles: openPersonFile for a shared file
 *     - ../components/OpenedFileModal: the opened file, its preview and download
 *
 * Usage:
 *     <Route path="/privacy/support" element={<SupportPage authority={authority} />} />
 *
 * Notes:
 *     - Platform staff do not read an organization's requests; the page
 *       says so instead of listing them.
 *     - The queue refreshes every 30 seconds.
 */
import { useState } from "react";
import { Alert, Button, Empty, List, Modal, Popconfirm, Space, Spin, Table, Tag, Typography } from "antd";
import type { ColumnsType } from "antd/es/table";
import { CustomerServiceOutlined, ExportOutlined, ReloadOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import { message } from "../antdApp";
import { principalText } from "../api/principals";
import { openPersonFile } from "../api/peopleFiles";
import { PrincipalName } from "../components/PrincipalName";
import { OpenedFileModal, type OpenedFile } from "../components/OpenedFileModal";
import {
  canOpenRequest,
  closeSupportRequest,
  fetchSupportRequests,
  openSupportRequest,
  scopeLabel,
  sharedMessages,
  supportStatus,
  type SharedFile,
  type SupportRequest,
  type SupportRequestDetail,
} from "../api/support";
import { GUIDES, PageIntro } from "../components/PageIntro";

const { Title, Text, Paragraph } = Typography;

function when(value?: string | null): string {
  return value ? new Date(value).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "—";
}

interface SupportPageProps {
  authority: Authority;
}

export function SupportPage({ authority }: SupportPageProps) {
  const queryClient = useQueryClient();
  const staffOnly = authority.platformAdmin;
  const [viewing, setViewing] = useState<SupportRequestDetail | null>(null);
  const [opened, setOpened] = useState<OpenedFile | null>(null);

  const list = useQuery({
    queryKey: ["support", "list"],
    queryFn: fetchSupportRequests,
    enabled: !staffOnly,
    refetchInterval: 30_000,
  });
  const labels = list.data?.principals ?? {};
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["support"] });

  const open = useMutation({
    mutationFn: (r: SupportRequest) => openSupportRequest(r.request_id),
    onSuccess: (detail) => {
      setViewing(detail);
      void refresh();
    },
    onError: (err: Error) => {
      message.error(err.message);
      void refresh();
    },
  });

  const close = useMutation({
    mutationFn: (r: SupportRequest) => closeSupportRequest(r.request_id),
    onSuccess: () => {
      message.success("Support request closed");
      setViewing(null);
      void refresh();
    },
    onError: (err: Error) => message.error(err.message),
  });

  const openFile = useMutation({
    // In the request's own project, whichever project the header has chosen.
    mutationFn: (file: SharedFile) =>
      openPersonFile({ tenantId: null, projectId: viewing?.request.project_id ?? null }, file.artifact_id, {}),
    onSuccess: (response) => setOpened({ ownerId: viewing?.request.person_id ?? "", response }),
    onError: (err: Error) => message.error(err.message),
  });

  const header = (
    <Title level={2}>
      <CustomerServiceOutlined style={{ marginRight: 12 }} />
      Support
    </Title>
  );

  if (staffOnly) {
    return (
      <div>
        {header}
        <Empty description="Support requests go to each organization's own admins; platform staff do not read them." />
      </div>
    );
  }

  const columns: ColumnsType<SupportRequest> = [
    {
      title: "From",
      key: "person",
      render: (_: unknown, r: SupportRequest) => <PrincipalName id={r.person_id} labels={labels} />,
    },
    {
      title: "Message",
      key: "message",
      render: (_: unknown, r: SupportRequest) => (
        <Text style={{ whiteSpace: "normal" }}>{r.message || <Text type="secondary">(no message)</Text>}</Text>
      ),
    },
    {
      title: "Shares",
      key: "shares",
      render: (_: unknown, r: SupportRequest) => (
        <Space orientation="vertical" size={0}>
          <Text>{scopeLabel(String(r.scope))}</Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {r.turn_count === 1 ? "1 turn" : `${r.turn_count} turns`}
            {r.file_count ? `, ${r.file_count === 1 ? "1 file" : `${r.file_count} files`}` : ""}
          </Text>
        </Space>
      ),
    },
    { title: "Sent", key: "created", render: (_: unknown, r: SupportRequest) => when(r.created_at) },
    {
      title: "Status",
      key: "status",
      render: (_: unknown, r: SupportRequest) => (
        <Tag color={r.open ? (r.holder_id ? "blue" : "gold") : "default"}>
          {supportStatus(r, r.holder_id ? principalText(r.holder_id, labels) : undefined)}
        </Tag>
      ),
    },
    {
      title: "",
      key: "actions",
      render: (_: unknown, r: SupportRequest) => (
        <Space>
          {canOpenRequest(r) ? (
            <Button size="small" type="primary" loading={open.isPending && open.variables?.request_id === r.request_id}
              onClick={() => open.mutate(r)}>
              {r.holder_id ? "Open" : "Pick up"}
            </Button>
          ) : null}
          {r.open ? (
            <Popconfirm title="Close this request? Nobody can read it after." okText="Close" onConfirm={() => close.mutate(r)}>
              <Button size="small">Close</Button>
            </Popconfirm>
          ) : null}
        </Space>
      ),
    },
  ];

  const messages = viewing ? sharedMessages(viewing.turns) : [];

  return (
    <div>
      <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
        <div
          className="page-header"
          style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 16, flexWrap: "wrap" }}
        >
          {header}
          <Button icon={<ReloadOutlined />} loading={list.isFetching} onClick={() => void list.refetch()}>
            Refresh
          </Button>
        </div>

        <PageIntro guide={GUIDES.privacy}>
          Parts of conversations people send for help. Only the admin who picks one up reads it.
        </PageIntro>

        {list.isError ? (
          <Alert type="error" showIcon title="Could not load the support requests" description={(list.error as Error).message} />
        ) : null}

        <Table<SupportRequest>
          rowKey="request_id"
          size="small"
          columns={columns}
          dataSource={list.data?.requests ?? []}
          loading={list.isLoading}
          pagination={{ pageSize: 50, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No open or recent requests" /> }}
        />
      </Space>

      <Modal
        open={viewing !== null}
        onCancel={() => setViewing(null)}
        title={viewing ? <>Support request from <PrincipalName id={viewing.request.person_id} labels={labels} /></> : null}
        width={760}
        destroyOnHidden
        footer={
          viewing?.request.open
            ? [
                <Button key="done" onClick={() => setViewing(null)}>
                  Done
                </Button>,
                <Popconfirm key="close" title="Close this request? Nobody can read it after." okText="Close"
                  onConfirm={() => viewing && close.mutate(viewing.request)}>
                  <Button danger loading={close.isPending}>
                    Close request
                  </Button>
                </Popconfirm>,
              ]
            : null
        }
      >
        {viewing ? (
          <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
            {viewing.request.message ? <Paragraph style={{ marginBottom: 0 }}>{viewing.request.message}</Paragraph> : null}
            <Text type="secondary">
              Sent {when(viewing.request.created_at)} · {scopeLabel(String(viewing.request.scope))} · ends{" "}
              {when(viewing.request.ends_at)}. This read is recorded in Audit.
            </Text>
            {viewing.missing_turns ? (
              <Alert
                type="warning"
                showIcon
                title={`${viewing.missing_turns === 1 ? "1 shared turn is" : `${viewing.missing_turns} shared turns are`} no longer in the conversation`}
                description="The person deleted or changed it after sharing."
              />
            ) : null}
            <List
              size="small"
              bordered
              dataSource={messages}
              locale={{ emptyText: "None of the shared turns are left" }}
              renderItem={(m) => (
                <List.Item>
                  <Space orientation="vertical" size={0} style={{ width: "100%" }}>
                    <Text strong>{m.role === "user" ? "Them" : m.role === "assistant" ? "Agent" : m.role}</Text>
                    <Text style={{ whiteSpace: "pre-wrap" }}>{m.text}</Text>
                  </Space>
                </List.Item>
              )}
            />
            {viewing.files.length ? (
              <div>
                <Text strong>Shared files</Text>
                <List
                  size="small"
                  dataSource={viewing.files}
                  renderItem={(f) => (
                    <List.Item
                      actions={
                        f.available
                          ? [
                              <Button key="open" size="small" icon={<ExportOutlined />}
                                loading={openFile.isPending && openFile.variables?.artifact_id === f.artifact_id}
                                onClick={() => openFile.mutate(f)}>
                                Open
                              </Button>,
                            ]
                          : []
                      }
                    >
                      {f.available ? f.file : <Text type="secondary">{f.artifact_id} (deleted since)</Text>}
                    </List.Item>
                  )}
                />
              </div>
            ) : null}
          </Space>
        ) : (
          <Spin />
        )}
      </Modal>
      <OpenedFileModal opened={opened} labels={labels} onClose={() => setOpened(null)} />
    </div>
  );
}
