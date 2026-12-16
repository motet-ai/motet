/**
 * Motet - Ops Dashboard - Conversations Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-29
 *
 * Description:
 *     The conversations people had in a project, for the organization's
 *     admins and platform admins (GET /api/v1/conversations/people).
 *
 *     - The list: every conversation in the project chosen in the header
 *       (the caller's own project under "All projects"), newest first,
 *       with its owner (by name), agent, surface, when it started and its
 *       last activity, and "Spawned" on a conversation an agent started
 *       from another (its parent on hover). Filter by owner (``?owner=``
 *       in the URL, which Audit links to). Never a title or what was said.
 *     - Open: the caller's own conversation opens at once. Another
 *       person's opens inside an open case of the caller's that covers the
 *       owner ("Recorded under case …"), or with a reason of 5 to 500
 *       characters for that one open. The API writes the access row first,
 *       then a drawer shows the title and the transcript, read only.
 *     - Export: the same rule; the browser saves the conversation, title
 *       and transcript included, as a JSON file.
 *     - Delete: the same rule, after a confirmation that names the owner
 *       and says it cannot be undone; the conversations spawned from it
 *       go with it; the files the chats made and uploads stay with the person.
 *     - A refusal is read from the API's code: ``reason_needed`` (the case
 *       offered has ended) asks for a reason, ``admin_access_off`` says the
 *       setting is off.
 *     - When the organization's admin data access is off, the page shows
 *       per-person totals (conversations, last activity) and says why
 *       there is no list.
 *
 * Dependencies:
 *     - @tanstack/react-query: the listing, the caller's identity and the actions
 *     - ../api/conversations: listing, open, export, delete and the page's helpers
 *     - ../components/CaseOrReason: the covering case or the reason an action needs
 *     - ../components/ConversationTranscriptDrawer: the opened transcript
 *     - ../api/principals: the owner filter's search
 *
 * Usage:
 *     <Route path="/data/conversations" element={<ConversationsPage scope={scope} authority={authority} ownTenantId={userTenantId} />} />
 *
 * Notes:
 *     - The transcript lives only in this page's state, never React
 *       Query's cache or browser storage; closing the drawer drops it.
 *     - The caller's own conversations are recognized by comparing owners
 *       from the listing's ``owned`` flag, so no reason is asked for them.
 */
import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Empty,
  Modal,
  Select,
  Space,
  Spin,
  Statistic,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { DeleteOutlined, DownloadOutlined, EyeOutlined, MessageOutlined, ReloadOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import { message } from "../antdApp";
import type { Scope } from "../hooks/useScope";
import { scopedPath } from "../api/scope";
import { principalOptionLabel, principalText, searchPrincipals, type PrincipalLabel, type PrincipalLabels } from "../api/principals";
import { PrincipalName } from "../components/PrincipalName";
import { CaseOrReason, useCoveringCase } from "../components/CaseOrReason";
import { ConversationTranscriptDrawer } from "../components/ConversationTranscriptDrawer";
import { accessBody, reasonReady } from "../api/cases";
import { downloadJson } from "../api/memoryFacts";
import {
  adminDeleteConversation,
  adminExportConversation,
  adminOpenConversation,
  conversationFileName,
  conversationTotals,
  fetchPeopleConversations,
  unixTime,
  type AdminConversationResponse,
  type PeopleConversation,
  type PersonConversationTotals,
} from "../api/conversations";
import { GUIDES, PageIntro } from "../components/PageIntro";

const { Title, Text, Paragraph } = Typography;

interface ConversationsPageProps {
  scope: Scope;
  authority: Authority;
  /** The signed-in principal's tenant (identity), for a tenant admin. */
  ownTenantId?: string | null;
}

type ConversationAction = { conversation: PeopleConversation; action: "open" | "export" | "delete" };

export function ConversationsPage({ scope, authority, ownTenantId }: ConversationsPageProps) {
  const tenantId = authority.platformAdmin ? scope.tenantId : ownTenantId || scope.tenantId;
  const pageScope: Scope = { tenantId, projectId: scope.projectId };
  const queryClient = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const ownerId = searchParams.get("owner") || undefined;
  const [ownerQuery, setOwnerQuery] = useState("");
  const [pickedOwner, setPickedOwner] = useState<PrincipalLabel | null>(null);
  const [hideSpawned, setHideSpawned] = useState(false);
  const [acting, setActing] = useState<ConversationAction | null>(null);
  const [opened, setOpened] = useState<AdminConversationResponse | null>(null);

  useEffect(() => {
    setActing(null);
    setOpened(null);
  }, [tenantId, scope.projectId]);

  const listing = useQuery({
    queryKey: ["conversations", "people", tenantId, scope.projectId, ownerId],
    queryFn: () => fetchPeopleConversations(pageScope, { ownerId }),
    enabled: Boolean(tenantId),
    refetchInterval: 30_000,
  });
  const data = listing.data;
  const labels: PrincipalLabels = data?.principals ?? {};
  const totals = data ? conversationTotals(data) : null;
  const rows = (data?.conversations ?? []).filter((c) => !hideSpawned || !c.parent_conversation_id);
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["conversations", "people"] });

  const owners = useQuery({
    queryKey: ["audit-principals", tenantId, ownerQuery],
    queryFn: () => searchPrincipals(pageScope, ownerQuery),
    staleTime: 60_000,
    enabled: Boolean(tenantId),
  });
  const ownerOptions = [...(owners.data ?? [])];
  if (pickedOwner && !ownerOptions.some((p) => p.principal_id === pickedOwner.principal_id)) ownerOptions.unshift(pickedOwner);
  if (ownerId && !ownerOptions.some((p) => p.principal_id === ownerId)) {
    ownerOptions.unshift(labels[ownerId] ?? { principal_id: ownerId });
  }

  const setOwner = (value?: string) => {
    const next = new URLSearchParams(searchParams);
    if (value) next.set("owner", value);
    else next.delete("owner");
    setSearchParams(next, { replace: true });
  };

  if (!tenantId) {
    return (
      <div>
        <Title level={2}>
          <MessageOutlined style={{ marginRight: 12 }} />
          Conversations
        </Title>
        <Empty description="Choose an organization in the header to see its conversations." />
      </div>
    );
  }

  const columns: ColumnsType<PeopleConversation> = [
    {
      title: "Owner",
      dataIndex: "owner_id",
      key: "owner_id",
      width: 200,
      render: (id: string, c: PeopleConversation) => (
        <Space size={4}>
          <PrincipalName id={id} labels={labels} />
          {c.owned ? <Tag color="blue">Yours</Tag> : null}
        </Space>
      ),
    },
    {
      title: "Agent",
      dataIndex: "agent_id",
      key: "agent_id",
      ellipsis: true,
      render: (agent: string | null, c: PeopleConversation) => (
        <Space size={4} wrap>
          <Text>{agent || "—"}</Text>
          {c.parent_conversation_id ? (
            <Tooltip title={`Started by an agent from conversation ${c.parent_conversation_id}`}>
              <Tag color="purple">Spawned</Tag>
            </Tooltip>
          ) : null}
        </Space>
      ),
    },
    {
      title: "Surface",
      dataIndex: "surface_id",
      key: "surface_id",
      width: 140,
      render: (surface: string | null) => (surface ? <Text type="secondary">{surface}</Text> : <Text type="secondary">—</Text>),
    },
    {
      title: "Started",
      dataIndex: "created_at",
      key: "created_at",
      width: 170,
      sorter: (a: PeopleConversation, b: PeopleConversation) => (a.created_at ?? 0) - (b.created_at ?? 0),
      render: (seconds: number | null) => unixTime(seconds),
    },
    {
      title: "Last activity",
      dataIndex: "updated_at",
      key: "updated_at",
      width: 170,
      defaultSortOrder: "descend",
      sorter: (a: PeopleConversation, b: PeopleConversation) => (a.updated_at ?? 0) - (b.updated_at ?? 0),
      render: (seconds: number | null) => unixTime(seconds),
    },
    {
      title: "",
      key: "actions",
      width: 120,
      render: (_: unknown, c: PeopleConversation) => {
        const whose = principalText(c.owner_id, labels);
        return (
          <Space size={4}>
            <Tooltip title="Open">
              <Button
                size="small"
                type="text"
                icon={<EyeOutlined />}
                aria-label={`Open ${whose}'s conversation`}
                onClick={() => setActing({ conversation: c, action: "open" })}
              />
            </Tooltip>
            <Tooltip title="Export">
              <Button
                size="small"
                type="text"
                icon={<DownloadOutlined />}
                aria-label={`Export ${whose}'s conversation`}
                onClick={() => setActing({ conversation: c, action: "export" })}
              />
            </Tooltip>
            <Tooltip title="Delete">
              <Button
                size="small"
                type="text"
                danger
                icon={<DeleteOutlined />}
                aria-label={`Delete ${whose}'s conversation`}
                onClick={() => setActing({ conversation: c, action: "delete" })}
              />
            </Tooltip>
          </Space>
        );
      },
    },
  ];

  const totalsColumns: ColumnsType<PersonConversationTotals> = [
    {
      title: "Person",
      dataIndex: "owner_id",
      key: "owner_id",
      render: (id: string) => <PrincipalName id={id} labels={labels} />,
    },
    { title: "Conversations", dataIndex: "conversations", key: "conversations", width: 160 },
    {
      title: "Last activity",
      dataIndex: "last_activity",
      key: "last_activity",
      width: 200,
      render: (seconds: number | null) => unixTime(seconds),
    },
  ];

  const project = data?.project_id || scope.projectId;

  return (
    <div>
      <div
        className="page-header"
        style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: 16, flexWrap: "wrap" }}
      >
        <div>
          <Title level={2}>
            <MessageOutlined style={{ marginRight: 12 }} />
            Conversations
          </Title>
          <Text type="secondary">
            Conversations people had in {project ? `project ${project}` : "your project"} · {tenantId}
          </Text>
        </div>
        <Button icon={<ReloadOutlined />} loading={listing.isFetching} onClick={() => void listing.refetch()}>
          Refresh
        </Button>
      </div>

      <div style={{ marginBottom: 16 }}>
        <PageIntro guide={GUIDES.privacy}>
          Whose each conversation is and when, not what was said. Opening another person's needs a case or a reason.
        </PageIntro>
      </div>

      {totals ? (
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(150px, 1fr))", gap: 16, marginBottom: 16 }}>
          <Card size="small">
            <Statistic title="Conversations" value={totals.conversations} />
          </Card>
          <Card size="small">
            <Statistic title="People" value={totals.people} />
          </Card>
          {data?.mode === "conversations" ? (
            <Card size="small">
              <Statistic title="Spawned by agents" value={totals.spawned} />
            </Card>
          ) : null}
        </div>
      ) : null}

      {listing.isError ? (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 16 }}
          title="Could not load the conversations"
          description={(listing.error as Error).message}
        />
      ) : null}

      {data?.truncated ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          title={
            data.mode === "totals"
              ? "Counted over the newest conversations in this project only"
              : "Only the newest conversations in this project are listed"
          }
        />
      ) : null}

      {data?.mode === "totals" ? (
        <Card>
          <Alert
            type="info"
            showIcon
            style={{ marginBottom: 16 }}
            title="Admin access to people's data is off in this organization"
            description={
              <span>
                Nobody but the person opens their conversations, so admins see each person's totals only, with no
                conversation listed. An admin changes this on{" "}
                <Link to={scopedPath("/privacy", pageScope)}>Privacy</Link>.
              </span>
            }
          />
          <Table<PersonConversationTotals>
            rowKey="owner_id"
            size="small"
            columns={totalsColumns}
            dataSource={data.totals}
            pagination={{ pageSize: 50, hideOnSinglePage: true }}
            locale={{ emptyText: "No one has had a conversation in this project" }}
          />
        </Card>
      ) : (
        <Card>
          <Space wrap style={{ marginBottom: 12 }}>
            <Select
              showSearch
              allowClear
              placeholder="Owner (name or email)"
              aria-label="Filter by owner"
              style={{ width: 280 }}
              filterOption={false}
              value={ownerId}
              onSearch={setOwnerQuery}
              loading={owners.isFetching}
              notFoundContent={owners.isError ? "Could not search people" : "No one matches"}
              options={ownerOptions.map((p) => ({ value: p.principal_id, label: principalOptionLabel(p) }))}
              onChange={(value?: string) => {
                setPickedOwner(ownerOptions.find((p) => p.principal_id === value) ?? null);
                setOwner(value || undefined);
              }}
            />
            <Space size={6}>
              <Switch size="small" checked={hideSpawned} onChange={setHideSpawned} aria-label="Hide spawned conversations" />
              <Text type="secondary">Hide conversations spawned by agents</Text>
            </Space>
          </Space>
          <Table<PeopleConversation>
            rowKey="conversation_id"
            size="small"
            columns={columns}
            dataSource={rows}
            loading={listing.isLoading}
            pagination={{ pageSize: 50, hideOnSinglePage: true }}
            locale={{
              emptyText: ownerId || hideSpawned ? "No conversations match" : "No one has had a conversation in this project",
            }}
          />
        </Card>
      )}

      <ConversationActionDialog
        target={acting}
        scope={pageScope}
        projectId={project}
        labels={labels}
        onCancel={() => setActing(null)}
        onOpened={(response) => {
          setActing(null);
          setOpened(response);
        }}
        onExported={(response) => {
          setActing(null);
          downloadJson(conversationFileName(response, project), response);
          message.success(`Exported ${principalText(response.owner_id, labels)}'s conversation`);
        }}
        onDeleted={(c) => {
          setActing(null);
          message.success(`Deleted ${principalText(c.owner_id, labels)}'s conversation`);
          void refresh();
        }}
      />
      <ConversationTranscriptDrawer opened={opened} labels={labels} onClose={() => setOpened(null)} />
    </div>
  );
}

interface ConversationActionDialogProps {
  target: ConversationAction | null;
  scope: Scope;
  projectId?: string | null;
  labels: PrincipalLabels;
  onCancel: () => void;
  onOpened: (response: AdminConversationResponse) => void;
  onExported: (response: AdminConversationResponse) => void;
  onDeleted: (conversation: PeopleConversation) => void;
}

const VERBS = { open: "Open", export: "Export", delete: "Delete" } as const;

/** Open, export or delete one conversation: no reason for your own; otherwise the covering case or a reason. */
function ConversationActionDialog({
  target,
  scope,
  projectId,
  labels,
  onCancel,
  onOpened,
  onExported,
  onDeleted,
}: ConversationActionDialogProps) {
  const [reason, setReason] = useState("");
  const conversation = target?.conversation;
  const action = target?.action ?? "open";
  const owned = Boolean(conversation?.owned);
  const { need, loading, noteRefusal } = useCoveringCase(scope, conversation?.owner_id, {
    owned,
    enabled: Boolean(target),
  });
  const owner = conversation ? principalText(conversation.owner_id, labels) : "";
  const where = projectId ? ` in project ${projectId}` : "";

  const act = useMutation({
    mutationFn: async () => {
      if (!conversation) throw new Error("No conversation");
      const body = accessBody(need, reason);
      if (action === "delete") {
        await adminDeleteConversation(scope, conversation.conversation_id, body);
        return null;
      }
      return action === "export"
        ? adminExportConversation(scope, conversation.conversation_id, body)
        : adminOpenConversation(scope, conversation.conversation_id, body);
    },
    onSuccess: (response) => {
      setReason("");
      if (!conversation) return;
      if (action === "delete") onDeleted(conversation);
      else if (response && action === "export") onExported(response);
      else if (response) onOpened(response);
    },
    onError: noteRefusal,
  });

  const close = () => {
    act.reset();
    setReason("");
    onCancel();
  };

  let explanation = "";
  if (conversation) {
    if (owned) {
      explanation =
        action === "delete"
          ? "Deletes your conversation and the conversations agents spawned from it. The files they made and your " +
            "uploads stay on Files. This cannot be undone."
          : `This is your conversation. ${action === "export" ? "Exporting" : "Opening"} it is not recorded.`;
    } else if (action === "delete") {
      explanation =
        `Deletes ${owner}'s conversation${where} and the conversations agents spawned from it. The files they made ` +
        `and ${owner}'s uploads stay on Files. This cannot be undone. Audit records that you deleted it, and why.`;
    } else if (action === "export") {
      explanation =
        `Your browser saves ${owner}'s conversation, title and transcript included, as a JSON file. The export is ` +
        `recorded in Audit: who exported it, whose it is, when, and why. Give the file only to who asked for it.`;
    } else {
      explanation =
        `${owner}'s conversation is private. Opening it is recorded in Audit: who opened it, whose it is, when, ` +
        `and why. Its title and transcript then show here, read only.`;
    }
  }

  const recorded = need.kind === "case" || need.kind === "reason";
  const verb = VERBS[action];
  const icon = action === "delete" ? <DeleteOutlined /> : action === "export" ? <DownloadOutlined /> : <EyeOutlined />;
  return (
    <Modal
      open={Boolean(target)}
      title={conversation ? `${verb} ${owned ? "your" : `${owner}'s`} conversation` : verb}
      okText={recorded ? `${verb} and record` : verb}
      okButtonProps={{
        danger: action === "delete",
        disabled: loading || !reasonReady(need, reason),
        loading: act.isPending,
        icon,
      }}
      onOk={() => act.mutate()}
      onCancel={close}
      destroyOnHidden
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <Paragraph style={{ margin: 0 }}>{explanation}</Paragraph>
        {conversation ? (
          <Text type="secondary" style={{ fontSize: 12 }}>
            {conversation.agent_id ? `With ${conversation.agent_id} · ` : ""}started {unixTime(conversation.created_at)}
            {" · "}last active {unixTime(conversation.updated_at)}
          </Text>
        ) : null}
        {loading ? <Spin size="small" /> : null}
        <CaseOrReason
          need={need}
          reason={reason}
          onReason={setReason}
          scope={scope}
          placeholder={
            action === "delete"
              ? "For example: the person asked for this conversation to be removed (ticket 91)"
              : action === "export"
                ? "For example: the person asked for a copy of their data by email on 12 October"
                : "For example: HR ticket 88, the hand-over discussion"
          }
        />
        {act.isError ? (
          <Alert
            type="error"
            showIcon
            title={action === "delete" ? "Nothing was deleted" : action === "export" ? "Nothing was exported" : "Nothing was opened"}
            description={(act.error as Error).message}
          />
        ) : null}
      </Space>
    </Modal>
  );
}
