// Motet TypeScript SDK - error mapping tests.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  ApplyExecutionError, BundlePermissionRefused, BundleSecretMissing, CallCancelled, CallSuspended,
  CommandExecutionError, GatherExecutionError, HelperError, ProtocolError, RemoteError, errorFromException,
  exceptionForError, isControlError,
} from "../src/errors.ts";
import { errorReply } from "../src/wire.ts";

const reply = (name: Parameters<typeof errorReply>[1], details: Record<string, unknown> = {}, message = "m") =>
  errorReply(1, name, message, { details }).error;

test("a failed command is CommandExecutionError, or the gather and apply kinds by their details", () => {
  const plain = exceptionForError(reply("motet.bundle.CommandFailed", {
    error_type: "ValueError", message: "bad", command_type: "sales.quote", command_id: "c9", recoverable: true,
  }));
  assert.ok(plain instanceof CommandExecutionError && !(plain instanceof GatherExecutionError));
  assert.equal(plain.message, "bad");
  assert.equal(plain.error_type, "ValueError");
  assert.equal(plain.command_type, "sales.quote");
  assert.equal(plain.recoverable, true);
  const gathered = exceptionForError(reply("motet.bundle.CommandFailed", { partial_results: [1, null] }));
  assert.ok(gathered instanceof GatherExecutionError);
  assert.deepEqual(gathered.partial_results, [1, null]);
  const applied = exceptionForError(reply("motet.bundle.CommandFailed", { total_inputs: 3, failed: 3 }));
  assert.ok(applied instanceof ApplyExecutionError && applied.total_inputs === 3 && applied.failed === 3);
});

test("permission, helper, secret, suspension and protocol errors map to their classes", () => {
  const refused = exceptionForError(reply("motet.bundle.PermissionRefused", { bundle_id: "sales", area: "tools" }));
  assert.ok(refused instanceof BundlePermissionRefused && refused.bundle_id === "sales" && refused.area === "tools");
  const helper = exceptionForError(reply("motet.bundle.HelperError", { exception: "ValueError", message: "no key" }));
  assert.ok(helper instanceof HelperError && helper.exception === "ValueError" && helper.message === "no key");
  const secret = exceptionForError(reply("motet.bundle.HelperError", { exception: "BundleSecretMissing", bundle_id: "sales", name: "api_key" }));
  assert.ok(secret instanceof BundleSecretMissing && secret.secret === "api_key");
  const suspended = exceptionForError(reply("motet.bundle.Suspended"));
  assert.ok(suspended instanceof CallSuspended && isControlError(suspended));
  assert.ok(isControlError(exceptionForError(reply("motet.bundle.Cancelled"))));
  assert.ok(exceptionForError(reply("motet.bundle.Cancelled")) instanceof CallCancelled);
  const protocol = exceptionForError({ code: -32601, message: "method not found" }, "state.get");
  assert.ok(protocol instanceof ProtocolError && protocol.message === "state.get: method not found");
  assert.ok(!isControlError(new Error("x")));
});

test("what a function threw becomes CallFailed, and a remote error keeps its name", () => {
  const [name, message, details, traceback] = errorFromException(new TypeError("nope"));
  assert.equal(name, "motet.bundle.CallFailed");
  assert.equal(message, "TypeError: nope");
  assert.deepEqual(details, { exception: "TypeError", message: "nope" });
  assert.match(traceback, /TypeError: nope/);
  const zod = Object.assign(new Error("invalid"), { name: "ZodError" });
  assert.equal(errorFromException(zod)[2].exception, "ValidationError");
  const remote = new RemoteError("motet.bundle.PermissionRefused", "no", { area: "vault" });
  assert.deepEqual(errorFromException(remote).slice(0, 3), ["motet.bundle.PermissionRefused", "no", { area: "vault" }]);
  assert.deepEqual(errorFromException("text").slice(0, 3), ["motet.bundle.CallFailed", "text", { exception: "string", message: "text" }]);
});
