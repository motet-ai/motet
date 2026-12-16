/**
 * Motet - Admin Dashboard - Right Sidebar (AI Chat)
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     Collapsible right sidebar using Ant Design Layout.Sider.
 *     Contains AI assistant chat for contextual help. Manage shows it to
 *     the platform role only, whom its agent (``motet_admin``) serves.
 *     Each message names the page it was sent from: ``current_page`` is the
 *     route without its leading slash (``activity/runs``; core.page_context
 *     maps it to a read) and
 *     ``page_state.entry`` the navigation entry that holds it.
 *
 *     The conversation is ``useChat`` from ``@motet/react``: the same turn
 *     runner, reattach and event reducer Chat Explorer uses. The panel
 *     shows the stored conversation again when it reopens. The admin
 *     assistant's turns do not read the stored conversation, so each turn
 *     sends the messages so far with the new one (``sendTranscript``). A failed
 *     turn (an ``error`` event, a refused request or a network failure) is
 *     on the reply as a structured error and rendered as a notice, never as
 *     the assistant's reply text. Retry sends the person's message again in
 *     place of the failed exchange.
 *
 * Dependencies:
 *     - antd: Layout.Sider, Card, List, Alert, Input
 *     - @motet/react: MotetProvider, useChat
 *     - @motet/client: turnErrorOf, retryAfterHint
 *
 * Usage:
 *     <RightSidebar token={token} collapsed={c} setCollapsed={setC} scope={scope}
 *       currentPath={path} buildHeaders={getAuthHeaders} darkMode={dark} />
 *
 * Notes:
 *     The assistant conversation id lives under ADMIN_CONVERSATION_STORAGE_KEY;
 *     Logout removes it so the next person starts a new conversation.
 */
import { useMemo, useState, useRef, useEffect } from "react";
import { Alert, Button, Layout, Space, Typography, Card, Input, List, Tag } from "antd";
import {
  MessageOutlined,
  ExpandAltOutlined,
  ShrinkOutlined,
  SendOutlined,
  PlusOutlined,
  ReloadOutlined,
} from "@ant-design/icons";
import { retryAfterHint, turnErrorOf, type ChatTurnError } from "@motet/client";
import { MotetProvider, useChat } from "@motet/react";
import type { Scope } from "../hooks/useScope";
import { entryKeyOf } from "./navModel";
import { MarkdownWithMermaid } from "../components/MarkdownWithMermaid";

const { Sider } = Layout;
const { Text } = Typography;
const { TextArea } = Input;

interface RightSidebarProps {
  token: any;
  collapsed: boolean;
  setCollapsed: (collapsed: boolean) => void;
  scope: Scope;
  currentPath: string;
  buildHeaders: () => Record<string, string>;
  darkMode: boolean;
}

/** A turn that ended with no reply and no failure of its own. */
const EMPTY_REPLY: ChatTurnError = {
  code: "empty_reply",
  message: "No response received.",
  retryable: true,
  retryAfterSeconds: null,
};

/** localStorage key for the assistant conversation id; cleared on Logout. */
export const ADMIN_CONVERSATION_STORAGE_KEY = "admin_dashboard_admin_conversation_id";
const STORAGE_KEY = ADMIN_CONVERSATION_STORAGE_KEY;

function makeConversationId(): string {
  if (typeof crypto !== "undefined" && "randomUUID" in crypto) {
    return `admin:${crypto.randomUUID().replace(/-/g, "")}`;
  }
  return `admin:${Math.random().toString(16).slice(2)}${Date.now().toString(16)}`;
}

function currentPageFromPath(path: string): string {
  return (path || "").replace(/^\/+/, "").replace(/\/+$/, "") || "home";
}

/** The sidebar, with the assistant's requests sent as the signed-in person. */
export function RightSidebar(props: RightSidebarProps) {
  const headers = useRef(props.buildHeaders);
  headers.current = props.buildHeaders;
  // One access for the sidebar's life: it asks for the headers before each request.
  const access = useMemo(() => () => ({ headers: headers.current() }), []);
  return (
    <MotetProvider access={access}>
      <AssistantSidebar {...props} />
    </MotetProvider>
  );
}

function AssistantSidebar({
  token,
  collapsed,
  setCollapsed,
  scope,
  currentPath,
  darkMode,
}: RightSidebarProps) {
  const [input, setInput] = useState("");
  const [conversationId, setConversationId] = useState<string>(() => {
    const existing = localStorage.getItem(STORAGE_KEY);
    if (existing && existing.startsWith("admin:")) return existing;
    const created = makeConversationId();
    localStorage.setItem(STORAGE_KEY, created);
    return created;
  });

  const currentPage = useMemo(() => currentPageFromPath(currentPath), [currentPath]);
  const currentEntry = useMemo(() => entryKeyOf(currentPath), [currentPath]);
  const messagesEndRef = useRef<HTMLDivElement>(null);

  const { messages, busy: isSending, send, retry } = useChat({
    conversationId,
    agentId: "motet_admin",
    surfaceId: "ops_dashboard",
    resume: true,
    // The admin assistant's turns do not read the stored conversation, so the page sends it.
    sendTranscript: true,
    context: () => ({
      page_context: {
        current_page: currentPage,
        page_state: {
          tenant_id: scope.tenantId,
          project_id: scope.projectId,
          route: currentPath,
          entry: currentEntry,
        },
      },
    }),
  });

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  const newChat = () => {
    const nextId = makeConversationId();
    setConversationId(nextId);
    localStorage.setItem(STORAGE_KEY, nextId);
  };

  const sendMessage = async () => {
    const text = input.trim();
    if (!text || isSending) return;
    setInput("");
    await send(text);
  };

  return (
    <Sider
      width={640}
      collapsedWidth={48}
      collapsible
      collapsed={collapsed}
      onCollapse={setCollapsed}
      trigger={null}
      reverseArrow
      style={{
        background: token.colorBgLayout,
        borderLeft: `1px solid ${token.colorBorder}`,
      }}
    >
      <Space orientation="vertical" style={{ width: "100%", height: "100%", padding: 8 }}>
        {/* Header with toggle */}
        <Button
          type="text"
          icon={collapsed ? <MessageOutlined /> : <MessageOutlined />}
          onClick={() => setCollapsed(!collapsed)}
          block
          style={{ marginBottom: 8 }}
        >
          {!collapsed && "Motet AI Assistant"}
        </Button>

        {!collapsed && (
          <Card
            size="small"
     
            style={{
              background: token.colorBgContainer,
              flex: 1,
            }}
            styles={{ body: { padding: 16 } }}
          >
            <div style={{ display: "flex", flexDirection: "column", gap: 8, height: "100%" }}>
              <Space style={{ justifyContent: "space-between" }}>
                <Tag color="blue">{currentPage}</Tag>
                <Button size="small" icon={<PlusOutlined />} onClick={newChat}>
                  New
                </Button>
              </Space>
              <div
                style={{
                  flex: 1,
                  minHeight: 280,
                  maxHeight: 420,
                  overflowY: "auto",
                  border: `1px solid ${token.colorBorderSecondary}`,
                  borderRadius: token.borderRadius,
                  padding: 8,
                  background: token.colorBgLayout,
                }}
              >
                {messages.length === 0 ? (
                  <Text type="secondary">Ask about workers, tasks, schedules, deployments, and costs.</Text>
                ) : (
                  <>
                    <List
                      dataSource={messages}
                      renderItem={(item, index) => {
                        const streaming = isSending && index === messages.length - 1;
                        const error = item.role !== "assistant" || streaming
                          ? null
                          : turnErrorOf(item) ?? (item.content.trim() ? null : EMPTY_REPLY);
                        const failedOnly = error && !item.content.trim();
                        const hint = error ? retryAfterHint(error) : "";
                        return (
                          <List.Item style={{ display: "block", padding: "6px 0" }}>
                            {failedOnly ? null : (
                              <Text strong={item.role === "user"}>
                                {item.role === "user" ? "You" : "Admin Assistant"}
                              </Text>
                            )}
                            <div style={{ marginTop: 4, fontSize: 12 }}>
                              {item.role === "assistant" ? (
                                item.content ? (
                                  <MarkdownWithMermaid content={item.content} darkMode={darkMode} />
                                ) : null
                              ) : (
                                item.content
                              )}
                            </div>
                            {error ? (
                              <Alert
                                type={error.retryable ? "warning" : "error"}
                                showIcon
                                title="The reply could not be completed"
                                description={
                                  <>
                                    <div>{error.message}</div>
                                    {hint ? <div>{hint}</div> : null}
                                  </>
                                }
                                action={
                                  error.retryable && index === messages.length - 1 ? (
                                    <Button
                                      size="small"
                                      icon={<ReloadOutlined />}
                                      onClick={() => void retry()}
                                      disabled={isSending}
                                      aria-label="Retry the last message"
                                    >
                                      Retry
                                    </Button>
                                  ) : undefined
                                }
                                style={{ marginTop: 6 }}
                              />
                            ) : null}
                          </List.Item>
                        );
                      }}
                    />
                    <div ref={messagesEndRef} />
                  </>
                )}
              </div>
              <TextArea
                value={input}
                onChange={(e) => setInput(e.target.value)}
                rows={3}
                placeholder="Ask the admin assistant..."
                onPressEnter={(e) => {
                  if (!e.shiftKey) {
                    e.preventDefault();
                    void sendMessage();
                  }
                }}
              />
              <Button type="primary" icon={<SendOutlined />} loading={isSending} onClick={() => void sendMessage()}>
                Send
              </Button>
            </div>
          </Card>
        )}

      
      </Space>
    </Sider>
  );
}
