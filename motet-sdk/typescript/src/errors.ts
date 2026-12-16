// Motet TypeScript SDK - named errors.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// An error reply names its error (error.data.name, ERROR_CODES).
// exceptionForError turns one into the error bundle code sees: a failed
// command is CommandExecutionError (GatherExecutionError or
// ApplyExecutionError when the details say so), a refused permission is
// BundlePermissionRefused, a helper's own error is HelperError carrying the
// runtime's exception name (a required secret that is not set is
// BundleSecretMissing), and a suspended wait is CallSuspended.
// errorFromException does the reverse: what a bundle's function threw becomes
// a CallFailed error with its stack as the traceback. The same mapping as
// motet_sdk/process/errors.py.
//
// JavaScript has no BaseException, so a body's catch can swallow
// CallSuspended or CallCancelled. Rethrow when isControlError(e) is true; the
// host also answers Suspended for a call whose body swallowed a suspension.

import { ERROR_CODES, type ErrorName } from "./interface.ts";
import { errorName } from "./wire.ts";

type Details = Record<string, unknown>;

/** An error reply the bundle process received; error_name is the named error. */
export class RemoteError extends Error {
  override name = "RemoteError";
  readonly error_name: ErrorName;
  readonly details: Details;
  readonly traceback: string;

  constructor(errorName: ErrorName, message: string, details: Details = {}, traceback = "") {
    super(message);
    this.error_name = errorName;
    this.details = details;
    this.traceback = traceback;
  }
}

/** A frame, method, version or parameter the other end did not accept. */
export class ProtocolError extends RemoteError {
  override name = "ProtocolError";
}

/** The bundle's manifest does not let its code reach what it asked for. */
export class BundlePermissionRefused extends RemoteError {
  override name = "BundlePermissionRefused";
  get bundle_id(): string {
    return String(this.details.bundle_id ?? "");
  }
  get area(): string {
    return String(this.details.area ?? "");
  }
}

/** The call this code runs under was cancelled or timed out; the runtime has answered it. */
export class CallCancelled extends RemoteError {
  override name = "CallCancelled";
}

/** The call ran past its deadline. */
export class CallTimeout extends RemoteError {
  override name = "CallTimeout";
}

/** The session closed (the bundle process exited, or the seat quiesced) while a request was pending. */
export class ProcessGone extends RemoteError {
  override name = "ProcessGone";
}

/** A context helper raised; exception is the runtime's exception name (ValueError, LookupError, ...). */
export class HelperError extends RemoteError {
  override name = "HelperError";
  get exception(): string {
    return String(this.details.exception ?? "");
  }
}

/** A secret the bundle's manifest requires is not set for this organization. */
export class BundleSecretMissing extends HelperError {
  override name = "BundleSecretMissing";
  get bundle_id(): string {
    return String(this.details.bundle_id ?? "");
  }
  get secret(): string {
    return String(this.details.name ?? "");
  }
}

/**
 * A person's Lockbox entry gave no value: state says why (needs_connection,
 * needs_consent, needs_reconnect, needs_scopes or not_a_person). With
 * needs_scopes, missing_scopes names the scopes the manifest needs that the
 * person's sign-in does not hold. Let it propagate from a tool in a person's
 * turn: the platform answers with the card that lets the person connect,
 * allow or reconnect.
 */
export class LockboxEntryUnavailable extends Error {
  override name = "LockboxEntryUnavailable";
  readonly entry: string;
  readonly state: string;
  readonly reason: string;
  readonly missing_scopes: string[];
  constructor(entry: string, state: string, reason = "", missingScopes: string[] = []) {
    const missing = missingScopes.length ? `: ${missingScopes.join(", ")}` : "";
    super(`the Lockbox entry '${entry}' cannot be used: its state is ${state}${missing}${reason ? ` (${reason})` : ""}`);
    this.entry = entry;
    this.state = state;
    this.reason = reason;
    this.missing_scopes = [...missingScopes];
  }
}

/**
 * The runtime suspended a resumable wait: the slice ends and the body re-enters later.
 * Rethrow it from a catch (isControlError).
 */
export class CallSuspended extends RemoteError {
  override name = "CallSuspended";
  constructor() {
    super("motet.bundle.Suspended", "the body suspended");
  }
}

/** A command sent by do / join / apply / run failed. */
export class CommandExecutionError extends RemoteError {
  override name = "CommandExecutionError";
  readonly error_type: string;
  readonly recoverable: boolean;
  readonly command_type: string;
  readonly command_id: string;
  readonly error_details: Details;

  constructor(details: Details, traceback = "") {
    super("motet.bundle.CommandFailed", String(details.message ?? "Command execution failed"), details, traceback);
    this.error_type = String(details.error_type ?? "UnknownError");
    this.recoverable = Boolean(details.recoverable ?? false);
    this.command_type = String(details.command_type ?? "unknown");
    this.command_id = String(details.command_id ?? "");
    this.error_details = (details.details as Details | undefined) ?? {};
  }
}

/** A join whose commands failed; partial_results holds what the others returned. */
export class GatherExecutionError extends CommandExecutionError {
  override name = "GatherExecutionError";
  get partial_results(): unknown[] {
    return Array.isArray(this.details.partial_results) ? this.details.partial_results : [];
  }
}

/** An apply whose every input failed. */
export class ApplyExecutionError extends CommandExecutionError {
  override name = "ApplyExecutionError";
  get total_inputs(): number {
    return Number(this.details.total_inputs ?? 0);
  }
  get successful(): number {
    return Number(this.details.successful ?? 0);
  }
  get failed(): number {
    return Number(this.details.failed ?? 0);
  }
}

/** True for the errors a body must not swallow: a suspension or a cancellation. */
export function isControlError(e: unknown): boolean {
  return e instanceof CallSuspended || e instanceof CallCancelled;
}

const STANDARD_CODES = new Set([-32700, -32600, -32601, -32602]);

/** The error an error reply maps to (not thrown). */
export function exceptionForError(error: unknown, method = ""): Error {
  const name = errorName(error);
  const member = (error ?? {}) as { message?: unknown; code?: unknown; data?: { details?: unknown; traceback?: unknown } };
  const message = String(member.message ?? name);
  const data = member.data && typeof member.data === "object" ? member.data : {};
  const details = (data.details && typeof data.details === "object" ? data.details : {}) as Details;
  const traceback = typeof data.traceback === "string" ? data.traceback : "";
  switch (name) {
    case "motet.bundle.CommandFailed":
      if ("total_inputs" in details) return new ApplyExecutionError(details, traceback);
      if ("partial_results" in details) return new GatherExecutionError(details, traceback);
      return new CommandExecutionError(details, traceback);
    case "motet.bundle.Suspended":
      return new CallSuspended();
    case "motet.bundle.PermissionRefused":
      return new BundlePermissionRefused(name, message, details, traceback);
    case "motet.bundle.Cancelled":
      return new CallCancelled(name, message, details, traceback);
    case "motet.bundle.Timeout":
      return new CallTimeout(name, message, details, traceback);
    case "motet.bundle.ProcessGone":
      return new ProcessGone(name, message, details, traceback);
    case "motet.bundle.HelperError": {
      const text = String(details.message ?? message);
      if (details.exception === "BundleSecretMissing") return new BundleSecretMissing(name, text, details, traceback);
      return new HelperError(name, text, details, traceback);
    }
    default:
      if (name === "motet.bundle.Protocol" || STANDARD_CODES.has(Number(member.code))) {
        return new ProtocolError(name, method ? `${method}: ${message}` : message, details, traceback);
      }
      return new RemoteError(name, message, details, traceback);
  }
}

/** [name, message, details, traceback] for an error the bundle's code threw. */
export function errorFromException(
  err: unknown, name: ErrorName = "motet.bundle.CallFailed",
): [ErrorName, string, Details, string] {
  if (err instanceof RemoteError && err.error_name in ERROR_CODES) {
    return [err.error_name, err.message, { ...err.details }, err.traceback || err.stack || ""];
  }
  if (err instanceof Error) {
    const exception = err.name === "ZodError" ? "ValidationError" : err.name || err.constructor?.name || "Error";
    return [name, `${exception}: ${err.message}`, { exception, message: err.message }, err.stack ?? ""];
  }
  return [name, String(err), { exception: typeof err, message: String(err) }, ""];
}
