/**
 * Motet - Chat Explorer - Queued Messages
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-21
 *
 * Description:
 *     The messages that wait for their own turns, above the composer, in
 *     the order they run. Each can be sent now, changed or deleted until its
 *     turn starts. When the turn before them ended without a reply (stopped,
 *     failed, at a limit, waiting for a sign-in) the queue is held, and the
 *     list says why and that sending one goes on with the rest.
 *
 * Dependencies:
 *     - Ant Design: Button, Input, Tooltip, Typography
 *     - @motet/client: ConversationQueue
 *
 * Usage:
 *     <QueuedMessages queue={queue} onSendNow={send} onEdit={edit} onDelete={remove} />
 *
 * Notes:
 *     - The handlers reject when the change was refused; the caller says so
 */
import React, { useState } from "react";
import { Button, Input, Tooltip, Typography } from "antd";
import { DeleteOutlined, EditOutlined, PaperClipOutlined, SendOutlined } from "@ant-design/icons";
import type { ConversationQueue, QueueHold, QueuedConversationMessage } from "@motet/client";

const { Text } = Typography;

const HELD: Record<QueueHold, string> = {
  stopped: "you stopped the turn before",
  failed: "the turn before failed",
  limit: "the turn before stopped at its limit",
  auth_required: "the turn before needs a sign-in",
  expired: "the turn before waited too long for an approval",
  refused: "your access or spending limit does not allow a turn now",
};

/** The list's heading: how many wait, and for what. */
export function queueHeading(queue: ConversationQueue): string {
  const count = queue.messages.length;
  const what = count === 1 ? "1 message queued" : `${count} messages queued`;
  return queue.held ? `${what}, on hold: ${HELD[queue.held] ?? "the turn before ended without a reply"}` : what;
}

function QueuedRow({ message, onSendNow, onEdit, onDelete }: {
  message: QueuedConversationMessage;
  onSendNow: () => Promise<unknown>;
  onEdit: (text: string) => Promise<unknown>;
  onDelete: () => Promise<unknown>;
}) {
  const [draft, setDraft] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const run = (change: () => Promise<unknown>) => {
    setBusy(true);
    void change().finally(() => setBusy(false));
  };
  const save = () => {
    const text = (draft ?? "").trim();
    if (!text) return;
    if (text === message.text) setDraft(null);
    else run(() => onEdit(text).then(() => setDraft(null)));
  };
  const name = `queued message ${message.place}`;
  if (draft != null) {
    return (
      <li className="queued-message">
        <Input.TextArea
          autoFocus
          autoSize={{ minRows: 1, maxRows: 6 }}
          aria-label={`Edit ${name}`}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Escape") setDraft(null);
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
              e.preventDefault();
              save();
            }
          }}
        />
        <Button size="small" type="primary" loading={busy} disabled={!draft.trim()} onClick={save}>Save</Button>
        <Button size="small" disabled={busy} onClick={() => setDraft(null)}>Cancel</Button>
      </li>
    );
  }
  return (
    <li className="queued-message">
      <Text className="queued-message-text" ellipsis={{ tooltip: message.text }}>
        {message.attachments.length > 0 ? <PaperClipOutlined aria-label={`${message.attachments.length} attached`} /> : null}
        {message.attachments.length > 0 ? " " : ""}
        {message.text || message.attachments.map((a) => a.filename).join(", ")}
      </Text>
      <Tooltip title="Send now">
        <Button size="small" type="text" aria-label={`Send ${name} now`} icon={<SendOutlined />} loading={busy} onClick={() => run(onSendNow)} />
      </Tooltip>
      <Tooltip title="Edit">
        <Button size="small" type="text" aria-label={`Edit ${name}`} icon={<EditOutlined />} disabled={busy} onClick={() => setDraft(message.text)} />
      </Tooltip>
      <Tooltip title="Delete">
        <Button size="small" type="text" aria-label={`Delete ${name}`} icon={<DeleteOutlined />} disabled={busy} onClick={() => run(onDelete)} />
      </Tooltip>
    </li>
  );
}

export function QueuedMessages({ queue, onSendNow, onEdit, onDelete }: {
  queue: ConversationQueue;
  onSendNow: (messageId: string) => Promise<unknown>;
  onEdit: (messageId: string, text: string) => Promise<unknown>;
  onDelete: (messageId: string) => Promise<unknown>;
}): React.ReactElement | null {
  if (queue.messages.length === 0) return null;
  return (
    <section className="queued-messages" aria-label="Queued messages">
      <Text type={queue.held ? "warning" : "secondary"} className="queued-messages-heading">
        {queueHeading(queue)}
        {queue.held ? ". Send one to go on." : ""}
      </Text>
      <ol>
        {queue.messages.map((message) => (
          <QueuedRow
            key={message.message_id}
            message={message}
            onSendNow={() => onSendNow(message.message_id)}
            onEdit={(text) => onEdit(message.message_id, text)}
            onDelete={() => onDelete(message.message_id)}
          />
        ))}
      </ol>
    </section>
  );
}
