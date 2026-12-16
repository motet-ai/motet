// Motet TypeScript SDK - wire tests.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.

import assert from "node:assert/strict";
import { test } from "node:test";

import { FRAME } from "../src/interface.ts";
import {
  FrameError, FrameReader, decodeFrame, encodeFrame, errorName, errorReply, isNotification, isReply, isRequest,
  notification, request, resultReply,
} from "../src/wire.ts";

test("a message with bytes round-trips through a frame, the bytes as attachments", () => {
  const payload = new Uint8Array([0, 1, 2, 250, 255]);
  const frame = encodeFrame(request("artifacts.put", { call: "c1", data: payload, nested: [{ more: new Uint8Array([9]) }] }, 7));
  const jsonLength = frame.readUInt32BE(0);
  const blobLength = frame.readUInt32BE(4);
  assert.equal(blobLength, 6);
  const json = JSON.parse(frame.subarray(8, 8 + jsonLength).toString("utf8"));
  assert.deepEqual(json.params.data, { $bytes: [0, 5] });
  assert.deepEqual(json.params.nested[0].more, { $bytes: [5, 1] });
  const back = decodeFrame(frame.subarray(8, 8 + jsonLength), frame.subarray(8 + jsonLength));
  assert.deepEqual(back.params.data, payload);
  assert.deepEqual(back.params.nested[0].more, new Uint8Array([9]));
});

test("undefined members are left out, as Python has no undefined", () => {
  const frame = encodeFrame(notification("log", { call: "c1", level: undefined, text: "hi" }));
  const json = JSON.parse(frame.subarray(8, 8 + frame.readUInt32BE(0)).toString("utf8"));
  assert.deepEqual(json, { jsonrpc: "2.0", method: "log", params: { call: "c1", text: "hi" } });
});

test("the reader joins split chunks and returns every whole frame", () => {
  const a = encodeFrame(request("ping", {}, 1));
  const b = encodeFrame(resultReply(1, { ok: true }, { more: true }));
  const both = Buffer.concat([a, b]);
  const reader = new FrameReader();
  const seen = [];
  for (let i = 0; i < both.byteLength; i += 3) seen.push(...reader.push(both.subarray(i, i + 3)));
  assert.equal(seen.length, 2);
  assert.ok(isRequest(seen[0]) && isReply(seen[1]) && seen[1].more === true);
  assert.ok(isNotification(notification("cancel", { call: "c1" })));
});

test("a frame over the limit is refused, coming and going", () => {
  const header = Buffer.alloc(8);
  header.writeUInt32BE(FRAME.maxBytes, 0);
  assert.throws(() => new FrameReader().push(header), FrameError);
  assert.throws(() => encodeFrame({ data: new Uint8Array(FRAME.maxBytes) }), FrameError);
});

test("a marker outside the attachments and a frame that is not an object are refused", () => {
  const json = Buffer.from(JSON.stringify({ data: { $bytes: [0, 4] } }));
  assert.throws(() => decodeFrame(json, new Uint8Array(2)), /outside the frame's attachments/);
  assert.throws(() => decodeFrame(Buffer.from("[1]"), new Uint8Array()), /not a JSON object/);
  assert.throws(() => decodeFrame(Buffer.from("{"), new Uint8Array()), /not JSON/);
});

test("an error reply carries the named error beside its code, and the name reads back from either", () => {
  const reply = errorReply(3, "motet.bundle.PermissionRefused", "no", { details: { area: "tools" }, traceback: "tb" });
  assert.deepEqual(reply.error, {
    code: -32001, message: "no", data: { name: "motet.bundle.PermissionRefused", details: { area: "tools" }, traceback: "tb" },
  });
  assert.equal(errorName(reply.error), "motet.bundle.PermissionRefused");
  assert.equal(errorName({ code: -32011 }), "motet.bundle.Suspended");
  assert.equal(errorName({ code: -1 }), "motet.bundle.Protocol");
});
