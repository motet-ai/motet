/**
 * Motet React - Approvals Hook Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     What a component draws on its first render: nothing waiting, under a
 *     provider, with an access of its own, and with no conversation. The
 *     watcher behind the hook (looking, deciding, following the resumed turn)
 *     is tested in ``@motet/client``.
 *     Run: npx tsx --test src/useApprovals.test.tsx
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { renderToStaticMarkup } from "react-dom/server";

import type { AccessSource } from "@motet/client";

import { MotetProvider } from "./MotetProvider.tsx";
import { useApprovals } from "./useApprovals.ts";

function Waiting({ conversationId, access }: { conversationId: string | null; access?: AccessSource }) {
  const { approvals, awaitedTasks } = useApprovals({ conversationId, access });
  return <p>{approvals.length} waiting, {awaitedTasks.length} awaited</p>;
}

test("nothing waits before the first look, under a provider or with an access of its own", () => {
  const empty = "<p>0 waiting, 0 awaited</p>";
  assert.equal(renderToStaticMarkup(<MotetProvider access={{ headers: {} }}><Waiting conversationId="c1" /></MotetProvider>), empty);
  assert.equal(renderToStaticMarkup(<Waiting conversationId="c1" access={{ headers: {} }} />), empty);
  assert.equal(renderToStaticMarkup(<Waiting conversationId={null} />), empty);
});
