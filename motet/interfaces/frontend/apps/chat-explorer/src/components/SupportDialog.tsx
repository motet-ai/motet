/**
 * Motet - Chat Explorer - Send to support dialog
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     Send to support: the person picks what of the current conversation
 *     their organization's admins may read, and sees their own requests.
 *
 *     - A turn (the last one by default) and how much: this turn, the
 *       turns up to it, or the whole conversation.
 *     - The files those turns used, each a checkbox (none ticked by
 *       default): only the ticked ones are shared.
 *     - What they need help with.
 *     - A confirmation that says exactly what is shared, that it is a
 *       snapshot, that one admin picks it up and each read is recorded,
 *       and that it can be withdrawn.
 *     - Your requests: open and recent ones, whether an admin has picked
 *       each up, and Withdraw.
 *
 * Dependencies:
 *     - Ant Design: Modal, Radio, Select, Checkbox, Input, Button, Typography
 *     - @motet/client: error normalization, countText
 *     - @motet/client: the support calls and what a choice shares (sharedTurns, sharableFiles)
 *     - ../api/support: the confirmation's wording
 *     - ./TurnErrorNotice: error notices with Retry
 *     - ./PanelNotice: the result line for the last action
 *
 * Usage:
 *     <SupportDialog
 *       open={supportOpen}
 *       onClose={() => setSupportOpen(false)}
 *       headers={memoryHeaders}
 *       conversationId={conversationId}
 *     />
 *
 * Notes:
 *     - The preview and the person's requests reload each time the dialog
 *       opens and when the conversation changes while it is open.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button, Checkbox, Empty, Flex, Input, Modal, Radio, Select, Space, Spin, Tag, Typography } from "antd";
import {
  chatTurnErrorFromUnknown, countText, type ChatTurnError, mySupportRequests, previewSupport, sharableFiles,
  shareWithSupport, sharedTurns, withdrawSupportRequest, type SupportPreview, type SupportRequest, type SupportScope,
} from "@motet/client";
import { shareSummary } from "../api/support";
import { TurnErrorNotice } from "./TurnErrorNotice";
import { PanelNotice, type Notice } from "./PanelNotice";

const { Text, Paragraph } = Typography;
const MESSAGE_MAX = 2000;

export interface SupportDialogProps {
  open: boolean;
  onClose: () => void;
  /** Request headers (auth and X-Project-Id) the rest of Chat Explorer sends. */
  headers: Record<string, string>;
  /** The conversation shown; nothing to share without one. */
  conversationId: string | null | undefined;
}


function formatDate(iso?: string | null): string {
  if (!iso) return "";
  return new Date(iso).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

function requestState(request: SupportRequest): string {
  if (!request.open) return request.ended_at ? `Ended ${formatDate(request.ended_at)}` : "Ended";
  return request.holder_id ? "An admin has picked it up" : "Waiting for an admin";
}

export function SupportDialog({ open, onClose, headers, conversationId }: SupportDialogProps) {
  const [preview, setPreview] = useState<SupportPreview | null>(null);
  const [requests, setRequests] = useState<SupportRequest[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<ChatTurnError | null>(null);
  const [turnAt, setTurnAt] = useState("");
  const [scope, setScope] = useState<SupportScope>("turn");
  const [fileIds, setFileIds] = useState<string[]>([]);
  const [message, setMessage] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [sending, setSending] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const headersRef = useRef(headers);
  headersRef.current = headers;
  const loadSeq = useRef(0);

  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    setLoading(true);
    setLoadError(null);
    try {
      const [prev, mine] = await Promise.all([
        conversationId ? previewSupport({ headers: headersRef.current }, conversationId) : Promise.resolve(null),
        mySupportRequests({ headers: headersRef.current }),
      ]);
      if (seq !== loadSeq.current) return;
      setPreview(prev);
      setRequests(mine.requests);
      const last = prev?.turns[prev.turns.length - 1];
      setTurnAt(last?.turn_at ?? "");
    } catch (error) {
      if (seq !== loadSeq.current) return;
      setLoadError(chatTurnErrorFromUnknown(error));
    } finally {
      if (seq === loadSeq.current) setLoading(false);
    }
  }, [conversationId]);

  useEffect(() => {
    if (!open) return;
    setNotice(null);
    setConfirming(false);
    setScope("turn");
    setFileIds([]);
    setMessage("");
    void load();
  }, [open, load]);

  const turns = useMemo(() => preview?.turns ?? [], [preview]);
  const chosen = useMemo(() => sharedTurns(turns, turnAt, scope), [turns, turnAt, scope]);
  const files = useMemo(() => sharableFiles(chosen), [chosen]);
  const chosenFiles = fileIds.filter((id) => files.some((f) => f.artifact_id === id));

  const send = async () => {
    if (!conversationId) return;
    setSending(true);
    setNotice(null);
    try {
      await shareWithSupport({ headers: headersRef.current }, {
        conversation_id: conversationId,
        turn_at: scope === "all" ? "" : turnAt,
        scope,
        file_ids: chosenFiles,
        message: message.trim(),
      });
      setNotice({ kind: "success", text: "Sent. Your organization's admins can read what you shared." });
      setConfirming(false);
      setMessage("");
      setFileIds([]);
      const mine = await mySupportRequests({ headers: headersRef.current });
      setRequests(mine.requests);
    } catch (error) {
      setNotice({ kind: "error", text: "That could not be sent.", error: chatTurnErrorFromUnknown(error) });
    } finally {
      setSending(false);
    }
  };

  const withdraw = async (request: SupportRequest) => {
    setBusyId(request.request_id);
    setNotice(null);
    try {
      await withdrawSupportRequest({ headers: headersRef.current }, request.request_id);
      setNotice({ kind: "success", text: "Withdrawn. Admins can no longer read it." });
      const mine = await mySupportRequests({ headers: headersRef.current });
      setRequests(mine.requests);
    } catch (error) {
      setNotice({ kind: "error", text: "That request could not be withdrawn.", error: chatTurnErrorFromUnknown(error) });
    } finally {
      setBusyId(null);
    }
  };

  const turnOptions = turns.map((t, i) => ({
    value: t.turn_at,
    label: `${i + 1}. ${t.question || "(no text)"}`,
  }));

  const footer = confirming
    ? [
        <Button key="back" onClick={() => setConfirming(false)} disabled={sending}>
          Back
        </Button>,
        <Button key="send" type="primary" loading={sending} onClick={() => void send()}>
          Send to support
        </Button>,
      ]
    : [
        <Button key="close" onClick={onClose}>
          Close
        </Button>,
        <Button
          key="next"
          type="primary"
          disabled={!conversationId || chosen.length === 0}
          onClick={() => setConfirming(true)}
        >
          Review
        </Button>,
      ];

  return (
    <Modal open={open} onCancel={onClose} title="Send to support" footer={footer} width={620} destroyOnHidden>
      <PanelNotice notice={notice} />

      {loadError ? (
        <TurnErrorNotice
          error={loadError}
          title="This conversation could not be loaded"
          onRetry={() => void load()}
          retryLabel="Retry"
          alwaysOfferRetry
          style={{ marginBottom: 12 }}
        />
      ) : null}

      {loading && preview === null ? (
        <Flex justify="center" style={{ padding: 24 }}>
          <Spin aria-label="Loading" />
        </Flex>
      ) : null}

      {!loading && !loadError && !conversationId ? (
        <Paragraph type="secondary">Open the conversation you need help with, then send it from here.</Paragraph>
      ) : null}

      {preview && turns.length === 0 ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="This conversation has nothing to share yet." />
      ) : null}

      {preview && turns.length > 0 && !confirming ? (
        <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
          <Paragraph type="secondary" style={{ marginBottom: 0 }}>
            Share part of this conversation with your organization's admins so they can help. They see only what you
            choose here.
          </Paragraph>
          <div>
            <Text strong>How much</Text>
            <Radio.Group
              value={scope}
              onChange={(e) => setScope(e.target.value as SupportScope)}
              style={{ display: "flex", flexDirection: "column", gap: 4, marginTop: 4 }}
            >
              <Radio value="turn">Just one turn</Radio>
              <Radio value="upto">The turns up to and including it</Radio>
              <Radio value="all">The whole conversation ({countText(turns.length, "turn")})</Radio>
            </Radio.Group>
          </div>
          {scope !== "all" ? (
            <div>
              <Text strong id="support-turn-label">
                Turn
              </Text>
              <Select
                aria-labelledby="support-turn-label"
                value={turnAt}
                onChange={setTurnAt}
                options={turnOptions}
                style={{ width: "100%", marginTop: 4 }}
              />
            </div>
          ) : null}
          {files.length > 0 ? (
            <div>
              <Text strong>Files those turns used</Text>
              <Paragraph type="secondary" style={{ marginBottom: 4 }}>
                Tick the ones admins may open too.
              </Paragraph>
              <Checkbox.Group
                value={chosenFiles}
                onChange={(values) => setFileIds(values as string[])}
                style={{ display: "flex", flexDirection: "column", gap: 4 }}
                options={files.map((f) => ({ value: f.artifact_id, label: f.name || f.artifact_id }))}
              />
            </div>
          ) : null}
          <div>
            <Text strong id="support-message-label">
              What do you need help with?
            </Text>
            <Input.TextArea
              aria-labelledby="support-message-label"
              value={message}
              onChange={(e) => setMessage(e.target.value)}
              maxLength={MESSAGE_MAX}
              showCount
              autoSize={{ minRows: 2, maxRows: 6 }}
              style={{ marginTop: 4 }}
            />
          </div>
        </Space>
      ) : null}

      {confirming ? (
        <Space orientation="vertical" size="small" style={{ width: "100%" }}>
          <Paragraph>{shareSummary(chosen.length, chosenFiles.length)}</Paragraph>
          <ul className="panel-list" aria-label="Turns you are sharing">
            {chosen.map((t) => (
              <li key={t.turn_at} className="panel-row">
                <div className="panel-row-text">
                  <span>{t.question || "(no text)"}</span>
                </div>
                {t.reply ? (
                  <div className="panel-row-meta">
                    <Text type="secondary">{t.reply}</Text>
                  </div>
                ) : null}
              </li>
            ))}
          </ul>
          {chosenFiles.length > 0 ? (
            <Text type="secondary">
              Files: {files.filter((f) => chosenFiles.includes(f.artifact_id)).map((f) => f.name).join(", ")}
            </Text>
          ) : null}
        </Space>
      ) : null}

      {requests.length > 0 && !confirming ? (
        <section aria-label="Your requests" className="panel-section">
          <Text strong>Your requests</Text>
          <ul className="panel-list" aria-label="Your requests">
            {requests.map((r) => (
              <li key={r.request_id} className="panel-row">
                <div className="panel-row-text">
                  <span>{r.message || "(no message)"}</span>
                </div>
                <div className="panel-row-meta">
                  <Text type="secondary">
                    {formatDate(r.created_at)} · {countText(r.turn_count, "turn")}
                    {r.file_count ? ` · ${countText(r.file_count, "file")}` : ""}
                  </Text>{" "}
                  <Tag className="panel-tag">{requestState(r)}</Tag>
                </div>
                {r.open ? (
                  <Space size="small" className="panel-row-actions">
                    <Button size="small" loading={busyId === r.request_id} onClick={() => void withdraw(r)}>
                      Withdraw
                    </Button>
                  </Space>
                ) : null}
              </li>
            ))}
          </ul>
        </section>
      ) : null}
    </Modal>
  );
}
