/**
 * Motet sample app - one conversation
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * `useChat` gives the messages (the last one is the reply while it streams),
 * whether a turn is running, and send, retry and stop. The component draws
 * them with plain elements. Two things a reply can carry besides text are
 * drawn here: a failure (`turnErrorOf`) and an account the turn needs from
 * the person (`meta.auth_required`).
 */
import { useState } from "react";

import { openPopupWindow, retryAfterHint, signInThroughPopup, turnErrorOf, type ChatMessage } from "@motet/client";
import { useChat, useMotet } from "@motet/react";

type Props = {
  conversationId: string;
  /** The conversation is one Motet already holds: read it before showing the chat. */
  stored: boolean;
  agentId: string;
  /** Called when a turn ends, with the message that started the conversation when it was its first. */
  onTurnEnd: (firstMessage: string | null) => void;
};

export function Chat({ conversationId, stored, agentId, onTurnEnd }: Props) {
  const [draft, setDraft] = useState("");
  const { messages, busy, send, retry, stop, loadError } = useChat({ conversationId, agentId, resume: stored });

  const submit = () => {
    const text = draft.trim();
    if (!text || busy) return;
    setDraft("");
    const first = messages.length === 0;
    void send(text).then(() => onTurnEnd(first ? text : null));
  };

  return (
    <>
      {loadError ? <p className="notice" role="alert">This chat could not be read. Reload to try again.</p> : null}
      {messages.length === 0 && <p>Ask the agent something.</p>}
      {messages.map((message, index) => {
        const last = index === messages.length - 1;
        if (message.role === "user") return <p key={index} className="user">{message.content}</p>;
        const error = last && busy ? null : turnErrorOf(message);
        return (
          <div key={index}>
            <p className="assistant">{message.content || (last && busy ? "…" : "")}</p>
            {message.meta?.auth_required && last && !busy
              ? <AccountNeeded conversationId={conversationId} need={message.meta.auth_required} onDone={() => void retry().then(() => onTurnEnd(null))} />
              : null}
            {error && (
              <p className="notice" role="alert">
                {error.message} {retryAfterHint(error)}{" "}
                {error.retryable && last && <button onClick={() => void retry().then(() => onTurnEnd(null))}>Try again</button>}
              </p>
            )}
          </div>
        );
      })}
      <form onSubmit={(event) => { event.preventDefault(); submit(); }}>
        <input value={draft} onChange={(event) => setDraft(event.target.value)} placeholder="Message" aria-label="Message" />
        {busy ? <button type="button" onClick={stop}>Stop</button> : <button type="submit">Send</button>}
      </form>
    </>
  );
}

type AuthRequired = NonNullable<ChatMessage["meta"]>["auth_required"];

/** A tool needs the person's own account at a service: say so, and start the sign-in in a popup. */
function AccountNeeded({ conversationId, need, onDone }: { conversationId: string; need: AuthRequired; onDone: () => void }) {
  const { access } = useMotet();
  const [state, setState] = useState<"ask" | "opened" | "blocked" | "failed">("ask");
  const connect = () => {
    const popup = openPopupWindow("motet_sign_in");   // inside the click, before any await, or the browser blocks it
    if (!popup) return setState("blocked");
    signInThroughPopup(access, popup, need.authorization_endpoint, { conversation_id: conversationId })
      .then(() => setState("opened"))
      .catch(() => { popup.close(); setState("failed"); });
  };
  return (
    <div className="notice">
      <p>{need.message || "This needs one of your accounts."}</p>
      {state === "blocked" && <p>Your browser blocked the sign-in window. Allow popups for this page and try again.</p>}
      {state === "failed" && <p>The sign-in could not be started. Try again.</p>}
      {need.authorization_endpoint && state !== "opened" && <button onClick={connect}>Connect</button>}
      {state === "opened" && <button onClick={onDone}>I have signed in: send my message again</button>}
    </div>
  );
}
