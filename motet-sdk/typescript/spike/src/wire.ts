// Motet TypeScript SDK spike - the bundle process wire.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// A frame is an 8-byte header (two unsigned 32-bit big-endian lengths: the
// JSON's, then the attachments'), the UTF-8 JSON, then the attachments. A
// Uint8Array anywhere in a message travels as an attachment: the JSON holds
// {"$bytes": [offset, length]} in its place. A frame is at most 64 MiB.
// Mirrors motet_sdk/process/wire.py.

export const PROTOCOL_NAME = "motet.bundle";
export const PROTOCOL_VERSION = 1;
export const JSONRPC = "2.0";
export const MAX_FRAME_BYTES = 64 * 1024 * 1024;
export const HEADER_BYTES = 8;
export const STREAM_WINDOW = 64;
export const ACK_EVERY = 16;
export const BYTES_MARKER = "$bytes";

export const ERRORS = {
  "motet.bundle.Protocol": -32000,
  "motet.bundle.PermissionRefused": -32001,
  "motet.bundle.Cancelled": -32002,
  "motet.bundle.Timeout": -32003,
  "motet.bundle.ProcessGone": -32004,
  "motet.bundle.CommandFailed": -32010,
  "motet.bundle.Suspended": -32011,
  "motet.bundle.HelperError": -32020,
  "motet.bundle.CallFailed": -32030,
  "motet.bundle.NotFound": -32031,
} as const;
export type ErrorName = keyof typeof ERRORS;
const CODES = new Map<number, ErrorName>(Object.entries(ERRORS).map(([n, c]) => [c, n as ErrorName]));

export type Message = Record<string, any>;

export class FrameError extends Error {}

function detach(value: unknown, blobs: Uint8Array[], offset: { n: number }): unknown {
  if (value instanceof Uint8Array) {
    const marker = { [BYTES_MARKER]: [offset.n, value.byteLength] };
    blobs.push(value);
    offset.n += value.byteLength;
    return marker;
  }
  if (Array.isArray(value)) return value.map((v) => detach(v, blobs, offset));
  if (value !== null && typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value)) {
      if (v !== undefined) out[k] = detach(v, blobs, offset);
    }
    return out;
  }
  return value;
}

function attach(value: unknown, section: Buffer): unknown {
  if (Array.isArray(value)) return value.map((v) => attach(v, section));
  if (value !== null && typeof value === "object") {
    const obj = value as Record<string, unknown>;
    const keys = Object.keys(obj);
    const marker = obj[BYTES_MARKER];
    if (keys.length === 1 && Array.isArray(marker) && marker.length === 2) {
      const [start, length] = marker.map(Number);
      if (start < 0 || length < 0 || start + length > section.byteLength) {
        throw new FrameError("a $bytes marker points outside the frame's attachments");
      }
      // A copy, so a held value does not pin the whole frame's buffer.
      return new Uint8Array(section.subarray(start, start + length));
    }
    const out: Record<string, unknown> = {};
    for (const k of keys) out[k] = attach(obj[k], section);
    return out;
  }
  return value;
}

export function encodeFrame(message: Message): Buffer {
  const blobs: Uint8Array[] = [];
  const body = detach(message, blobs, { n: 0 });
  const encoded = Buffer.from(JSON.stringify(body), "utf8");
  const blobLength = blobs.reduce((n, b) => n + b.byteLength, 0);
  if (encoded.byteLength + blobLength + HEADER_BYTES > MAX_FRAME_BYTES) {
    throw new FrameError(`frame of ${encoded.byteLength + blobLength} bytes is over the limit of ${MAX_FRAME_BYTES}`);
  }
  const header = Buffer.allocUnsafe(HEADER_BYTES);
  header.writeUInt32BE(encoded.byteLength, 0);
  header.writeUInt32BE(blobLength, 4);
  return Buffer.concat([header, encoded, ...blobs], HEADER_BYTES + encoded.byteLength + blobLength);
}

export function decodeFrame(encoded: Buffer, section: Buffer): Message {
  let message: unknown;
  try {
    message = JSON.parse(encoded.toString("utf8"));
  } catch (err) {
    throw new FrameError(`frame is not JSON: ${(err as Error).message}`);
  }
  if (message === null || typeof message !== "object" || Array.isArray(message)) {
    throw new FrameError("frame is not a JSON object");
  }
  return attach(message, section) as Message;
}

/** Collects socket chunks and yields whole frames; a frame over the limit throws before it is buffered. */
export class FrameReader {
  private chunks: Buffer[] = [];
  private buffered = 0;

  push(chunk: Buffer): Message[] {
    this.chunks.push(chunk);
    this.buffered += chunk.byteLength;
    const out: Message[] = [];
    for (;;) {
      if (this.buffered < HEADER_BYTES) break;
      const head = this.peek(HEADER_BYTES);
      const jsonLength = head.readUInt32BE(0);
      const blobLength = head.readUInt32BE(4);
      const total = HEADER_BYTES + jsonLength + blobLength;
      if (total > MAX_FRAME_BYTES) {
        throw new FrameError(`incoming frame of ${jsonLength + blobLength} bytes is over the limit of ${MAX_FRAME_BYTES}`);
      }
      if (this.buffered < total) break;
      const frame = this.take(total);
      out.push(decodeFrame(frame.subarray(HEADER_BYTES, HEADER_BYTES + jsonLength), frame.subarray(HEADER_BYTES + jsonLength)));
    }
    return out;
  }

  private peek(n: number): Buffer {
    if (this.chunks[0].byteLength < n) this.chunks = [Buffer.concat(this.chunks)];
    return this.chunks[0].subarray(0, n);
  }

  private take(n: number): Buffer {
    const all = this.chunks.length === 1 ? this.chunks[0] : Buffer.concat(this.chunks);
    const frame = all.subarray(0, n);
    const rest = all.subarray(n);
    this.chunks = rest.byteLength ? [rest] : [];
    this.buffered = rest.byteLength;
    return frame;
  }
}

export const request = (method: string, params: object, id: number): Message => ({ jsonrpc: JSONRPC, id, method, params });
export const notification = (method: string, params: object): Message => ({ jsonrpc: JSONRPC, method, params });
export const resultReply = (id: unknown, result: unknown): Message => ({ jsonrpc: JSONRPC, id, result });

export function errorReply(
  id: unknown, name: ErrorName, message: string,
  opts: { details?: Record<string, unknown>; traceback?: string; code?: number } = {},
): Message {
  const data: Record<string, unknown> = { name };
  if (opts.details && Object.keys(opts.details).length) data.details = opts.details;
  if (opts.traceback) data.traceback = opts.traceback;
  return { jsonrpc: JSONRPC, id, error: { code: opts.code ?? ERRORS[name] ?? ERRORS["motet.bundle.Protocol"], message, data } };
}

export function errorName(error: any): ErrorName {
  if (error && typeof error === "object") {
    if (error.data && typeof error.data.name === "string") return error.data.name as ErrorName;
    if (typeof error.code === "number" && CODES.has(error.code)) return CODES.get(error.code)!;
  }
  return "motet.bundle.Protocol";
}

export const isRequest = (m: Message) => "method" in m && "id" in m;
export const isNotification = (m: Message) => "method" in m && !("id" in m);
export const isReply = (m: Message) => !("method" in m) && ("result" in m || "error" in m);
