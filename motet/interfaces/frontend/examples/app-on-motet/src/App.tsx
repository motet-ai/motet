/**
 * Motet sample app - the page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * The person's conversations with the chosen agent on the left, one of them
 * open on the right. The list is @motet/react's `useConversations` (the
 * rows, naming one after its first message, deleting one); Motet lists one
 * agent's conversations at a time, so the list follows the agent picker and
 * choosing another agent starts a new chat. The agents this person may talk
 * to are a call from @motet/client with the provider's access.
 */
import { useEffect, useState } from "react";

import { listAgents, type AgentListing } from "@motet/client";
import { useConversations, useMotet } from "@motet/react";

import { Chat } from "./Chat.tsx";

/** A conversation's id is the app's to choose; Motet makes the conversation on its first turn. */
const newConversationId = (): string => crypto.randomUUID();

export function App({ user, onSignOut }: { user: string; onSignOut: () => void }) {
  const { access } = useMotet();
  const [agents, setAgents] = useState<AgentListing[]>([]);
  const [agentId, setAgentId] = useState("");
  const { conversations, error: listProblem, reload, rename, remove } = useConversations({ agentId });
  // `stored` says the conversation was opened from the list, so the chat reads it from Motet first.
  const [open, setOpen] = useState(() => ({ id: newConversationId(), stored: false }));
  const [problem, setProblem] = useState("");
  const show = (error: unknown) => setProblem(error instanceof Error ? error.message : String(error));

  /**
   * After a turn: the list is read again, since Motet makes a conversation on its first turn, and a new
   * conversation is named after its first message.
   */
  const turnEnded = (firstMessage: string | null) => {
    reload()
      .then(() => (firstMessage ? rename(open.id, firstMessage.slice(0, 60)) : undefined))
      .catch(show);
  };

  useEffect(() => {
    listAgents(access)
      .then((found) => {
        const offered = found.filter((agent) => agent.selectable !== false);
        setAgents(offered);
        setAgentId((current) => current || offered[0]?.qualified_id || "");
      })
      .catch(show);
  }, [access]);

  return (
    <main>
      <nav>
        <header>
          <strong>{user}</strong>
          <button onClick={onSignOut} style={{ width: "auto" }}>Sign out</button>
        </header>
        <button onClick={() => setOpen({ id: newConversationId(), stored: false })}>+ New chat</button>
        {conversations.map((conversation) => (
          <button
            key={conversation.id}
            aria-current={conversation.id === open.id}
            onClick={() => setOpen({ id: conversation.id, stored: true })}
          >
            {conversation.title || "Untitled"}
          </button>
        ))}
      </nav>
      <section>
        <header>
          <label>
            Agent{" "}
            <select
              value={agentId}
              onChange={(event) => {
                setAgentId(event.target.value);
                setOpen({ id: newConversationId(), stored: false });
              }}
            >
              {agents.map((agent) => (
                <option key={agent.qualified_id} value={agent.qualified_id}>{agent.display_name || agent.qualified_id}</option>
              ))}
            </select>
          </label>
          {conversations.some((conversation) => conversation.id === open.id) && (
            <button
              onClick={() => {
                remove(open.id)
                  .then(() => setOpen({ id: newConversationId(), stored: false }))
                  .catch(show);
              }}
            >
              Delete this chat
            </button>
          )}
        </header>
        {problem && <p className="notice" role="alert">{problem}</p>}
        {listProblem !== null && (
          <p className="notice" role="alert">{listProblem instanceof Error ? listProblem.message : String(listProblem)}</p>
        )}
        {/* A key per conversation, so the composer's draft does not follow the person to another chat. */}
        <Chat key={open.id} conversationId={open.id} stored={open.stored} agentId={agentId} onTurnEnd={turnEnded} />
      </section>
    </main>
  );
}
