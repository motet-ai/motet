/**
 * Motet - Chat Explorer - Approval notice
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-30
 *
 * Description:
 *     A card above the composer while one of the person's turns in this
 *     conversation waits for approval: which tools wait, that approvers see
 *     the call's details, and, once an approver decides, what happened. A
 *     command on the person's own device waits for them: the card shows the
 *     command, the folder, why it asks (and, to run outside the sandbox, the
 *     agent's reason), and their choices: run it once, always allow its
 *     pattern on that device (when that would stop the prompt), or refuse
 *     it. A tool that asks the person before each call (scheduling a task)
 *     waits for them the same way: the card shows the tool and the arguments
 *     the agent gave, and they approve or refuse it. After a decision the chat reloads when the resumed turn's rows are
 *     written, so its reply appears.
 *
 * Dependencies:
 *     - Ant Design: Alert, Button, Space, Typography
 *     - ../api/approvals: the person's own requests, the card's wording, the decision and its timing
 *     - @motet/ui-common: useRecordsChanged (the shell's records feed)
 *
 * Usage:
 *     <ApprovalNotice headers={memoryHeaders} conversationId={conversationId} turnKey={messages.length}
 *       onResumed={reloadHistory} />
 *
 * Notes:
 *     - It looks after each turn (``turnKey`` changes) and whenever the
 *       records feed says the organization's approvals changed: a request
 *       reaches the approvals record a few seconds after its turn ends (the
 *       platform ingests it), and a decision or an expiry at once. While one
 *       waits it also looks once a minute. A decided request names the task
 *       its turn resumed under; a runs change naming it reloads the chat,
 *       and a few reloads over the next three minutes catch a parent turn a
 *       sub-agent's decision resumes after it.
 *     - Without the feed (connecting, or lost) it looks every 10 seconds
 *       while a request waits, a few times right after a turn
 *       (``SETTLE_MS``), and reloads the chat on a timer after a decision.
 */
import { useEffect, useRef, useState } from "react";
import { Alert, Button, Space, Typography } from "antd";
import { useRecordsChanged } from "@motet/ui-common";
import {
  approvalDetail, callsOf, commandsOf, decideApproval, decidedSince, myApprovals, resumedTasks, youDecide,
  type ApprovalView, type WaitingCall, type WaitingCommand,
} from "@motet/client";
import { approvalLine, nextLookMs, reloadsAfterDecision } from "../api/approvals";

export interface ApprovalNoticeProps {
  headers: Record<string, string>;
  conversationId: string | null | undefined;
  /** Changes when a turn ends: look again. */
  turnKey: number;
  /** Reload the conversation, so a resumed turn's reply appears. */
  onResumed: () => void;
}

/** The person's decision on what waits for them: a command on their device (what it runs, why it asks) or a tool's
 * call (its arguments), and the choices. */
function CommandDecision({ headers, approval, onDecided }: {
  headers: Record<string, string>;
  approval: ApprovalView;
  onDecided: (decided: ApprovalView) => void;
}) {
  const [commands, setCommands] = useState<WaitingCommand[] | null>(null);
  const [calls, setCalls] = useState<WaitingCall[]>([]);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    approvalDetail({ headers }, approval.approval_id)
      .then((detail) => {
        if (cancelled) return;
        setCommands(commandsOf(detail));
        setCalls(callsOf(detail));
      })
      .catch(() => { if (!cancelled) setFailure("The command could not be loaded; try again in a moment."); });
    return () => { cancelled = true; };
  }, [headers, approval.approval_id]);

  const decide = async (decision: "approve" | "reject", remember = false) => {
    setBusy(true);
    setFailure(null);
    try {
      onDecided(await decideApproval({ headers }, approval.approval_id, decision, { remember }));
    } catch {
      setFailure("Your decision did not go through; try again.");
    } finally {
      setBusy(false);
    }
  };

  const suggested = (commands || []).flatMap((c) => c.suggested);
  return (
    <div style={{ marginTop: 6 }}>
      {(commands || []).map((c, index) => (
        <div key={index} style={{ marginBottom: 6 }}>
          <Typography.Text code copyable style={{ whiteSpace: "pre-wrap", wordBreak: "break-all" }}>{c.command}</Typography.Text>
          {c.cwd ? <Typography.Text type="secondary"> in {c.cwd}</Typography.Text> : null}
          {c.escalate ? (
            <div><Typography.Text type="warning">Runs outside your device's sandbox{c.reason ? `: ${c.reason}` : ""}</Typography.Text></div>
          ) : null}
          {c.asks.filter((why) => !c.escalate || !why.includes("outside")).map((why) => (
            <div key={why}><Typography.Text type="secondary">Asks because {why}.</Typography.Text></div>
          ))}
        </div>
      ))}
      {calls.map((c, index) => (
        <div key={`call-${index}`} style={{ marginBottom: 6 }}>
          <Typography.Text strong>{c.tool}</Typography.Text>
          {c.fields.map(([name, text]) => (
            <div key={name}>
              <Typography.Text type="secondary">{name}: </Typography.Text>
              <Typography.Text style={{ whiteSpace: "pre-wrap", wordBreak: "break-word" }}>{text}</Typography.Text>
            </div>
          ))}
        </div>
      ))}
      {failure ? <Typography.Text type="danger">{failure}</Typography.Text> : null}
      <Space wrap style={{ marginTop: 4 }}>
        <Button type="primary" size="small" loading={busy} disabled={!commands} onClick={() => void decide("approve")}>
          {(commands || []).length > 0 ? "Run once" : "Approve"}
        </Button>
        {suggested.length > 0 ? (
          <Button size="small" disabled={busy || !commands} onClick={() => void decide("approve", true)}
            title={`From now on, run ${suggested.join(", ")} on this device without asking`}>
            Always allow {suggested.join(", ")}
          </Button>
        ) : null}
        <Button danger size="small" disabled={busy || !commands} onClick={() => void decide("reject")}>
          Refuse
        </Button>
      </Space>
    </div>
  );
}

export function ApprovalNotice({ headers, conversationId, turnKey, onResumed }: ApprovalNoticeProps) {
  const [items, setItems] = useState<ApprovalView[]>([]);
  const [lookKey, setLookKey] = useState(0);
  const itemsRef = useRef<ApprovalView[]>([]);
  const headersRef = useRef(headers);
  headersRef.current = headers;
  const onResumedRef = useRef(onResumed);
  onResumedRef.current = onResumed;
  // Timed reloads after a decision: they outlive the look that scheduled them, not the conversation.
  const reloads = useRef<ReturnType<typeof setTimeout>[]>([]);

  const { live } = useRecordsChanged(["approvals"], () => setLookKey((k) => k + 1), {
    enabled: Boolean(conversationId),
  });
  const liveRef = useRef(live);
  liveRef.current = live;
  // The resumed turn's rows reach the record: its reply is in the conversation.
  const resumed = resumedTasks(items);
  useRecordsChanged(["runs"], () => onResumedRef.current(), { taskId: resumed, enabled: resumed.length > 0 });

  useEffect(() => {
    setItems([]);
    itemsRef.current = [];
    return () => {
      for (const r of reloads.current) clearTimeout(r);
      reloads.current = [];
    };
  }, [conversationId]);

  useEffect(() => {
    if (!conversationId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let settle = 0;
    const lookAgain = (ms: number | null) => {
      if (ms !== null && !cancelled) timer = setTimeout(() => void look(), ms);
    };
    const look = async () => {
      try {
        const { approvals } = await myApprovals({ headers: headersRef.current }, conversationId);
        if (cancelled) return;
        const recent = approvals.filter((a) => a.status === "pending" || itemsRef.current.some((p) => p.approval_id === a.approval_id));
        if (decidedSince(itemsRef.current, recent).length > 0) {
          for (const ms of reloadsAfterDecision(liveRef.current)) {
            reloads.current.push(setTimeout(() => onResumedRef.current(), ms));
          }
        }
        itemsRef.current = recent;
        setItems(recent);
        const wait = nextLookMs(recent, settle, liveRef.current);
        if (wait !== null && recent.length === 0) settle += 1;
        lookAgain(wait);
      } catch {
        // The card is a convenience; the reply still lands in the conversation.
        // Keep looking only while a request waits (no settle looks after a failure).
        const waiting = itemsRef.current.filter((a) => a.status === "pending");
        lookAgain(nextLookMs(waiting, Number.POSITIVE_INFINITY, liveRef.current));
      }
    };
    void look();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
    // ``live`` is read through its ref: a reconnect sends a resync, which already brings a look.
  }, [conversationId, turnKey, lookKey]);

  if (items.length === 0) return null;
  return (
    <div aria-live="polite" style={{ margin: "0 auto 8px", maxWidth: 820, width: "100%" }}>
      {items.map((a) => (
        <Alert
          key={a.approval_id}
          type={a.status === "pending" ? "info" : a.status === "approved" ? "success" : "warning"}
          showIcon
          title={approvalLine(a)}
          description={youDecide(a) ? (
            <CommandDecision headers={headers} approval={a} onDecided={() => setLookKey((k) => k + 1)} />
          ) : undefined}
          style={{ marginBottom: 6 }}
        />
      ))}
    </div>
  );
}
