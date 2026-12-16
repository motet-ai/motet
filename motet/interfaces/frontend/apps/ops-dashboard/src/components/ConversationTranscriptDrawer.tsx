/**
 * Motet - Ops Dashboard - Opened conversation
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     The drawer that shows a person's conversation an admin opened (POST
 *     /api/v1/conversations/{id}/admin-open), read only: its title (the
 *     person's first message), whose it is, what the open was recorded on
 *     (the caller's own, a case or a reason), and the transcript turn by
 *     turn (who said it and when; the agent's replies rendered as
 *     Markdown; the files attached and the tools used named, not opened).
 *     Manage › Conversations and a search inside a case on the Cases page
 *     open conversations through it.
 *
 * Dependencies:
 *     - antd: Drawer, Descriptions, Alert
 *     - ../api/conversations: the opened conversation's shape and speaker names
 *     - ./MarkdownWithMermaid: the agent's replies
 *
 * Usage:
 *     <ConversationTranscriptDrawer opened={opened} labels={principals} onClose={() => setOpened(null)} />
 *
 * Notes:
 *     - The transcript lives only in the caller's state; closing the
 *       drawer drops it, and nothing is cached or stored in the browser.
 */
import { Alert, Descriptions, Drawer, Empty, Space, Tag, Typography, theme } from "antd";
import { accessBasisLabel } from "../api/accessRows";
import { transcriptSpeaker, type AdminConversationResponse } from "../api/conversations";
import { principalText, type PrincipalLabels } from "../api/principals";
import { useTheme } from "../context/ThemeContext";
import { MarkdownWithMermaid } from "./MarkdownWithMermaid";
import { PrincipalName } from "./PrincipalName";

const { Text, Paragraph } = Typography;

interface ConversationTranscriptDrawerProps {
  opened: AdminConversationResponse | null;
  labels: PrincipalLabels;
  onClose: () => void;
}

function at(value?: string | null): string {
  return value ? new Date(value).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "";
}

export function ConversationTranscriptDrawer({ opened, labels, onClose }: ConversationTranscriptDrawerProps) {
  const { token } = theme.useToken();
  const darkMode = useTheme();
  const history = opened?.conversation.history ?? [];
  const ownerName = opened ? principalText(opened.owner_id, labels) : "";
  return (
    <Drawer
      open={Boolean(opened)}
      onClose={onClose}
      size={880}
      destroyOnHidden
      title={
        opened ? (
          <Space orientation="vertical" size={0}>
            <span>{opened.title || "Untitled conversation"}</span>
            <Text type="secondary" style={{ fontSize: 12, fontWeight: "normal" }}>
              {ownerName}'s conversation, read only
            </Text>
          </Space>
        ) : null
      }
    >
      {opened ? (
        <Space orientation="vertical" size={16} style={{ width: "100%" }}>
          <Descriptions size="small" column={2} bordered>
            <Descriptions.Item label="Whose">
              <PrincipalName id={opened.owner_id} labels={labels} />
            </Descriptions.Item>
            <Descriptions.Item label="Opened on">
              {opened.basis === "owner" ? "Your conversation" : accessBasisLabel(opened.basis)}
            </Descriptions.Item>
            <Descriptions.Item label="Messages">{history.length}</Descriptions.Item>
            <Descriptions.Item label="Conversation">
              <Text copyable={{ text: opened.conversation.conversation_id }} style={{ fontFamily: "monospace", fontSize: 12 }}>
                {opened.conversation.conversation_id.slice(0, 12)}
              </Text>
            </Descriptions.Item>
          </Descriptions>
          {opened.basis !== "owner" ? (
            <Alert
              type="warning"
              showIcon
              title={`Showing ${ownerName}'s conversation for this visit only`}
              description="It is not saved in this browser. Closing this panel or reloading the page hides it; opening it again is a new recorded open."
            />
          ) : null}
          {history.length ? (
            history.map((message, index) => (
              <div
                key={`${message.created_at}-${index}`}
                style={{
                  padding: "10px 12px",
                  borderRadius: 8,
                  background: message.role === "user" ? token.colorFillSecondary : token.colorBgContainer,
                  border: `1px solid ${token.colorBorderSecondary}`,
                }}
              >
                <Space size={8} style={{ marginBottom: 4 }}>
                  <Text strong>{transcriptSpeaker(message, ownerName)}</Text>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {at(message.created_at)}
                  </Text>
                </Space>
                {message.role === "assistant" ? (
                  <div style={{ overflowWrap: "anywhere" }}>
                    <MarkdownWithMermaid content={message.content} darkMode={darkMode} />
                  </div>
                ) : (
                  <Paragraph style={{ whiteSpace: "pre-wrap", marginBottom: 0 }}>{message.content}</Paragraph>
                )}
                {message.attachments?.length || message.tool_summaries?.length || message.spawn_children?.length ? (
                  <Space size={[4, 4]} wrap style={{ marginTop: 6 }}>
                    {(message.attachments ?? []).map((a) => (
                      <Tag key={a.artifact_id}>File: {a.filename}</Tag>
                    ))}
                    {(message.tool_summaries ?? []).map((t, i) => (
                      <Tag key={`${t.tool_name}-${i}`} color={t.status === "error" ? "red" : undefined}>
                        Tool: {t.tool_name}
                      </Tag>
                    ))}
                    {(message.spawn_children ?? []).map((c) => (
                      <Tag key={c.child_conversation_id} color="purple">
                        Spawned: {c.agent_id || c.title}
                      </Tag>
                    ))}
                  </Space>
                ) : null}
              </div>
            ))
          ) : (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No messages in this conversation." />
          )}
        </Space>
      ) : null}
    </Drawer>
  );
}
