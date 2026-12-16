// Motet TypeScript SDK spike - named errors.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// One class per named error of the interface, and the mapping both ways:
// an error reply to an upcall becomes the exception the bundle's code sees,
// and an exception the bundle's function threw becomes the call's error reply.
// Mirrors motet_sdk/process/errors.py.

import type { ErrorName } from "./wire.ts";

export class RemoteError extends Error {
  readonly errorName: ErrorName;
  readonly details: Record<string, unknown>;
  readonly remoteTraceback: string;

  constructor(name: ErrorName, message: string, details: Record<string, unknown> = {}, traceback = "") {
    super(message);
    this.errorName = name;
    this.details = details;
    this.remoteTraceback = traceback;
  }
}

export class ProtocolError extends RemoteError {}
export class BundlePermissionRefused extends RemoteError {}
export class CallCancelled extends RemoteError {}
export class CallTimeout extends RemoteError {}
export class ProcessGone extends RemoteError {}
export class HelperError extends RemoteError {}
export class CommandExecutionError extends RemoteError {}

/**
 * The runtime suspended a resumable wait: the slice ends and the body re-enters later.
 * JavaScript has no BaseException, so a body's `catch` can swallow this; rethrow it
 * when `isControlError(e)`. The host also ends a call whose body swallowed it.
 */
export class CallSuspended extends RemoteError {
  constructor() {
    super("motet.bundle.Suspended", "the body suspended");
  }
}

/** True for the errors a body must not swallow: a suspension or a cancellation. */
export function isControlError(e: unknown): boolean {
  return e instanceof CallSuspended || e instanceof CallCancelled;
}

const CLASSES: Partial<Record<ErrorName, new (n: ErrorName, m: string, d?: Record<string, unknown>, t?: string) => RemoteError>> = {
  "motet.bundle.Protocol": ProtocolError,
  "motet.bundle.PermissionRefused": BundlePermissionRefused,
  "motet.bundle.Cancelled": CallCancelled,
  "motet.bundle.Timeout": CallTimeout,
  "motet.bundle.ProcessGone": ProcessGone,
  "motet.bundle.HelperError": HelperError,
  "motet.bundle.CommandFailed": CommandExecutionError,
};

export function exceptionForError(name: ErrorName, error: any): Error {
  if (name === "motet.bundle.Suspended") return new CallSuspended();
  const data = (error && error.data) || {};
  const Cls = CLASSES[name] ?? RemoteError;
  return new Cls(name, String(error?.message ?? name), data.details ?? {}, data.traceback ?? "");
}

/** [name, message, details, traceback] for an exception the bundle's code threw. */
export function errorFromException(err: unknown): [ErrorName, string, Record<string, unknown>, string] {
  if (err instanceof RemoteError) return [err.errorName, err.message, err.details, err.remoteTraceback || err.stack || ""];
  if (err instanceof Error) {
    const exception = err.name === "ZodError" ? "ValidationError" : err.constructor?.name || err.name;
    return ["motet.bundle.CallFailed", `${exception}: ${err.message}`, { exception, message: err.message }, err.stack ?? ""];
  }
  return ["motet.bundle.CallFailed", String(err), { exception: typeof err, message: String(err) }, ""];
}
