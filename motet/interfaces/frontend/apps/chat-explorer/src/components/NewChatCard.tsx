/**
 * Motet - Chat Explorer - New chat card
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-22
 *
 * Description:
 *     The thread card the agent's offer of a new chat draws (a
 *     ``conversation_offer`` frame, or the stored turn's tool row): the new
 *     chat's title, the whole brief it starts from, and one button. The
 *     click creates the chat; until then nothing exists.
 *
 *     - ``discuss``: the brief as written, and "Open new chat".
 *     - ``do``: the brief in an editable box, and "Start", which sends it
 *       there as the person's message.
 *     - Once used, the card is a link to the chat it made, or says that
 *       chat has been deleted.
 *
 * Dependencies:
 *     - Ant Design: Button, Input, Typography
 *     - @motet/client: ConversationOffer, ConversationStartedChat
 *
 * Usage:
 *     <NewChatCard offer={offer} darkMode={darkMode} made={made}
 *       onStart={(offer, brief) => startNewChat(originalId, offer, brief)} onOpen={openChat} />
 *
 * Notes:
 *     - A refusal (the original was deleted) is shown in the card.
 */
import { useState } from "react";
import { Button, Input, Typography } from "antd";
import type { ConversationOffer, ConversationStartedChat } from "@motet/client";

const { Text } = Typography;

/** A brief the person may edit is held to what the agent may write. */
const MAX_BRIEF_CHARS = 8000;

export interface NewChatCardProps {
  offer: ConversationOffer;
  darkMode: boolean;
  /** The chat this card already created, or null. */
  made?: ConversationStartedChat | null;
  onStart: (offer: ConversationOffer, brief: string) => Promise<void>;
  onOpen: (conversationId: string, title: string) => void;
}

export function NewChatCard({ offer, darkMode, made = null, onStart, onOpen }: NewChatCardProps) {
  const [brief, setBrief] = useState(offer.brief);
  const [busy, setBusy] = useState(false);
  const [failure, setFailure] = useState("");
  const runs = offer.mode === "do";

  const start = async () => {
    setBusy(true);
    setFailure("");
    try {
      await onStart(offer, brief.trim());
    } catch (error) {
      setFailure(error instanceof Error ? error.message : String(error));
    } finally {
      setBusy(false);
    }
  };

  const frame = {
    padding: "12px", margin: "8px 0", borderRadius: "8px",
    background: darkMode ? "#111b26" : "#e6f4ff", border: `1px solid ${darkMode ? "#15325b" : "#91caff"}`,
  };
  const ink = darkMode ? "#91caff" : "#0958d9";

  if (made) {
    return (
      <div role="status" className="new-chat-card" style={frame}>
        {made.exists === false ? (
          <Text type="secondary">The new chat “{offer.title}” has been deleted.</Text>
        ) : (
          <>
            <Text type="secondary">{runs ? "Started in a new chat: " : "Opened in a new chat: "}</Text>
            <Button type="link" size="small" style={{ padding: 0, height: "auto", whiteSpace: "normal" }}
              onClick={() => onOpen(made.conversation_id, offer.title)}>
              {offer.title}
            </Button>
          </>
        )}
      </div>
    );
  }

  return (
    <div className="new-chat-card" style={frame}>
      <div style={{ color: ink, fontWeight: "bold", marginBottom: 4 }}>
        {runs ? "Start this in a new chat: " : "Discuss this in a new chat: "}{offer.title}
      </div>
      <Text type="secondary" style={{ display: "block", marginBottom: 6, fontSize: 12 }}>
        {runs
          ? "Read what will be sent there as your message. You can change it."
          : "The new chat starts from these notes. Nothing runs until you write there."}
      </Text>
      {runs ? (
        <Input.TextArea aria-label="Brief" value={brief} maxLength={MAX_BRIEF_CHARS} disabled={busy}
          autoSize={{ minRows: 4, maxRows: 14 }} onChange={(event) => setBrief(event.target.value)} />
      ) : (
        <div className="new-chat-card-brief" style={{
          whiteSpace: "pre-wrap", overflowWrap: "anywhere", maxHeight: 220, overflowY: "auto", fontSize: 13,
          padding: "8px 10px", borderRadius: 6, background: darkMode ? "#141414" : "#ffffff",
        }}>
          {offer.brief}
        </div>
      )}
      <div style={{ marginTop: 8 }}>
        <Button type="primary" size="small" loading={busy} disabled={runs && !brief.trim()} onClick={() => void start()}>
          {runs ? "Start" : "Open new chat"}
        </Button>
      </div>
      {failure ? <div style={{ marginTop: 8 }}><Text type="danger">{failure}</Text></div> : null}
    </div>
  );
}
