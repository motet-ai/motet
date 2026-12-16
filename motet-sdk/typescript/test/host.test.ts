// Motet TypeScript SDK - host session tests against a hand-driven runtime side.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.

import assert from "node:assert/strict";
import { spawn, type ChildProcess } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import net from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";

import { INTERFACE } from "../src/interface.ts";
import * as wire from "../src/wire.ts";

const here = path.dirname(fileURLToPath(import.meta.url));
const dir = mkdtempSync(path.join(tmpdir(), "motet-ts-"));
const socketPath = path.join(dir, "s.sock");
let server: net.Server;
let child: ChildProcess;
let conn: net.Socket;
const inbox: wire.Message[] = [];
let wake: (() => void) | null = null;
let nextId = 1000;
const CONTEXT = { task_id: "t", command_id: "c", conversation_id: "v", tenant_id: "acme", principal_id: "p",
                  project_id: "default", bundle_id: "session" };

function next(match: (m: wire.Message) => boolean, ms = 5000): Promise<wire.Message> {
  return new Promise((resolve, reject) => {
    const deadline = setTimeout(() => reject(new Error("timed out waiting for a message")), ms);
    const look = () => {
      const i = inbox.findIndex(match);
      if (i >= 0) {
        clearTimeout(deadline);
        resolve(inbox.splice(i, 1)[0]);
      } else wake = look;
    };
    look();
  });
}

function send(message: wire.Message): void {
  conn.write(wire.encodeFrame(message));
}

function call(name: string, data: unknown, callId: string): number {
  const id = ++nextId;
  send(wire.request("call", { call: callId, kind: "command", name, data, context: CONTEXT }, id));
  return id;
}

before(async () => {
  let ready: wire.Message | undefined;
  const connected = new Promise<void>((resolve) => {
    server = net.createServer((sock) => {
      conn = sock;
      const reader = new wire.FrameReader();
      sock.on("data", (chunk) => {
        for (const m of reader.push(chunk)) {
          if (m.method === "ready") {
            ready = m;
            send(wire.resultReply(m.id, { accepted: true, protocol_version: 1, interface_version: 1 }));
            resolve();
          } else {
            inbox.push(m);
            wake?.();
          }
        }
      });
    }).listen(socketPath);
  });
  child = spawn(process.execPath, ["--disable-warning=ExperimentalWarning", path.join(here, "../src/host.ts"), "serve",
    "--socket", socketPath, "--bundle", path.join(here, "fixtures/session"), "--slots", "4"], { stdio: ["ignore", "ignore", "pipe"] });
  await connected;
  assert.equal(ready!.params.language, "typescript");
  assert.deepEqual(ready!.params.interface, { version: INTERFACE.version, sha256: INTERFACE.sha256 });
  assert.equal(ready!.params.sdk.name, "motet-sdk-typescript");
});

after(() => {
  child?.kill("SIGTERM");
  server?.close();
  rmSync(dir, { recursive: true, force: true });
});

test("a call is answered with what the body returned, its data validated", async () => {
  const id = call("session.plain", { x: 3 }, "call-plain");
  assert.deepEqual((await next((m) => m.id === id)).result, { data: { x: 3 } });
  const bad = call("session.plain", { x: "three" }, "call-bad");
  const reply = await next((m) => m.id === bad);
  assert.equal(reply.error.data.name, "motet.bundle.CallFailed");
  assert.equal(reply.error.data.details.exception, "ValidationError");
  const missing = call("session.nope", {}, "call-missing");
  assert.equal((await next((m) => m.id === missing)).error.data.name, "motet.bundle.NotFound");
});

test("a cancelled call gets no reply, even when its body catches the cancellation and returns", async () => {
  const id = call("session.waits", {}, "call-cancel");
  const upcall = await next((m) => m.method === "state.get" && m.params.call === "call-cancel");
  send(wire.notification("cancel", { call: "call-cancel", reason: "deadline" }));
  send(wire.resultReply(upcall.id, { value: null })); // late: the host has dropped it
  await assert.rejects(next((m) => m.id === id, 500), /timed out/);
  const after = call("session.plain", { x: 1 }, "call-after");
  assert.deepEqual((await next((m) => m.id === after)).result, { data: { x: 1 } });
});

test("a call whose upcall answered Suspended is answered Suspended even when the body caught it", async () => {
  const id = call("session.swallows", {}, "call-suspend");
  const upcall = await next((m) => m.method === "compose.do" && m.params.call === "call-suspend");
  assert.equal(upcall.params.suspend, true);
  assert.deepEqual(upcall.params.kwargs, {});
  send(wire.errorReply(upcall.id, "motet.bundle.Suspended", "suspended"));
  const reply = await next((m) => m.id === id);
  assert.equal(reply.error.data.name, "motet.bundle.Suspended");
});

test("describe and ping are served on the session", async () => {
  const id = ++nextId;
  send(wire.request("describe", {}, id));
  const described = (await next((m) => m.id === id)).result;
  assert.deepEqual(described.commands.map((c: { name: string }) => c.name), ["session.plain", "session.swallows", "session.waits"]);
  assert.equal(described.commands.find((c: { name: string }) => c.name === "session.swallows").resumable, true);
  const ping = ++nextId;
  send(wire.request("ping", {}, ping));
  assert.deepEqual((await next((m) => m.id === ping)).result, { pong: true });
});
