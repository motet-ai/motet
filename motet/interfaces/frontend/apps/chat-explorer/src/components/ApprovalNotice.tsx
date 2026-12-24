/**
 * Motet - Chat Explorer - Approval notice
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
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
 *     the agent gave, and they approve or refuse it. A tool that describes its
 *     calls leads with that description (what it runs, when and how often),
 *     with the arguments under "Details". An ask of another of the person's conversations names that
 *     conversation by title above the whole message it would send. After a decision the chat shows the resumed turn as it runs,
 *     continuing the reply it paused in; when it cannot (a sub-agent's request, a stream that cannot be read) the
 *     chat reloads when the resumed turn's rows are written, so its reply appears. The decided request's line
 *     ("Approved: the agent is continuing") stays while that turn runs and goes when it has ended.
 *
 * Dependencies:
 *     - Ant Design: Alert, Button, Space, Typography
 *     - @motet/react: useApprovals (the requests, the decision, following the resumed turn)
 *     - @motet/client: approvalLine, the card's sentence
 *     - @motet/ui-common: useRecordsChanged (the shell's records feed), CallSummaryView
 *
 * Usage:
 *     <ApprovalNotice headers={memoryHeaders} conversationId={conversationId} turnKey={messages.length}
 *       onFollow={followResumedTurn} onResumed={reloadHistory} />
 *
 * Notes:
 *     - ``useApprovals`` keeps the requests (``ApprovalWatcher`` in
 *       @motet/client says when it looks and what it does after a decision);
 *       this component draws them. The records feed calls ``refresh`` on an
 *       ``approvals`` change, and a ``runs`` change of an awaited task reloads
 *       the chat
 */
import { useRef } from "react";
import { Alert, Button, Space, Typography } from "antd";
import { CallSummaryView, LabelledLine, useRecordsChanged } from "@motet/ui-common";
import { approvalLine, type ApprovalDecision, type WaitingCall } from "@motet/client";
import { useApprovals } from "@motet/react";
import { shortTitle } from "../api/mentions.ts";

export interface ApprovalNoticeProps {
  headers: Record<string, string>;
  conversationId: string | null | undefined;
  /** Changes when a turn ends: look again. */
  turnKey: number;
  /** Reload the conversation, so a resumed turn's reply appears. */
  onResumed: () => void;
  /** Show a resumed turn (its task) as it runs; resolves false when it cannot, and the card reloads instead. */
  onFollow?: (taskId: string) => Promise<boolean>;
  /** The chat list, to name a request raised in another chat (one this chat asked, or a sub-agent's). */
  chats?: ReadonlyArray<{ key?: unknown; label?: unknown }>;
  onOpenChat?: (conversationId: string, title?: string) => void;
}

/** One waiting call: its words with the tool and arguments under "Details"; an ask says which chat it asks. */
function WaitingCallView({ call }: { call: WaitingCall }) {
  const fields = call.fields.map(([name, text]) => <LabelledLine key={name} name={name} text={text} />);
  return (
    <div style={{ marginBottom: 6 }}>
      {call.summary ? (
        <CallSummaryView summary={call.summary}>
          <div style={{ maxHeight: 240, overflow: "auto" }}>
            <LabelledLine name="tool" text={call.tool} />
            {fields}
          </div>
        </CallSummaryView>
      ) : (
        <>
          <Typography.Text strong>
            {call.askTitle !== undefined ? `Ask the agent of “${call.askTitle || "Untitled chat"}”` : call.tool}
          </Typography.Text>
          {fields}
        </>
      )}
    </div>
  );
}

/** The person's decision on what waits for them: a command on their device (what it runs, why it asks) or a tool's
 * call (its arguments), and the choices. */
function CommandDecision({ decision, onDecide }: {
  decision: ApprovalDecision;
  onDecide: (decision: "approve" | "reject", remember?: boolean) => void;
}) {
  const { commands, calls, loaded, deciding, error } = decision;
  const suggested = commands.flatMap((c) => c.suggested);
  return (
    <div style={{ marginTop: 6 }}>
      {commands.map((c, index) => (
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
        <WaitingCallView key={`call-${index}`} call={c} />
      ))}
      {error ? <Typography.Text type="danger">{error}</Typography.Text> : null}
      <Space wrap style={{ marginTop: 4 }}>
        <Button type="primary" size="small" loading={deciding} disabled={!loaded} onClick={() => onDecide("approve")}>
          {commands.length > 0 ? "Run once" : "Approve"}
        </Button>
        {suggested.length > 0 ? (
          <Button size="small" disabled={deciding || !loaded} onClick={() => onDecide("approve", true)}
            title={`From now on, run ${suggested.join(", ")} on this device without asking`}>
            Always allow {suggested.join(", ")}
          </Button>
        ) : null}
        <Button danger size="small" disabled={deciding || !loaded} onClick={() => onDecide("reject")}>
          Refuse
        </Button>
      </Space>
    </div>
  );
}

export function ApprovalNotice({
  headers, conversationId, turnKey, onResumed, onFollow, chats, onOpenChat,
}: ApprovalNoticeProps) {
  // The feed and the hook need each other: the feed says to look, the hook is told the feed is live.
  const refreshRef = useRef<() => void>(() => {});
  const { live } = useRecordsChanged(["approvals"], () => refreshRef.current(), {
    enabled: Boolean(conversationId),
  });
  const { approvals, awaitedTasks, decide, refresh } = useApprovals({
    access: () => ({ headers }),
    conversationId,
    turnKey,
    live,
    follow: onFollow,
    reload: onResumed,
  });
  refreshRef.current = refresh;
  // The resumed turn's rows reach the record: its reply is in the conversation (for a turn not followed).
  useRecordsChanged(["runs"], () => onResumed(), { taskId: awaitedTasks, enabled: awaitedTasks.length > 0 });

  // The chat a request was raised in, when it is not the one shown.
  const raisedIn = (raisedId: string) => {
    if (!onOpenChat || !raisedId || raisedId === conversationId) return null;
    const label = chats?.find((row) => row.key === raisedId)?.label;
    const title = typeof label === "string" ? label.trim() : "";
    return (
      <Button type="link" size="small" style={{ padding: 0 }}
        onClick={() => onOpenChat(raisedId, title || undefined)}>
        In “{title ? shortTitle(title) : "another chat"}”
      </Button>
    );
  };

  if (approvals.length === 0) return null;
  return (
    <div aria-live="polite" style={{ margin: "0 auto 8px", maxWidth: 820, width: "100%" }}>
      {approvals.map(({ approval: a, decision }) => (
        <Alert
          key={a.approval_id}
          type={a.status === "pending" ? "info" : a.status === "approved" ? "success" : "warning"}
          showIcon
          title={approvalLine(a)}
          description={decision ? (
            <>
              {raisedIn(a.conversation_id)}
              <CommandDecision decision={decision}
                onDecide={(choice, remember) => void decide(a.approval_id, choice, { remember })} />
            </>
          ) : raisedIn(a.conversation_id) ?? undefined}
          style={{ marginBottom: 6 }}
        />
      ))}
    </div>
  );
}
