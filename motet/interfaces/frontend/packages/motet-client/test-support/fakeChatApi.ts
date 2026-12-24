/**
 * Motet Client - A Chat API for Tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     A ``fetch`` that plays the chat endpoint for tests: each chat request
 *     gets an open stream the test writes frames to and closes, a cancel is
 *     answered, and every request is recorded. A stream fails as a real one
 *     does when its request is aborted.
 *
 * Usage:
 *     const server = fakeChatApi();
 *     const turns = new ChatTurns({ access: { headers: {}, fetch: server.fetch } });
 *     const done = turns.run(request);
 *     await settle();
 *     server.streams[0].write(frame("end", { content: "Hi" }, "1-0"));
 *     server.streams[0].close();
 */

export type FakeCall = { url: string; method: string; headers: Record<string, string>; body: any };

/** One server-sent frame as the chat stream writes it. */
export function frame(event: string, data: unknown, id?: string): string {
  return `${id ? `id: ${id}\n` : ""}event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
}

function openStream(signal?: AbortSignal | null) {
  const encoder = new TextEncoder();
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const body = new ReadableStream<Uint8Array>({ start(c) { controller = c; } });
  signal?.addEventListener("abort", () => controller.error(new DOMException("Aborted", "AbortError")));
  return {
    response: new Response(body, { status: 200 }),
    write: (text: string) => controller.enqueue(encoder.encode(text)),
    close: () => controller.close(),
  };
}

/** ``answer`` may answer a request itself (a JSON route); every other request opens a stream. */
export function fakeChatApi(answer?: (call: FakeCall) => Response | undefined) {
  const calls: FakeCall[] = [];
  const streams: Array<ReturnType<typeof openStream>> = [];
  const send = (async (url: string, init: RequestInit = {}) => {
    calls.push({
      url, method: String(init.method || "GET"), headers: { ...(init.headers as Record<string, string>) },
      body: init.body ? JSON.parse(String(init.body)) : null,
    });
    const own = answer?.(calls[calls.length - 1]);
    if (own) return own;
    if (url.endsWith("/cancel")) return new Response("{}", { status: 200 });
    const stream = openStream(init.signal);
    streams.push(stream);
    return stream.response;
  }) as typeof fetch;
  return { calls, streams, fetch: send };
}

/** Let the code under test read what the test wrote. */
export const settle = (): Promise<void> => new Promise((resolve) => setTimeout(resolve, 5));
