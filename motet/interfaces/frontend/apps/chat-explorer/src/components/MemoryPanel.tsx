/**
 * Motet - Chat Explorer - Memory Panel
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The person's Memory view in the right rail, titled with the project, that
 *     lists what the agents remember about the signed-in person in it, and
 *     lets them add, correct, confirm and forget it.
 *
 *     - Current facts, pinned first, then newest. Each shows its text, where
 *       it came from in plain words ("You told me", "You confirmed", "Your
 *       organization", "I inferred this") and when it was saved.
 *     - Facts the person has not confirmed are marked, with "That's right"
 *       (confirm) and "Forget".
 *     - Instructions say whether every chat follows them: "Every chat", or
 *       "Not applied" with why on hover (more instructions than fit in a
 *       chat, the newest win; or the organization's memory settings). One
 *       I inferred says confirming it makes every chat follow it. The
 *       toolbar counts instructions left out. An instruction offers no
 *       Pin, since a pin changes nothing for it (one already pinned can be
 *       unpinned).
 *     - "Pin" keeps a current fact in every chat, whatever is asked; "Unpin"
 *       stops that. Facts about who the person is are pinned when they say
 *       them, and allergies and dietary restrictions come first; a pin the
 *       person sets comes before those about who they are.
 *     - "Check these": facts I picked up that differ from something the
 *       person told me, held until they choose "Keep this" (it replaces the
 *       old one) or "Forget". Held facts are never used in a chat.
 *     - "From your organization": the project's facts an admin wrote, which
 *       I also use; shown read-only.
 *     - Edit replaces the text with a new fact; the old version moves to
 *       history. Opening Edit puts the cursor in the box, after the text.
 *     - Forget asks first and names the older versions it also removes, then
 *       says what was removed.
 *     - "Show history" lists replaced facts, greyed, with when each was
 *       replaced.
 *     - "Tell me something to remember" stores a fact the person states.
 *     - Empty, loading and error states: a failed load shows the error with
 *       Retry, never an empty list.
 *     - A row of tags says who can see the person's data: the
 *       organization's admin access and the oversight that applies here,
 *       each with its sentence on hover (``PrivacyTags``, GET
 *       /api/v1/privacy/notice).
 *
 * Dependencies:
 *     - Ant Design: Button, Input, Modal, Switch, Tag, Empty, Spin, Typography
 *     - @ant-design/icons: action and state icons
 *     - @motet/client: ChatTurnError and error normalization, countText
 *     - @motet/client: the facts calls
 *     - ../utils/memoryFacts: labels, ordering and the forget cascade
 *     - ./TurnErrorNotice: error notices with Retry
 *     - ./PanelNotice: the result line for the last action
 *     - ./PrivacyNotice: the privacy tags
 *     - ./RailView: the rail view frame
 *
 * Usage:
 *     <MemoryPanel
 *       open={railOpen && railView === "memory"}
 *       headers={buildRequestHeaders(requestAuth)}
 *       scopeKey={requestProjectId ?? ""}
 *       projectLabel="Sales"
 *     />
 *
 * Notes:
 *     - One GET loads current and replaced facts together, so the forget
 *       confirmation can count older versions even with history hidden.
 *     - Facts reload when the view starts showing and when ``scopeKey`` (the
 *       project) changes while it is open.
 *     - Results and failures of each action are announced in a polite live
 *       region at the top of the panel.
 *     - The forget confirmation uses ``Modal.useModal`` so it follows the
 *       app's light or dark theme.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button, Empty, Flex, Input, Modal, Space, Spin, Switch, Tag, Tooltip, Typography } from "antd";
import {
  CheckOutlined,
  DeleteOutlined,
  EditOutlined,
  PushpinFilled,
  PushpinOutlined,
  ReloadOutlined,
  QuestionCircleOutlined,
} from "@ant-design/icons";
import {
  chatTurnErrorFromUnknown, countText, type ChatTurnError, createFact, forgetFact, listFacts, updateFact, type Fact,
} from "@motet/client";
import {
  conflictsOf,
  confirmToApplyHint,
  currentFacts,
  focusAtEnd,
  factKindLabel,
  factOriginLabel,
  formatFactDate,
  heldFacts,
  instructionMark,
  instructionsOverLimit,
  isHeld,
  isOrganizations,
  isUnconfirmed,
  organizationFacts,
  olderVersions,
  olderVersionsPhrase,
  replacedAt,
  replacedFacts,
} from "../utils/memoryFacts";
import { TurnErrorNotice } from "./TurnErrorNotice";
import { PanelNotice, type Notice } from "./PanelNotice";
import { PrivacyTags, usePrivacyNotice } from "./PrivacyNotice";
import { RailView } from "./RailView";

const { Text, Paragraph } = Typography;

export interface MemoryPanelProps {
  /** True while the view is showing in the rail; it loads then. */
  open: boolean;
  /** Request headers (auth and X-Project-Id) the rest of Chat Explorer sends. */
  headers: Record<string, string>;
  /** Changes when the project changes; the panel reloads. */
  scopeKey: string;
  /** Project name to show, when the person has more than one project. */
  projectLabel?: string | null;
}


/** One fact row in the current list or in history. */
function FactRow({
  fact,
  busy,
  editing,
  conflicting = [],
  onEdit,
  onCancelEdit,
  onSaveEdit,
  onConfirm,
  onPin,
  onForget,
}: {
  fact: Fact;
  busy: boolean;
  editing: boolean;
  /** For a held fact: the facts it differs from. */
  conflicting?: Fact[];
  onEdit: () => void;
  onCancelEdit: () => void;
  onSaveEdit: (text: string) => void;
  onConfirm: () => void;
  onPin: (pinned: boolean) => void;
  onForget: () => void;
}) {
  const replaced = fact.status === "superseded";
  const held = isHeld(fact);
  const organizations = isOrganizations(fact);
  const unconfirmed = !replaced && !held && !organizations && isUnconfirmed(fact);
  const mark = instructionMark(fact);
  const confirmHint = unconfirmed ? confirmToApplyHint(fact) : null;
  // A pin changes nothing for an instruction every chat follows anyway; only an existing pin can be removed.
  const canPin = fact.kind !== "instruction" || fact.pinned;
  const [draft, setDraft] = useState(fact.text);
  const editRef = useRef<any>(null);

  useEffect(() => {
    if (!editing) return undefined;
    setDraft(fact.text);
    // After the box is laid out (autoSize measures it first), so the focus sticks and
    // typing continues the text instead of going to the page.
    const frame = requestAnimationFrame(() => focusAtEnd(editRef.current));
    return () => cancelAnimationFrame(frame);
  }, [editing, fact.text]);

  const trimmed = draft.trim();
  const canSave = trimmed.length > 0 && trimmed !== fact.text.trim();
  const short = fact.text.length > 60 ? `${fact.text.slice(0, 57)}…` : fact.text;

  return (
    <li className={`panel-row${replaced ? " memory-fact-replaced" : ""}${unconfirmed ? " memory-fact-unconfirmed" : ""}`}>
      {editing ? (
        <div>
          <label className="memory-sr-only" htmlFor={`memory-edit-${fact.id}`}>
            Edit what I remember
          </label>
          <Input.TextArea
            id={`memory-edit-${fact.id}`}
            ref={editRef}
            autoFocus
            value={draft}
            maxLength={2000}
            autoSize={{ minRows: 2, maxRows: 6 }}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") onCancelEdit();
              if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && canSave) onSaveEdit(trimmed);
            }}
          />
          <Text type="secondary" className="memory-hint">
            Saving keeps the old version in history.
          </Text>
          <Space size="small" style={{ marginTop: 6 }}>
            <Button size="small" type="primary" disabled={!canSave} loading={busy} onClick={() => onSaveEdit(trimmed)}>
              Save
            </Button>
            <Button size="small" onClick={onCancelEdit} disabled={busy}>
              Cancel
            </Button>
          </Space>
        </div>
      ) : (
        <>
          <div className="panel-row-text">
            {fact.pinned && !replaced ? (
              <Tooltip title="Used in every chat">
                <PushpinFilled className="memory-pin" aria-label="Pinned: used in every chat" role="img" />
              </Tooltip>
            ) : null}
            <span>{fact.text}</span>
          </div>
          {confirmHint ? (
            <Text type="secondary" className="memory-hint">
              {confirmHint}
            </Text>
          ) : null}
          {held && conflicting.length ? (
            <Text type="secondary" className="memory-hint">
              This differs from what you told me: {conflicting.map((c) => `“${c.text}”`).join(", ")}
            </Text>
          ) : null}
          <Flex wrap gap={6} align="center" className="panel-row-meta">
            <Text type="secondary">{factOriginLabel(fact)}</Text>
            <Text type="secondary" aria-hidden>
              ·
            </Text>
            {replaced ? (
              <Text type="secondary">Replaced {formatFactDate(replacedAt(fact)) || "earlier"}</Text>
            ) : (
              <Text type="secondary">Saved {formatFactDate(fact.created_at)}</Text>
            )}
            <Tag bordered={false} className="panel-tag">
              {factKindLabel(fact.kind)}
            </Tag>
            {mark ? (
              <Tooltip title={mark.tip}>
                <Tag color={mark.color} bordered={mark.color === "default" ? false : undefined} aria-label={`${mark.label}: ${mark.tip}`}>
                  {mark.label}
                </Tag>
              </Tooltip>
            ) : null}
            {unconfirmed ? (
              <Tag color="warning" icon={<QuestionCircleOutlined />}>
                Not confirmed
              </Tag>
            ) : null}
            {held ? (
              <Tag color="warning" icon={<QuestionCircleOutlined />}>
                Check this
              </Tag>
            ) : null}
          </Flex>
          {organizations ? null : (
          <Space size={4} wrap className="panel-row-actions">
            {held ? (
              <Button size="small" icon={<CheckOutlined />} loading={busy} onClick={onConfirm} aria-label={`Keep this: ${short}`}>
                Keep this
              </Button>
            ) : null}
            {unconfirmed ? (
              <Button size="small" icon={<CheckOutlined />} loading={busy} onClick={onConfirm} aria-label={`That's right: ${short}`}>
                That's right
              </Button>
            ) : null}
            {!replaced && !held ? (
              <Button size="small" type="text" icon={<EditOutlined />} disabled={busy} onClick={onEdit} aria-label={`Edit: ${short}`}>
                Edit
              </Button>
            ) : null}
            {!replaced && !held && canPin ? (
              <Button
                size="small"
                type="text"
                icon={fact.pinned ? <PushpinFilled /> : <PushpinOutlined />}
                disabled={busy}
                onClick={() => onPin(!fact.pinned)}
                aria-label={`${fact.pinned ? "Unpin" : "Pin"}: ${short}`}
              >
                {fact.pinned ? "Unpin" : "Pin"}
              </Button>
            ) : null}
            <Button
              size="small"
              type="text"
              danger
              icon={<DeleteOutlined />}
              disabled={busy}
              onClick={onForget}
              aria-label={`Forget: ${short}`}
            >
              Forget
            </Button>
          </Space>
          )}
        </>
      )}
    </li>
  );
}

export function MemoryPanel({ open, headers, scopeKey, projectLabel }: MemoryPanelProps) {
  const [facts, setFacts] = useState<Fact[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<ChatTurnError | null>(null);
  const [showHistory, setShowHistory] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [newText, setNewText] = useState("");
  const privacy = usePrivacyNotice(headers, scopeKey, open);
  const [adding, setAdding] = useState(false);
  // Hook-based confirm so the dialog follows the app's light or dark theme.
  const [modal, modalContext] = Modal.useModal();
  const headersRef = useRef(headers);
  headersRef.current = headers;
  const loadSeq = useRef(0);

  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    setLoading(true);
    setLoadError(null);
    try {
      const res = await listFacts({ headers: headersRef.current }, { includeSuperseded: true });
      if (seq !== loadSeq.current) return;
      setFacts(res.facts ?? []);
    } catch (error) {
      if (seq !== loadSeq.current) return;
      setLoadError(chatTurnErrorFromUnknown(error));
    } finally {
      if (seq === loadSeq.current) setLoading(false);
    }
  }, []);

  // A new project is a different memory: drop what was shown and reload.
  useEffect(() => {
    setFacts(null);
    setEditingId(null);
    setNotice(null);
  }, [scopeKey]);

  useEffect(() => {
    if (!open) return;
    setNotice(null);
    void load();
  }, [open, scopeKey, load]);

  const all = facts ?? [];
  const current = useMemo(() => currentFacts(all), [all]);
  const held = useMemo(() => heldFacts(all), [all]);
  const organization = useMemo(() => organizationFacts(all), [all]);
  const history = useMemo(() => replacedFacts(all), [all]);

  const fail = (text: string, error: unknown) => {
    const info = chatTurnErrorFromUnknown(error);
    setNotice({ kind: "error", text, error: info });
  };

  const handleAdd = async () => {
    const text = newText.trim();
    if (!text) return;
    setAdding(true);
    setNotice(null);
    try {
      const res = await createFact({ headers: headersRef.current }, { text });
      setNewText("");
      if (res.duplicate_of) {
        setNotice({ kind: "success", text: "I already remember that." });
      } else if (res.superseded?.length) {
        setNotice({ kind: "success", text: "Remembered. It replaces what I had before; the old version is kept in history." });
      } else {
        setNotice({ kind: "success", text: "Remembered." });
      }
      await load();
    } catch (error) {
      fail("That could not be saved.", error);
    } finally {
      setAdding(false);
    }
  };

  const handleSaveEdit = async (fact: Fact, text: string) => {
    setBusyId(fact.id);
    setNotice(null);
    try {
      await updateFact({ headers: headersRef.current }, fact.id, { text });
      setEditingId(null);
      setNotice({ kind: "success", text: "Updated; the old version is kept in history." });
      await load();
    } catch (error) {
      fail("That change could not be saved.", error);
    } finally {
      setBusyId(null);
    }
  };

  const handleConfirm = async (fact: Fact) => {
    setBusyId(fact.id);
    setNotice(null);
    try {
      await updateFact({ headers: headersRef.current }, fact.id, { confirm: true });
      setNotice({
        kind: "success",
        text: isHeld(fact)
          ? "Kept. It replaces what I had before; the old version is kept in history."
          : "Thanks, marked as confirmed.",
      });
      await load();
    } catch (error) {
      fail("That could not be confirmed.", error);
    } finally {
      setBusyId(null);
    }
  };

  const handlePin = async (fact: Fact, pinned: boolean) => {
    setBusyId(fact.id);
    setNotice(null);
    try {
      await updateFact({ headers: headersRef.current }, fact.id, { pinned });
      setNotice({
        kind: "success",
        text: pinned ? "Pinned: I'll keep this in mind in every chat." : "Unpinned: I'll use it when it's relevant.",
      });
      await load();
    } catch (error) {
      fail(pinned ? "That could not be pinned." : "That could not be unpinned.", error);
    } finally {
      setBusyId(null);
    }
  };

  const doForget = async (fact: Fact) => {
    setBusyId(fact.id);
    setNotice(null);
    try {
      const res = await forgetFact({ headers: headersRef.current }, fact.id);
      const extra = res.cascaded.length;
      setNotice({
        kind: "success",
        text: extra > 0 ? `Forgotten, with ${olderVersionsPhrase(extra)}.` : "Forgotten.",
      });
      if (editingId === fact.id) setEditingId(null);
      await load();
    } catch (error) {
      fail("That could not be forgotten.", error);
    } finally {
      setBusyId(null);
    }
  };

  const handleForget = (fact: Fact) => {
    const older = olderVersions(fact, all);
    void modal.confirm({
      title: "Forget this?",
      okText: older.length ? `Forget all ${older.length + 1}` : "Forget",
      okButtonProps: { danger: true },
      cancelText: "Cancel",
      content: (
        <div>
          <Paragraph className="memory-quote">“{fact.text}”</Paragraph>
          {older.length ? (
            <>
              <Paragraph style={{ marginBottom: 4 }}>
                This also removes the {olderVersionsPhrase(older.length)} it replaced:
              </Paragraph>
              <ul className="memory-confirm-list">
                {older.map((o) => (
                  <li key={o.id}>“{o.text}”</li>
                ))}
              </ul>
            </>
          ) : null}
          <Paragraph type="secondary" style={{ marginBottom: 0 }}>
            I won't use it in any chat after this. Your conversations stay as they are. This cannot be undone.
          </Paragraph>
        </div>
      ),
      onOk: () => doForget(fact),
    });
  };

  const rowProps = (fact: Fact) => ({
    fact,
    busy: busyId === fact.id,
    editing: editingId === fact.id,
    onEdit: () => setEditingId(fact.id),
    onCancelEdit: () => setEditingId(null),
    onSaveEdit: (text: string) => void handleSaveEdit(fact, text),
    onConfirm: () => void handleConfirm(fact),
    onPin: (pinned: boolean) => void handlePin(fact, pinned),
    onForget: () => handleForget(fact),
    conflicting: isHeld(fact) ? conflictsOf(fact, all) : [],
  });

  const unconfirmedCount = current.filter(isUnconfirmed).length;
  const overLimitCount = instructionsOverLimit(current);

  return (
    <RailView
      title={projectLabel ? `Memory · ${projectLabel}` : "Memory"}
      extra={
        <Button
          size="small"
          type="text"
          icon={<ReloadOutlined />}
          onClick={() => void load()}
          loading={loading && facts !== null}
          aria-label="Reload memory"
          title="Reload"
        />
      }
    >
      {modalContext}
      <PrivacyTags notice={privacy} omit={["file_sharing"]} />

      <form
        className="memory-add"
        onSubmit={(e) => {
          e.preventDefault();
          void handleAdd();
        }}
      >
        <label htmlFor="memory-add-input" className="memory-add-label">
          Tell me something to remember
        </label>
        <Flex gap={8} align="start">
          <Input
            id="memory-add-input"
            value={newText}
            maxLength={2000}
            placeholder="e.g. I'm vegetarian"
            onChange={(e) => setNewText(e.target.value)}
            disabled={adding}
          />
          <Button htmlType="submit" type="primary" loading={adding} disabled={!newText.trim()}>
            Remember
          </Button>
        </Flex>
      </form>

      <PanelNotice notice={notice} />

      <Flex justify="space-between" align="center" className="memory-toolbar">
        <Text strong>
          {current.length === 0 ? "What I remember" : `${countText(current.length, "thing")} I remember`}
          {unconfirmedCount > 0 ? <Text type="warning"> · {unconfirmedCount} to confirm</Text> : null}
          {overLimitCount > 0 ? (
            <Text type="warning"> · {countText(overLimitCount, "instruction")} not applied</Text>
          ) : null}
        </Text>
        <label className="memory-history-toggle">
          <Switch size="small" checked={showHistory} onChange={setShowHistory} aria-label="Show history" />
          <span aria-hidden>Show history</span>
        </label>
      </Flex>

      {loadError ? (
        <TurnErrorNotice
          error={loadError}
          title="Your memory could not be loaded"
          onRetry={() => void load()}
          retryLabel="Retry loading your memory"
          alwaysOfferRetry
          style={{ marginBottom: 12 }}
        />
      ) : null}

      {facts === null && loading ? (
        <Flex justify="center" style={{ padding: 32 }}>
          <Spin aria-label="Loading your memory" />
        </Flex>
      ) : null}

      {held.length > 0 ? (
        <section aria-label="Check these" className="memory-held">
          <Text strong>Check these</Text>
          <Paragraph type="secondary" style={{ marginBottom: 8 }}>
            I picked these up, but they differ from what you told me. I won't use them unless you keep them.
          </Paragraph>
          <ul className="panel-list" aria-label="Facts to check">
            {held.map((fact) => (
              <FactRow key={fact.id} {...rowProps(fact)} />
            ))}
          </ul>
        </section>
      ) : null}

      {facts !== null && current.length === 0 ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={
            <div className="memory-empty">
              <Text strong>Nothing remembered yet</Text>
              <Paragraph type="secondary" style={{ marginBottom: 0 }}>
                I can remember things about you, like your preferences or what you're working on, and use them in
                later chats in this project. Ask me to remember something, or add it here.
              </Paragraph>
            </div>
          }
        />
      ) : null}

      {current.length > 0 ? (
        <ul className="panel-list" aria-label="What I remember">
          {current.map((fact) => (
            <FactRow key={fact.id} {...rowProps(fact)} />
          ))}
        </ul>
      ) : null}

      {organization.length > 0 ? (
        <section aria-label="From your organization" className="panel-section">
          <Text strong>From your organization</Text>
          <Paragraph type="secondary" style={{ marginBottom: 8 }}>
            Your organization, or an app it allowed, added these for everyone in this project. I use them too.
          </Paragraph>
          <ul className="panel-list" aria-label="From your organization">
            {organization.map((fact) => (
              <FactRow key={fact.id} {...rowProps(fact)} />
            ))}
          </ul>
        </section>
      ) : null}

      {showHistory && facts !== null ? (
        <section aria-label="History" className="memory-history">
          <Text strong>History</Text>
          <Paragraph type="secondary" style={{ marginBottom: 8 }}>
            Earlier versions that a newer fact replaced. I don't use these.
          </Paragraph>
          {history.length === 0 ? (
            <Text type="secondary">Nothing has been replaced yet.</Text>
          ) : (
            <ul className="panel-list" aria-label="Replaced facts">
              {history.map((fact) => (
                <FactRow key={fact.id} {...rowProps(fact)} />
              ))}
            </ul>
          )}
        </section>
      ) : null}
    </RailView>
  );
}
