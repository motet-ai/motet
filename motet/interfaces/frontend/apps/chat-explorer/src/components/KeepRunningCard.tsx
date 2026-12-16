/**
 * Motet - Chat Explorer - Keep running card
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The thread card the agent's ask draws (a ``keep_awake_offer``
 *     frame): a job it started pauses when the organization goes quiet,
 *     and only the person can keep the workspace running instead.
 *
 *     - The question as its heading ("This job pauses when you're away.
 *       Keep this workspace running?"), then one line naming the workspace
 *       and what runs in it.
 *     - One button per choice, each held to the organization's cap
 *       (``keepRunningChoices``): 1 hour, 4 hours, 8 hours, Until it
 *       finishes; then the one line on cost.
 *     - A click keeps it running as the person (POST
 *       /api/v1/workspaces/conversations/{id}/keep-awake); the card then
 *       reads "Kept running until 4:30 PM" and points at the Workspace
 *       view, where Stop is. A refusal (nothing runs any more, the
 *       organization turned it off) is shown in the card.
 *
 * Dependencies:
 *     - Ant Design: Button, Typography
 *     - @motet/client: keepRunning, KeepAwakeOffer
 *     - ../api/workspaces: keepRunningChoices, keptRunningText
 *     - ./LockboxCard: CARD_BUTTONS, CARD_BUTTON (the thread cards' button row)
 *
 * Usage:
 *     <KeepRunningCard offer={offer} darkMode={darkMode} getHeaders={() => buildHeaders(auth)} />
 *
 * Notes:
 *     - Times are the browser's local time.
 *     - The card is live-only: a reload shows the Workspace view's Keep
 *       running instead.
 */
import { useState } from "react";
import { Button, Typography } from "antd";
import { keepRunning, type KeepAwakeOffer } from "@motet/client";
import { keepRunningChoices, keptRunningText } from "../api/workspaces";
import { CARD_BUTTON, CARD_BUTTONS } from "./LockboxCard";

const { Text } = Typography;

export interface KeepRunningCardProps {
  offer: KeepAwakeOffer;
  darkMode: boolean;
  getHeaders: () => Record<string, string>;
  /** For tests: a time it is kept running until, as after a click. */
  keptUntil?: number | null;
  /** For tests: the time "today" is judged against. */
  now?: Date;
}

const errorText = (error: unknown) => (error instanceof Error ? error.message : String(error));

export function KeepRunningCard({ offer, darkMode, getHeaders, keptUntil = null, now }: KeepRunningCardProps) {
  const [until, setUntil] = useState<number | null>(keptUntil);
  const [busy, setBusy] = useState<string | null>(null);
  const [failure, setFailure] = useState("");

  const keep = async (choice: string) => {
    setBusy(choice);
    setFailure("");
    try {
      const kept = await keepRunning({ headers: getHeaders() }, offer.conversation_id, offer, choice);
      setUntil(kept.ends_at);
    } catch (error) {
      setFailure(errorText(error));
    } finally {
      setBusy(null);
    }
  };

  if (until) {
    return (
      <div role="status" className="keep-running-card" style={{
        padding: "12px", margin: "8px 0", borderRadius: "8px",
        background: darkMode ? "#162312" : "#f6ffed", border: `1px solid ${darkMode ? "#49aa19" : "#b7eb8f"}`,
      }}>
        <span style={{ color: darkMode ? "#95de64" : "#389e0d", fontWeight: "bold" }}>{keptRunningText(until, now)}</span>
        <Text type="secondary" style={{ display: "block", marginTop: 2 }}>
          Stop it any time in the Workspace view.
        </Text>
      </div>
    );
  }

  const ink = darkMode ? "#91caff" : "#0958d9";
  const what = offer.running.length > 0 ? `${offer.workspace}: ${offer.running.join(", ")} running` : offer.workspace;
  return (
    <div className="keep-running-card" style={{
      padding: "12px", margin: "8px 0", borderRadius: "8px",
      background: darkMode ? "#111b26" : "#e6f4ff", border: `1px solid ${darkMode ? "#15325b" : "#91caff"}`,
    }}>
      <div style={{ color: ink, fontWeight: "bold", marginBottom: 4 }}>{offer.message}</div>
      <Text type="secondary" style={{ display: "block", marginBottom: 8 }}>{what}</Text>
      <div style={CARD_BUTTONS}>
        {keepRunningChoices(offer).map(({ choice, label }) => (
          <Button key={choice} size="small" style={CARD_BUTTON} loading={busy === choice}
            disabled={busy !== null && busy !== choice} onClick={() => void keep(choice)}>
            {label}
          </Button>
        ))}
      </div>
      <Text type="secondary" style={{ display: "block", marginTop: 8, fontSize: 12 }}>{offer.cost_note}</Text>
      {failure ? <div style={{ marginTop: 8 }}><Text type="danger">{failure}</Text></div> : null}
    </div>
  );
}
