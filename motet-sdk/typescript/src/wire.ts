// Motet TypeScript SDK - the bundle process wire.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// The session between a bundle seat's runtime and its bundle process is
// JSON-RPC 2.0 over a Unix socket, both directions on one connection; each
// side numbers its own requests. A frame is an 8-byte header (two unsigned
// 32-bit big-endian lengths: the JSON's, then the attachments'), the UTF-8
// JSON, then the attachments. A Uint8Array anywhere in a message travels as
// an attachment: the JSON holds {"$bytes": [offset, length]} in its place and
// the bytes sit at that offset of the attachment section. A frame is at most
// FRAME.maxBytes. The same frame as motet_sdk/process/wire.py.
//
// A reply with "more": true is one part of a streamed answer; the receiver
// acknowledges parts with the more.ack notification every FRAME.ackEvery
// parts, and the sender keeps at most FRAME.streamWindow unacknowledged.

import { ERROR_CODES, FRAME, INTERFACE, type ErrorName } from "./interface.ts";

export const PROTOCOL_NAME = INTERFACE.protocol;
export const PROTOCOL_VERSION = 1;
export const JSONRPC = "2.0";
export const HEADER_BYTES = 8;

const CODES = new Map<number, ErrorName>(
  Object.entries(ERROR_CODES).map(([name, code]) => [code, name as ErrorName]),
);

/** A decoded message: a request, a notification or a reply. */
export type Message = Record<string, any>;

/** A frame that cannot be read or written: not JSON, over the limit, a marker outside the attachments. */
export class FrameError extends Error {
  override name = "FrameError";
}

function detach(value: unknown, blobs: Uint8Array[], offset: { n: number }): unknown {
  if (value instanceof Uint8Array) {
    const marker = { [FRAME.bytesMarker]: [offset.n, value.byteLength] };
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

function attach(value: unknown, section: Uint8Array): unknown {
  if (Array.isArray(value)) return value.map((v) => attach(v, section));
  if (value !== null && typeof value === "object") {
    const obj = value as Record<string, unknown>;
    const keys = Object.keys(obj);
    const marker = obj[FRAME.bytesMarker];
    if (keys.length === 1 && Array.isArray(marker) && marker.length === 2) {
      const [start, length] = marker;
      if (!Number.isInteger(start) || !Number.isInteger(length) || start < 0 || length < 0
          || start + length > section.byteLength) {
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

/** One frame: header, JSON, attachments. */
export function encodeFrame(message: Message): Buffer {
  const blobs: Uint8Array[] = [];
  const body = detach(message, blobs, { n: 0 });
  const encoded = Buffer.from(JSON.stringify(body), "utf8");
  const blobLength = blobs.reduce((n, b) => n + b.byteLength, 0);
  if (encoded.byteLength + blobLength + HEADER_BYTES > FRAME.maxBytes) {
    throw new FrameError(`frame of ${encoded.byteLength + blobLength} bytes is over the limit of ${FRAME.maxBytes}`);
  }
  const header = Buffer.allocUnsafe(HEADER_BYTES);
  header.writeUInt32BE(encoded.byteLength, 0);
  header.writeUInt32BE(blobLength, 4);
  return Buffer.concat([header, encoded, ...blobs], HEADER_BYTES + encoded.byteLength + blobLength);
}

/** The message of a frame from its JSON section and its attachment section. */
export function decodeFrame(encoded: Uint8Array, section: Uint8Array): Message {
  let message: unknown;
  try {
    message = JSON.parse(Buffer.from(encoded.buffer, encoded.byteOffset, encoded.byteLength).toString("utf8"));
  } catch (err) {
    throw new FrameError(`frame is not JSON: ${(err as Error).message}`);
  }
  if (message === null || typeof message !== "object" || Array.isArray(message)) {
    throw new FrameError("frame is not a JSON object");
  }
  return attach(message, section) as Message;
}

/** Collects socket chunks and returns whole frames; a frame over the limit throws before it is buffered. */
export class FrameReader {
  private chunks: Buffer[] = [];
  private buffered = 0;

  push(chunk: Buffer): Message[] {
    this.chunks.push(chunk);
    this.buffered += chunk.byteLength;
    const out: Message[] = [];
    while (this.buffered >= HEADER_BYTES) {
      const head = this.peek(HEADER_BYTES);
      const jsonLength = head.readUInt32BE(0);
      const blobLength = head.readUInt32BE(4);
      const total = HEADER_BYTES + jsonLength + blobLength;
      if (total > FRAME.maxBytes) {
        throw new FrameError(`incoming frame of ${jsonLength + blobLength} bytes is over the limit of ${FRAME.maxBytes}`);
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

export function request(method: string, params: object, id: number): Message {
  return { jsonrpc: JSONRPC, id, method, params };
}

export function notification(method: string, params: object): Message {
  return { jsonrpc: JSONRPC, method, params };
}

/** A reply; with more, one part of a streamed answer that more parts follow. */
export function resultReply(id: unknown, result: unknown, opts: { more?: boolean } = {}): Message {
  const message: Message = { jsonrpc: JSONRPC, id, result };
  if (opts.more) message.more = true;
  return message;
}

/** An error reply carrying the named error beside its stable code. */
export function errorReply(
  id: unknown, name: ErrorName, message: string,
  opts: { details?: Record<string, unknown>; traceback?: string; code?: number } = {},
): Message {
  const data: Record<string, unknown> = { name };
  if (opts.details && Object.keys(opts.details).length) data.details = opts.details;
  if (opts.traceback) data.traceback = opts.traceback;
  const code = opts.code ?? ERROR_CODES[name] ?? ERROR_CODES["motet.bundle.Protocol"];
  return { jsonrpc: JSONRPC, id, error: { code, message, data } };
}

/** The named error of an error member (a Protocol error when it has none). */
export function errorName(error: unknown): ErrorName {
  if (error !== null && typeof error === "object") {
    const { data, code } = error as { data?: { name?: unknown }; code?: unknown };
    if (data && typeof data.name === "string") return data.name as ErrorName;
    if (typeof code === "number" && CODES.has(code)) return CODES.get(code)!;
  }
  return "motet.bundle.Protocol";
}

export function isRequest(m: Message): boolean {
  return "method" in m && "id" in m;
}

export function isNotification(m: Message): boolean {
  return "method" in m && !("id" in m);
}

export function isReply(m: Message): boolean {
  return !("method" in m) && ("result" in m || "error" in m);
}
