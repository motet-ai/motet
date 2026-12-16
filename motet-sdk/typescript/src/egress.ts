// Motet TypeScript SDK - the bundle process's way out.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// A hosted bundle's process has no network of its own: only loopback. When
// the runtime gives it an egress socket (MOTET_BUNDLE_EGRESS_SOCKET), the host
// listens on 127.0.0.1:MOTET_BUNDLE_EGRESS_PORT and copies each connection to
// that Unix socket, where the runtime's proxy answers CONNECT and plain HTTP
// to public addresses. The runtime sets HTTP_PROXY / HTTPS_PROXY to this
// address. Node's fetch and its http and https modules use them only when
// the process starts with NODE_USE_ENV_PROXY=1 (Node 24, and 22.21 on the
// 22 line), which the launcher sets; without it the host logs that the
// proxy is unused and a request has no route out. The same forwarder as
// motet_sdk/process/egress.py.

import net from "node:net";

export const ENV_EGRESS_SOCKET = "MOTET_BUNDLE_EGRESS_SOCKET";
export const ENV_EGRESS_PORT = "MOTET_BUNDLE_EGRESS_PORT";
export const ENV_USE_PROXY = "NODE_USE_ENV_PROXY";
export const DEFAULT_EGRESS_PORT = 18080;

/** 127.0.0.1:port to the runtime's egress socket, one pair of pipes per connection. */
export class EgressForwarder {
  readonly unixPath: string;
  port: number;
  private server: net.Server | null = null;

  constructor(unixPath: string, port: number = DEFAULT_EGRESS_PORT) {
    this.unixPath = unixPath;
    this.port = port;
  }

  /** Listen; resolves once it does, with the port it listens on (port 0 picks one). */
  start(): Promise<EgressForwarder> {
    const server = net.createServer((conn) => {
      const upstream = net.createConnection(this.unixPath);
      const close = () => {
        conn.destroy();
        upstream.destroy();
      };
      upstream.on("error", close);
      conn.on("error", close);
      conn.pipe(upstream);
      upstream.pipe(conn);
    });
    this.server = server;
    return new Promise((resolve, reject) => {
      server.once("error", reject);
      server.listen(this.port, "127.0.0.1", () => {
        server.off("error", reject);
        this.port = (server.address() as net.AddressInfo).port;
        server.unref();
        resolve(this);
      });
    });
  }

  close(): void {
    this.server?.close();
    this.server = null;
  }
}

/** Whether this process's fetch, http and https use HTTP_PROXY / HTTPS_PROXY. */
export function proxyInUse(env: NodeJS.ProcessEnv = process.env): boolean {
  return env[ENV_USE_PROXY] === "1";
}

/** Start the forwarder when the runtime named an egress socket; null when it did not. */
export async function startFromEnvironment(env: NodeJS.ProcessEnv = process.env): Promise<EgressForwarder | null> {
  const unixPath = (env[ENV_EGRESS_SOCKET] ?? "").trim();
  if (!unixPath) return null;
  const port = Number(env[ENV_EGRESS_PORT] ?? DEFAULT_EGRESS_PORT) || DEFAULT_EGRESS_PORT;
  return new EgressForwarder(unixPath, port).start();
}
