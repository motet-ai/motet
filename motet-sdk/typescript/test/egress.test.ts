// Motet TypeScript SDK - egress forwarder tests.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.

import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import net from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";

import { ENV_EGRESS_PORT, ENV_EGRESS_SOCKET, EgressForwarder, proxyInUse, startFromEnvironment } from "../src/egress.ts";

test("a loopback connection is copied both ways to the runtime's egress socket", async () => {
  const dir = mkdtempSync(path.join(tmpdir(), "motet-egress-"));
  const unixPath = path.join(dir, "egress.sock");
  const seen: string[] = [];
  const proxy = net.createServer((sock) => {
    sock.on("data", (chunk) => {
      seen.push(chunk.toString());
      sock.end("HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok");
    });
  });
  await new Promise<void>((resolve) => proxy.listen(unixPath, resolve));
  const forwarder = await new EgressForwarder(unixPath, 0).start();
  try {
    assert.ok(forwarder.port > 0);
    const reply = await new Promise<string>((resolve, reject) => {
      const conn = net.createConnection(forwarder.port, "127.0.0.1", () => conn.write("CONNECT api.example.com:443 HTTP/1.1\r\n\r\n"));
      let text = "";
      conn.on("data", (c) => (text += c.toString()));
      conn.on("end", () => resolve(text));
      conn.on("error", reject);
    });
    assert.match(reply, /200 OK[\s\S]*ok$/);
    assert.equal(seen[0], "CONNECT api.example.com:443 HTTP/1.1\r\n\r\n");
  } finally {
    forwarder.close();
    proxy.close();
    rmSync(dir, { recursive: true, force: true });
  }
});

test("the forwarder starts only when the runtime names an egress socket, and the proxy is used only with NODE_USE_ENV_PROXY=1", async () => {
  assert.equal(await startFromEnvironment({}), null);
  const started = await startFromEnvironment({ [ENV_EGRESS_SOCKET]: "/nonexistent/egress.sock", [ENV_EGRESS_PORT]: "0" });
  assert.ok(started && started.port > 0);
  started!.close();
  assert.equal(proxyInUse({ NODE_USE_ENV_PROXY: "1" }), true);
  assert.equal(proxyInUse({}), false);
});
