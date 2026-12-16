// Motet TypeScript SDK - the bundle process host.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// `node host.js serve --socket S --bundle DIR --bundle-id ID --slots N [--packages DIR]`
// imports the bundle once (its commands/ and tools/ modules under the
// manifest's namespace), connects to the seat's session socket, sends
// `ready` with language "typescript", and serves `call`, `describe`,
// `hook`, `quiesce`, `reload` and `ping` on one event loop, up to `slots`
// calls at once. `cancel` aborts the call's motet.signal and fails its
// pending upcalls; the cancelled call gets no reply. A call whose upcall
// answered Suspended is answered Suspended whatever its body did after.
// When the session closes the host fails what was pending and reconnects
// without importing again. With --packages, a bare import the bundle's tree
// cannot resolve is resolved from that directory's node_modules (on a seat
// the bundle's files and its packages are mounted apart). In serve mode, before the import, it starts the
// egress forwarder when the runtime named an egress socket (egress.ts). `node host.js describe --bundle DIR` prints the
// descriptors as JSON. Exit codes are the Python host's: 0 stopped,
// 2 usage, 3 import failed, 4 no socket, 75 reload. The same host as
// motet_sdk/process/host.py.

import { AsyncLocalStorage } from "node:async_hooks";
import { existsSync, readdirSync, readFileSync, realpathSync, statSync } from "node:fs";
import { registerHooks } from "node:module";
import net from "node:net";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { format } from "node:util";
import { z } from "zod";

import { MotetContext, type CallContext, type Session } from "./context.ts";
import { ENV_USE_PROXY, proxyInUse, startFromEnvironment } from "./egress.ts";
import { CallCancelled, CallSuspended, ProcessGone, errorFromException, exceptionForError } from "./errors.ts";
import { FRAME, INTERFACE, type ErrorName } from "./interface.ts";
import {
  eventBatch, registrations, setActiveNamespace, type CommandSpec, type HandlerSpec, type Kind, type ToolSpec,
} from "./registry.ts";
import * as wire from "./wire.ts";

export const SDK_NAME = "motet-sdk-typescript";
export const SDK_VERSION: string = JSON.parse(
  readFileSync(new URL("../package.json", import.meta.url), "utf8"),
).version;
export const EXIT_STOPPED = 0;
export const EXIT_USAGE = 2;
export const EXIT_IMPORT_FAILED = 3;
export const EXIT_NO_SOCKET = 4;
export const EXIT_RELOAD = 75;
const DEFAULT_SLOTS = 8;
const CONNECT_TIMEOUT_S = 60;
const RECONNECT_MAX_BACKOFF_MS = 1000;
const DEFAULT_DRAIN_S = 30;
const HOOK_TIMEOUT_S = 5;
const SECTIONS = ["commands", "tools"];
const MODULE_SUFFIXES = [".ts", ".mts", ".js", ".mjs"];
export const OUTPUT_MARKER = "MOTET_BUNDLE_OUT ";
const SCOPE_KEYS = ["*:*:*:*"];

const stderrWrite = process.stderr.write.bind(process.stderr);

function log(event: string, fields: Record<string, unknown> = {}): void {
  const parts = Object.entries(fields).map(([k, v]) => `${k}=${JSON.stringify(v)}`).join(" ");
  stderrWrite(`BUNDLE_PROCESS ${event} ${parts}`.trimEnd() + "\n");
}

// --- the bundle's own output: tagged lines, each with the call it ran under ---

const currentCall = new AsyncLocalStorage<MotetContext>();

function tagOutput(): void {
  const emit = (stream: string) => (...args: unknown[]) => {
    const commandId = currentCall.getStore()?.command_id ?? "";
    for (const line of format(...args).split("\n")) {
      const entry: Record<string, string> = { stream, line };
      if (commandId) entry.command_id = commandId;
      stderrWrite(OUTPUT_MARKER + JSON.stringify(entry) + "\n");
    }
  };
  console.log = console.info = console.debug = emit("stdout");
  console.warn = console.error = emit("stderr");
}

// --- the manifest: its top-level scalars and lists (the host needs name, namespace and load_order) ---

export function readManifest(bundleDir: string): Record<string, unknown> {
  const file = ["manifest.yaml", "manifest.yml"].map((n) => path.join(bundleDir, n)).find(existsSync);
  if (!file) return {};
  const out: Record<string, unknown> = {};
  let listKey = "";
  for (const raw of readFileSync(file, "utf8").split("\n")) {
    const line = raw.replace(/\s+#.*$/, "").trimEnd();
    if (!line.trim() || line.trimStart().startsWith("#")) continue;
    const item = /^\s+-\s*(.+)$/.exec(line);
    if (item && listKey) {
      (out[listKey] as string[]).push(unquote(item[1]));
      continue;
    }
    const top = /^([A-Za-z_][\w-]*):\s*(.*)$/.exec(line);
    if (top) {
      listKey = top[2] === "" ? top[1] : "";
      out[top[1]] = top[2] === "" ? [] : parseScalar(top[2]);
    } else if (!/^\s/.test(line)) {
      listKey = "";
    }
  }
  return out;
}

function unquote(s: string): string {
  const t = s.trim();
  return /^(["']).*\1$/.test(t) ? t.slice(1, -1) : t;
}

function parseScalar(s: string): unknown {
  const t = s.trim();
  const flow = /^\[(.*)\]$/.exec(t);
  if (flow) return flow[1].split(",").map(unquote).filter(Boolean);
  return unquote(t);
}

// --- importing the bundle ---

type HookKind = "on_hibernate" | "on_wake";

export interface Imported {
  bundleId: string;
  namespace: string;
  modules: string[];
  hooks: Record<HookKind, Array<{ name: string; fn: () => unknown }>>;
}

/** Import the bundle's command and tool modules with its namespace active. */
export async function importBundle(bundleDir: string, bundleId = ""): Promise<Imported> {
  bundleDir = path.resolve(bundleDir);
  if (!existsSync(bundleDir) || !statSync(bundleDir).isDirectory()) throw new Error(`bundle directory ${bundleDir} does not exist`);
  const manifest = readManifest(bundleDir);
  bundleId = (bundleId || String(manifest.name ?? path.basename(bundleDir))).trim().toLowerCase();
  const namespace = typeof manifest.namespace === "string" ? manifest.namespace.trim().toLowerCase() : "";
  if (!namespace) throw new Error(`the manifest in ${bundleDir} names no namespace`);
  const order = Array.isArray(manifest.load_order) ? (manifest.load_order as string[]) : SECTIONS;
  const sections = [...order.filter((s) => SECTIONS.includes(s)), ...SECTIONS.filter((s) => !order.includes(s))];
  const imported: Imported = { bundleId, namespace, modules: [], hooks: { on_hibernate: [], on_wake: [] } };
  setActiveNamespace(namespace);
  try {
    for (const section of sections) {
      const folder = path.join(bundleDir, section);
      if (!existsSync(folder)) continue;
      const files = readdirSync(folder)
        .filter((n) => !n.startsWith("_") && !n.endsWith(".d.ts") && !n.includes(".test.")
          && MODULE_SUFFIXES.some((s) => n.endsWith(s)))
        .sort();
      for (const name of files) {
        const mod = await import(pathToFileURL(path.join(folder, name)).href);
        imported.modules.push(`${section}/${name}`);
        for (const [exportName, kind] of [["onHibernate", "on_hibernate"], ["onWake", "on_wake"]] as const) {
          if (typeof mod[exportName] === "function") {
            imported.hooks[kind].push({ name: `${section}/${name}:${exportName}`, fn: mod[exportName] });
          }
        }
      }
    }
  } finally {
    setActiveNamespace("");
  }
  return imported;
}

// --- descriptors ---

function schemaOf(schema: z.ZodType): Record<string, unknown> {
  try {
    const out = z.toJSONSchema(schema, { io: "input", unrepresentable: "any" }) as Record<string, unknown>;
    delete out.$schema;
    return out;
  } catch (err) {
    log("schema_failed", { error: String(err) });
    return {};
  }
}

/** The describe reply: the bundle's command, tool and handler descriptors under its namespace, and its hooks. */
export function describe(imported: Imported): Record<string, unknown> {
  const prefix = `${imported.namespace}.`;
  const rows = [...registrations().values()].filter((r) => r.name.startsWith(prefix))
    .sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
  const commands = rows.filter((r) => r.kind === "command").map((r) => {
    const s = r.spec as CommandSpec<z.ZodType>;
    return {
      kind: "command", name: r.name, description: s.description, schema: schemaOf(s.input),
      timeout_seconds: s.timeout_seconds ?? null, priority: s.priority ?? null, resumable: Boolean(s.resumable),
      streaming_enabled: Boolean(s.streaming_enabled), stream_key: s.stream_key ?? null, activity: s.activity ?? null,
      scope_keys: SCOPE_KEYS,
    };
  });
  const tools = rows.filter((r) => r.kind === "tool").map((r) => {
    const s = r.spec as ToolSpec<z.ZodType>;
    const row: Record<string, unknown> = {
      kind: "tool", name: r.name, description: s.description, schema: schemaOf(s.input), category: s.category ?? "general",
      keywords: (s.keywords ?? []).map(String), presentation: { ...(s.presentation ?? {}) },
      timeout_seconds: s.timeout_seconds ?? null, scope_keys: SCOPE_KEYS,
    };
    if (s.priority !== undefined) row.priority = Math.trunc(s.priority);
    if (s.expose_to_agents !== undefined) row.expose_to_agents = Boolean(s.expose_to_agents);
    return row;
  });
  const handlers = rows.filter((r) => r.kind === "handler").map((r) => {
    const s = r.spec as HandlerSpec<z.ZodType | undefined>;
    return {
      kind: "handler", name: r.name, kinds: [...s.events], where: { ...(s.where ?? {}) }, batch: s.batch ?? 10,
      window_seconds: s.window_seconds ?? 0, run_as: s.run_as ?? "", concurrency: s.concurrency ?? 1,
      event_model: s.event_model ?? "MotetEvent",
    };
  });
  return {
    bundle_id: imported.bundleId,
    namespace: imported.namespace,
    sdk: { name: SDK_NAME, version: SDK_VERSION },
    protocol: { name: wire.PROTOCOL_NAME, version: wire.PROTOCOL_VERSION, interface: INTERFACE.version },
    commands,
    tools,
    handlers,
    hooks: { on_hibernate: imported.hooks.on_hibernate.map((h) => h.name), on_wake: imported.hooks.on_wake.map((h) => h.name) },
  };
}

async function runHooks(imported: Imported, kind: HookKind, timeoutS: number) {
  const report = { ran: [] as string[], failed: {} as Record<string, string>, timed_out: [] as string[], seconds: 0 };
  const started = performance.now();
  for (const hook of imported.hooks[kind] ?? []) {
    let timer: NodeJS.Timeout | undefined;
    const outcome = await Promise.race([
      Promise.resolve().then(hook.fn).then(() => "ok", (e) => `error:${e?.name ?? "Error"}: ${e?.message ?? e}`),
      new Promise<string>((resolve) => (timer = setTimeout(() => resolve("timeout"), timeoutS * 1000))),
    ]);
    clearTimeout(timer);
    if (outcome === "ok") report.ran.push(hook.name);
    else if (outcome === "timeout") report.timed_out.push(hook.name);
    else report.failed[hook.name] = outcome.slice("error:".length);
  }
  report.seconds = Math.round(performance.now() - started) / 1000;
  return report;
}

// --- the session ---

interface Pending {
  call: string;
  method: string;
  resolve: (reply: wire.Message) => void;
  onPart?: (part: any, last: boolean) => void;
  parts: number;
}

interface Running {
  context: MotetContext;
  cancelled: boolean;
  suspended: boolean;
}

class NotFound extends Error {
  override name = "NotFound";
}

/** An input that does not match its schema, named as the Python SDK names it. */
class InputError extends Error {
  constructor(name: string, message: string) {
    super(message);
    this.name = name;
  }
}

export class Host implements Session {
  readonly namespace: string;
  private sock: net.Socket | null = null;
  private nextId = 0;
  private readonly pending = new Map<number, Pending>();
  private readonly calls = new Map<string, Running>();
  private epoch = 0;
  private stopping = false;
  private draining = false;
  private exitCode = EXIT_STOPPED;
  private active = 0;
  private readonly queued: Array<() => void> = [];
  private readonly imported: Imported;
  private readonly socketPath: string;
  private readonly slots: number;

  constructor(imported: Imported, socketPath: string, slots: number) {
    this.imported = imported;
    this.namespace = imported.namespace;
    this.socketPath = socketPath;
    this.slots = Math.max(1, slots);
  }

  // --- sending ---

  private send(message: wire.Message): void {
    if (!this.sock || this.sock.destroyed) throw new ProcessGone("motet.bundle.ProcessGone", "no session");
    this.sock.write(wire.encodeFrame(message));
  }

  private reply(id: unknown, result: unknown, epoch: number): void {
    if (epoch !== this.epoch) return; // the session that asked is gone
    try {
      this.send(wire.resultReply(id, result));
    } catch (err) {
      if (err instanceof wire.FrameError) throw err;
      log("reply_dropped", { id, error: String(err) });
    }
  }

  private replyError(id: unknown, name: ErrorName, message: string, epoch: number,
                     opts: { details?: Record<string, unknown>; traceback?: string; code?: number } = {}): void {
    if (epoch !== this.epoch) return;
    try {
      this.send(wire.errorReply(id, name, message, opts));
    } catch (err) {
      log("reply_dropped", { id, error: String(err) });
    }
  }

  // --- Session, for MotetContext ---

  private async roundTrip(call: string, method: string, params: Record<string, unknown>,
                          onPart?: (part: any, last: boolean) => void): Promise<any> {
    const id = ++this.nextId;
    const promise = new Promise<wire.Message>((resolve) => this.pending.set(id, { call, method, resolve, onPart, parts: 0 }));
    try {
      this.send(wire.request(method, { call, ...params }, id));
    } catch (err) {
      this.pending.delete(id);
      if (err instanceof wire.FrameError) throw err; // over the frame limit: the bundle's to handle
      throw new ProcessGone("motet.bundle.ProcessGone", `session closed while sending ${method}: ${err}`);
    }
    const reply = await promise;
    if ("error" in reply) {
      if (wire.errorName(reply.error) === "motet.bundle.Suspended") {
        const running = this.calls.get(call);
        if (running) running.suspended = true;
      }
      throw exceptionForError(reply.error, method);
    }
    return reply.result;
  }

  upcall(call: string, method: string, params: Record<string, unknown>): Promise<any> {
    return this.roundTrip(call, method, params);
  }

  upcallStream(call: string, method: string, params: Record<string, unknown>,
               onPart: (part: any, last: boolean) => void): Promise<any> {
    return this.roundTrip(call, method, params, onPart);
  }

  notify(call: string, method: string, params: Record<string, unknown>): void {
    try {
      this.send(wire.notification(method, call ? { call, ...params } : params));
    } catch (err) {
      if (err instanceof wire.FrameError) throw err;
      // the session is gone; a notification has no answer to fail
    }
  }

  // --- receiving ---

  private onReply(message: wire.Message): void {
    const id = message.id as number;
    const pending = this.pending.get(id);
    if (!pending) return; // a reply to an upcall the call no longer waits for (cancelled, or the session changed)
    if (!message.more) this.pending.delete(id);
    if (pending.parts === 0) {
      pending.parts = 1;
      pending.resolve(message);
      return;
    }
    pending.parts += 1;
    try {
      pending.onPart?.(message.result, !message.more);
    } catch (err) {
      log("stream_part_failed", { method: pending.method, error: String(err) });
    }
    if (message.more && pending.parts % FRAME.ackEvery === 0) this.notify("", "more.ack", { id, received: pending.parts });
  }

  private onNotification(message: wire.Message): void {
    const params = message.params ?? {};
    if (message.method === "cancel") this.cancel(String(params.call ?? ""), String(params.reason ?? "cancelled"));
    // more.ack: this host streams no replies, so there is nothing to release.
  }

  private cancel(call: string, reason: string): void {
    const running = this.calls.get(call);
    if (running) {
      running.cancelled = true;
      running.context._cancel(reason);
    }
    for (const [id, p] of this.pending) {
      if (p.call !== call) continue;
      this.pending.delete(id);
      p.resolve(wire.errorReply(0, "motet.bundle.Cancelled", reason));
    }
  }

  private onRequest(message: wire.Message, epoch: number): void {
    const method = String(message.method ?? "");
    const id = message.id;
    const params = message.params ?? {};
    switch (method) {
      case "call":
        if (this.draining) return this.replyError(id, "motet.bundle.ProcessGone", "the bundle process is reloading", epoch);
        this.schedule(() => this.runCall(id, params, epoch));
        return;
      case "describe":
        return this.reply(id, describe(this.imported), epoch);
      case "hook":
        void runHooks(this.imported, params.kind as HookKind, Number(params.timeout_seconds ?? HOOK_TIMEOUT_S))
          .then((report) => this.reply(id, report, epoch));
        return;
      case "quiesce": {
        const gc = (globalThis as { gc?: () => void }).gc;
        gc?.();
        return this.reply(id, { settled: true, frozen: 0, collected: 0 }, epoch);
      }
      case "reload":
        this.draining = true;
        this.reply(id, { draining: true, calls_in_flight: this.calls.size }, epoch);
        void this.drainAndExit(Number(params.drain_seconds ?? DEFAULT_DRAIN_S));
        return;
      case "ping":
        return this.reply(id, { pong: true }, epoch);
      default:
        return this.replyError(id, "motet.bundle.Protocol", `method ${JSON.stringify(method)} is not served here`,
                               epoch, { code: -32601 });
    }
  }

  private async drainAndExit(drainS: number): Promise<void> {
    const deadline = performance.now() + drainS * 1000;
    while (this.calls.size && performance.now() < deadline) await new Promise((resolve) => setTimeout(resolve, 50));
    this.stop(EXIT_RELOAD);
  }

  // --- running a call: at most `slots` at once ---

  private schedule(task: () => Promise<void>): void {
    const start = () => {
      this.active += 1;
      void task().finally(() => {
        this.active -= 1;
        this.queued.shift()?.();
      });
    };
    if (this.active < this.slots) start();
    else this.queued.push(start);
  }

  private async runCall(id: unknown, params: Record<string, any>, epoch: number): Promise<void> {
    const call = String(params.call);
    const context = new MotetContext(this, call, params.context as CallContext);
    const running: Running = { context, cancelled: false, suspended: false };
    this.calls.set(call, running);
    try {
      let value: unknown;
      let failure: unknown = null;
      try {
        value = await currentCall.run(context, () => this.invoke(String(params.kind), String(params.name), params.data, context));
      } catch (err) {
        failure = err;
      }
      context.flushToolOutput();
      // A cancelled call gets no reply: the runtime answered it already and drops one that arrives.
      if (running.cancelled) return;
      // Once an upcall answered Suspended, the answer is Suspended whatever the body did after.
      if (running.suspended || failure instanceof CallSuspended) {
        return this.replyError(id, "motet.bundle.Suspended", "the body suspended", epoch);
      }
      if (failure !== null) {
        if (failure instanceof CallCancelled) return this.replyError(id, "motet.bundle.Cancelled", failure.message, epoch);
        if (failure instanceof NotFound) return this.replyError(id, "motet.bundle.NotFound", failure.message, epoch);
        const [name, message, details, traceback] = errorFromException(failure);
        return this.replyError(id, name, message, epoch, { details, traceback });
      }
      try {
        this.reply(id, { data: value === undefined ? null : value }, epoch);
      } catch (err) {
        const [name, message, details, traceback] = errorFromException(err);
        this.replyError(id, name, `the result could not be sent: ${message}`, epoch, { details, traceback });
      }
    } finally {
      context._end();
      this.calls.delete(call);
    }
  }

  private async invoke(kind: string, name: string, data: unknown, context: MotetContext): Promise<unknown> {
    const found = registrations().get(name);
    if (!found || found.kind !== (kind as Kind)) {
      throw new NotFound(`no ${kind} ${JSON.stringify(name)} in bundle ${JSON.stringify(this.imported.bundleId)}`);
    }
    if (found.kind === "handler") {
      const spec = found.spec as HandlerSpec<z.ZodType | undefined>;
      const delivered = (data && typeof data === "object" ? data : {}) as Record<string, unknown>;
      const raw = Array.isArray(delivered.events) ? delivered.events : [];
      const events = spec.event ? raw.map((e) => parse(spec.event as z.ZodType, e, "ValidationError", name)) : raw;
      return found.fn(eventBatch(events, {
        handler_id: String(delivered.handler_id ?? ""), handler: String(delivered.handler ?? ""),
        attempt: Number(delivered.attempt ?? 1) || 1,
      }), context);
    }
    const spec = found.spec as CommandSpec<z.ZodType> | ToolSpec<z.ZodType>;
    const input = parse(spec.input, data ?? {}, found.kind === "tool" ? "ToolInputError" : "ValidationError", name);
    return await found.fn(input, context);
  }

  // --- the connection ---

  private connect(timeoutS: number): Promise<net.Socket | null> {
    const deadline = performance.now() + timeoutS * 1000;
    let delay = 50;
    return new Promise((resolve) => {
      const attempt = () => {
        if (this.stopping) return resolve(null);
        const sock = net.createConnection(this.socketPath);
        sock.once("connect", () => {
          sock.removeAllListeners("error");
          resolve(sock);
        });
        sock.once("error", () => {
          sock.destroy();
          if (performance.now() >= deadline) return resolve(null);
          setTimeout(attempt, delay);
          delay = Math.min(delay * 2, RECONNECT_MAX_BACKOFF_MS);
        });
      };
      attempt();
    });
  }

  /** One session: ready, then frames until the socket closes. Resolves false when ready was refused. */
  private session(sock: net.Socket): Promise<boolean> {
    return new Promise((resolve) => {
      const reader = new wire.FrameReader();
      let readyId = 0;
      let open = false;
      let settled = false;
      const finish = (ok: boolean) => {
        if (!settled) {
          settled = true;
          resolve(ok);
        }
      };
      sock.on("data", (chunk: Buffer) => {
        let messages: wire.Message[];
        try {
          messages = reader.push(chunk);
        } catch (err) {
          log("read_failed", { error: String(err) });
          sock.destroy();
          return;
        }
        for (const message of messages) {
          try {
            if (!open) {
              if (message.id !== readyId || "error" in message) {
                log("ready_refused", { reply: message });
                sock.destroy();
                return finish(false);
              }
              open = true;
              this.epoch += 1;
              this.sock = sock;
              log("session_open", { epoch: this.epoch, socket: this.socketPath, slots: this.slots, pid: process.pid });
            } else if (wire.isReply(message)) this.onReply(message);
            else if (wire.isRequest(message)) this.onRequest(message, this.epoch);
            else if (wire.isNotification(message)) this.onNotification(message);
          } catch (err) {
            log("frame_failed", { error: String(err), stack: (err as Error)?.stack });
          }
        }
      });
      sock.on("error", (err) => log("socket_error", { error: String(err) }));
      sock.on("close", () => {
        if (this.sock === sock) this.sock = null;
        this.failPending("the session closed");
        finish(true);
      });
      readyId = ++this.nextId;
      sock.write(wire.encodeFrame(wire.request("ready", {
        protocol: { name: wire.PROTOCOL_NAME, version: wire.PROTOCOL_VERSION },
        interface: { version: INTERFACE.version, sha256: INTERFACE.sha256 },
        sdk: { name: SDK_NAME, version: SDK_VERSION },
        bundle_id: this.imported.bundleId,
        pid: process.pid,
        slots: this.slots,
        language: "typescript",
      }, readyId)));
    });
  }

  private failPending(reason: string): void {
    const pending = [...this.pending.values()];
    this.pending.clear();
    for (const p of pending) p.resolve(wire.errorReply(0, "motet.bundle.ProcessGone", reason));
  }

  /** Serve sessions until stopped; the exit code. */
  async serve(connectTimeoutS: number = CONNECT_TIMEOUT_S): Promise<number> {
    let first = true;
    while (!this.stopping) {
      const sock = await this.connect(first ? connectTimeoutS : Number.POSITIVE_INFINITY);
      if (!sock) {
        if (this.stopping) break;
        log("no_socket", { path: this.socketPath, seconds: connectTimeoutS });
        return EXIT_NO_SOCKET;
      }
      first = false;
      if (!(await this.session(sock))) return EXIT_NO_SOCKET;
      if (!this.stopping) log("session_closed", { epoch: this.epoch, reconnecting: true });
    }
    return this.exitCode;
  }

  stop(code: number = EXIT_STOPPED): void {
    this.exitCode = code;
    this.stopping = true;
    this.sock?.destroy();
  }
}

function parse(schema: z.ZodType, value: unknown, errorName: string, name: string): unknown {
  const parsed = schema.safeParse(value);
  if (parsed.success) return parsed.data;
  const fields = parsed.error.issues.map((i) => i.path.join(".") || "(input)").join(", ");
  throw new InputError(errorName, `${name} input does not match its schema (${fields}):\n${z.prettifyError(parsed.error)}`);
}

/**
 * Resolve a bare import the bundle's own tree cannot (`@motet/sdk`, `zod`, its dependencies) from its packages
 * directory: on a seat the bundle's files and its node_modules are mounted apart, and ESM ignores NODE_PATH.
 */
export function resolveFromPackages(packages: string): void {
  const parentURL = pathToFileURL(path.join(path.resolve(packages), "package.json")).href;
  const bare = (specifier: string) => !/^(\.|\/|[a-z]+:)/.test(specifier);
  registerHooks({
    resolve(specifier, context, nextResolve) {
      try {
        return nextResolve(specifier, context);
      } catch (err) {
        if (!bare(specifier) || (err as { code?: string })?.code !== "ERR_MODULE_NOT_FOUND") throw err;
        return nextResolve(specifier, { ...context, parentURL });
      }
    },
  });
}

// --- entry point ---

function args(argv: string[]): { mode: string; opts: Record<string, string> } {
  const [mode, ...rest] = argv;
  const opts: Record<string, string> = {
    bundle: process.env.MOTET_BUNDLE_DIR ?? "",
    "bundle-id": process.env.MOTET_WORKER_BUNDLE_ID ?? "",
    socket: process.env.MOTET_BUNDLE_SOCKET ?? "",
    slots: process.env.MOTET_BUNDLE_SLOTS ?? String(DEFAULT_SLOTS),
    "connect-timeout": String(CONNECT_TIMEOUT_S),
    packages: process.env.MOTET_BUNDLE_PROCESS_PACKAGES ?? "",
  };
  for (let i = 0; i < rest.length; i += 2) {
    if (rest[i].startsWith("--")) opts[rest[i].slice(2)] = rest[i + 1] ?? "";
  }
  return { mode: mode ?? "", opts };
}

/** `serve` or `describe`; the exit code. */
export async function main(argv: string[]): Promise<number> {
  const { mode, opts } = args(argv);
  if (mode !== "serve" && mode !== "describe") {
    log("usage", { expected: "serve|describe" });
    return EXIT_USAGE;
  }
  if (!opts.bundle) {
    log("no_bundle_dir");
    return EXIT_USAGE;
  }
  if (opts.packages) resolveFromPackages(opts.packages);
  if (mode === "serve") {
    tagOutput();
    // Before the bundle is imported, so a module that fetches at import has its way out.
    try {
      const forwarder = await startFromEnvironment();
      if (forwarder) {
        log("egress_forwarding", { port: forwarder.port, proxy_in_use: proxyInUse() });
        if (!proxyInUse()) log("egress_proxy_unused", { reason: `${ENV_USE_PROXY} is not 1, so fetch, http and https ignore HTTP_PROXY` });
      }
    } catch (err) {
      log("egress_failed", { error: String(err) });
    }
  }
  let imported: Imported;
  const importStarted = performance.now();
  try {
    imported = await importBundle(opts.bundle, opts["bundle-id"]);
  } catch (err) {
    log("import_failed", { bundle: opts.bundle, error: `${(err as Error)?.name}: ${(err as Error)?.message}` });
    stderrWrite(String((err as Error)?.stack ?? err) + "\n");
    return EXIT_IMPORT_FAILED;
  }
  if (mode === "describe") {
    process.stdout.write(JSON.stringify({ ...describe(imported), modules: imported.modules }) + "\n");
    return EXIT_STOPPED;
  }
  if (!opts.socket) {
    log("no_socket_path");
    return EXIT_USAGE;
  }
  const names = [...registrations().keys()].filter((n) => n.startsWith(`${imported.namespace}.`));
  log("imported", { bundle: imported.bundleId, modules: imported.modules.length, names: names.length,
                    import_ms: Math.round(performance.now() - importStarted),
                    rss_mib: Math.round(process.memoryUsage().rss / 1048576 * 10) / 10 });
  const host = new Host(imported, opts.socket, Number(opts.slots) || DEFAULT_SLOTS);
  for (const sig of ["SIGTERM", "SIGINT"] as const) {
    process.on(sig, () => {
      log("signal", { signum: sig });
      host.stop(EXIT_STOPPED);
    });
  }
  return host.serve(Number(opts["connect-timeout"]) || CONNECT_TIMEOUT_S);
}

if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) {
  main(process.argv.slice(2)).then((code) => process.exit(code), (err) => {
    log("crashed", { error: String(err), stack: (err as Error)?.stack });
    process.exit(1);
  });
}

export const HOST_FILE = fileURLToPath(import.meta.url);
