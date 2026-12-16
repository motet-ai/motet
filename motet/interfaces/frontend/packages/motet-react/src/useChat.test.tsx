/**
 * Motet React - Chat Hook Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     What a chat component draws on its first render: the messages it was
 *     given, the reply a turn of the provider's runner is already streaming,
 *     and whether that turn is running. A hook without a provider says so.
 *     The session behind the hook (send, retry, stop, the stored
 *     conversation) is tested in ``@motet/client``.
 *     Run: npx tsx --test src/useChat.test.tsx
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { renderToStaticMarkup } from "react-dom/server";

import { ChatTurns } from "@motet/client";

import { MotetProvider, useMotet } from "./MotetProvider.tsx";
import { useChat } from "./useChat.ts";

function Chat({ conversationId }: { conversationId: string }) {
  const { messages, busy } = useChat({ conversationId, initialMessages: [{ role: "user", content: "Earlier" }] });
  return <ol data-busy={busy}>{messages.map((message, index) => <li key={index}>{message.role}: {message.content}</li>)}</ol>;
}

test("a chat draws the messages it was given", () => {
  const html = renderToStaticMarkup(<MotetProvider access={{ headers: {} }}><Chat conversationId="c1" /></MotetProvider>);
  assert.equal(html, '<ol data-busy="false"><li>user: Earlier</li></ol>');
});

test("a chat shows the reply its conversation is already streaming, and no other conversation's", () => {
  const turns = new ChatTurns({ access: { headers: {} } });
  turns.liveTurns.start("c1");
  turns.liveTurns.applyChunk("c1", { event: "token", data: { t: "Half a reply" } });
  const html = (id: string) => renderToStaticMarkup(
    <MotetProvider access={turns.access} turns={turns}><Chat conversationId={id} /></MotetProvider>,
  );
  assert.equal(html("c1"), '<ol data-busy="true"><li>user: Earlier</li><li>assistant: Half a reply</li></ol>');
  assert.equal(html("c2"), '<ol data-busy="false"><li>user: Earlier</li></ol>');
});

test("the provider hands its access and one turn runner to the tree", () => {
  const access = { headers: { Authorization: "Bearer t" } };
  let seen: ReturnType<typeof useMotet> | null = null;
  function Probe() {
    seen = useMotet();
    return null;
  }
  renderToStaticMarkup(<MotetProvider access={access}><Probe /></MotetProvider>);
  assert.equal(seen!.access, access);
  assert.equal(seen!.turns.access, access);
});

test("a hook with no provider above it says so", () => {
  assert.throws(() => renderToStaticMarkup(<Chat conversationId="c1" />), /MotetProvider/);
});
