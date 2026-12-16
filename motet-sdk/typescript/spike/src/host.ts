// Motet TypeScript SDK spike - the bundle process host.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// `node src/host.ts serve --socket S --bundle DIR --bundle-id ID --slots N`
// imports the bundle once (its commands/*.ts and tools/*.ts under the
// manifest's namespace), connects to the seat's session socket, sends
// `ready` with language "typescript", and serves `call`, `describe`, `hook`,
// `quiesce`, `reload` and `ping` on one event loop, up to `slots` calls at
// once. `cancel` aborts the call's `motet.signal` and fails its pending
// upcalls. When the session closes the host fails what was pending and
// reconnects without re-importing. `describe` prints the descriptors as JSON.
// Exit codes match the Python host: 0 stopped, 3 import failed, 4 no socket,
// 75 reload. Mirrors motet_sdk/process/host.py.

import { AsyncLocalStorage } from "node:async_hooks";
import { createHash } from "node:crypto";
import { existsSync, readdirSync, readFileSync, realpathSync, statSync } from "node:fs";
import net from "node:net";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { format } from "node:util";
import { z } from "zod";

import { MotetContext, type CallContext, type Session } from "./context.ts";
import { CallCancelled, CallSuspended, errorFromException, exceptionForError, ProcessGone } from "./errors.ts";
import { registrations, setActiveNamespace } from "./registry.ts";
import * as wire from "./wire.ts";

const SDK_NAME = "motet-sdk-typescript";
const SDK_VERSION = "0.0.0-spike";
const EXIT_STOPPED = 0;
const EXIT_IMPORT_FAILED = 3;
const EXIT_NO_SOCKET = 4;
const EXIT_RELOAD = 75;
const DEFAULT_SLOTS = 8;
const CONNECT_TIMEOUT_S = 60;
const RECONNECT_MAX_BACKOFF_MS = 1000;
const DEFAULT_DRAIN_S = 30;
const HOOK_TIMEOUT_S = 5;
const SECTIONS = ["commands", "tools"];
const MODULE_SUFFIXES = [".ts", ".mts", ".js", ".mjs"];
const OUTPUT_MARKER = "MOTET_BUNDLE_OUT ";

const stderrWrite = process.stderr.write.bind(process.stderr);

function log(event: string, fields: Record<string, unknown> = {}): void {
  const parts = Object.entries(fields).map(([k, v]) => `${k}=${JSON.stringify(v)}`).join(" ");
  stderrWrite(`BUNDLE_PROCESS ${event} ${parts}`.trimEnd() + "\n");
}

// --- the bundle's own output: tagged lines, each with the call it ran under ---

const currentCall = new AsyncLocalStorage<MotetContext>();

function tagOutput(): void {
  const emit = (stream: string) => (...args: unknown[]) => {
    const commandId = currentCall.getStore()?.commandId ?? "";
    for (const line of format(...args).split("\n")) {
      const entry: Record<string, string> = { stream, line };
      if (commandId) entry.command_id = commandId;
      stderrWrite(OUTPUT_MARKER + JSON.stringify(entry) + "\n");
    }
  };
  console.log = console.info = console.debug = emit("stdout");
  console.warn = console.error = emit("stderr");
}

// --- the manifest (top-level keys only; Node has no YAML parser) ---

function readManifest(bundleDir: string): Record<string, unknown> {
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
      out[top[1]] = top[2] === "" ? [] : unquote(top[2]);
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

// --- importing the bundle ---

interface Imported {
  bundleId: string;
  namespace: string;
  modules: string[];
  hooks: Record<"on_hibernate" | "on_wake", Array<{ name: string; fn: () => unknown }>>;
}

async function importBundle(bundleDir: string, bundleId: string): Promise<Imported> {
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
        .filter((n) => !n.startsWith("_") && !n.endsWith(".d.ts") && !n.includes(".test.") && MODULE_SUFFIXES.some((s) => n.endsWith(s)))
        .sort();
      for (const name of files) {
        const mod = await import(pathToFileURL(path.join(folder, name)).href);
        imported.modules.push(`${section}/${name}`);
        for (const [exportName, kind] of [["onHibernate", "on_hibernate"], ["onWake", "on_wake"]] as const) {
          if (typeof mod[exportName] === "function") imported.hooks[kind].push({ name: `${section}/${name}:${exportName}`, fn: mod[exportName] });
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

let interfaceFile = "";
function interfaceInfo(): { version: number; sha256: string } {
  const raw = readFileSync(interfaceFile);
  return { version: JSON.parse(raw.toString("utf8")).version, sha256: createHash("sha256").update(raw).digest("hex") };
}

function describe(imported: Imported): Record<string, unknown> {
  const prefix = `${imported.namespace}.`;
  const rows = [...registrations().values()].filter((r) => r.name.startsWith(prefix)).sort((a, b) => a.name.localeCompare(b.name));
  const commands = rows.filter((r) => r.kind === "command").map((r) => {
    const s = r.spec as any;
    return {
      kind: "command", name: r.name, description: s.description, schema: schemaOf(s.input),
      timeout_seconds: s.timeoutSeconds ?? null, priority: s.priority ?? null, resumable: Boolean(s.resumable),
      streaming_enabled: false, stream_key: null, activity: s.activity ?? null, scope_keys: ["*:*:*:*"],
    };
  });
  const tools = rows.filter((r) => r.kind === "tool").map((r) => {
    const s = r.spec as any;
    const row: Record<string, unknown> = {
      kind: "tool", name: r.name, description: s.description, schema: schemaOf(s.input), category: s.category ?? "general",
      keywords: s.keywords ?? [], presentation: {}, timeout_seconds: s.timeoutSeconds ?? null, scope_keys: ["*:*:*:*"],
    };
    if (s.exposeToAgents !== undefined) row.expose_to_agents = Boolean(s.exposeToAgents);
    return row;
  });
  return {
    bundle_id: imported.bundleId,
    namespace: imported.namespace,
    sdk: { name: SDK_NAME, version: SDK_VERSION },
    protocol: { name: wire.PROTOCOL_NAME, version: wire.PROTOCOL_VERSION, interface: interfaceInfo().version },
    commands,
    tools,
    handlers: [],
    hooks: { on_hibernate: imported.hooks.on_hibernate.map((h) => h.name), on_wake: imported.hooks.on_wake.map((h) => h.name) },
  };
}

async function runHooks(imported: Imported, kind: "on_hibernate" | "on_wake", timeoutS: number) {
  const report = { ran: [] as string[], failed: {} as Record<string, string>, timed_out: [] as string[], seconds: 0 };
  const started = performance.now();
  for (const hook of imported.hooks[kind]) {
    let timer: NodeJS.Timeout | undefined;
    const outcome = await Promise.race([
      Promise.resolve().then(hook.fn).then(() => "ok", (e) => `error:${e?.name ?? "Error"}: ${e?.message ?? e}`),
      new Promise<string>((r) => (timer = setTimeout(() => r("timeout"), timeoutS * 1000))),
    ]);
    clearTimeout(timer);
    if (outcome === "ok") report.ran.push(hook.name);
    else if (outcome === "timeout") report.timed_out.push(hook.name);
    else report.failed[hook.name] = outcome.slice(6);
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
  epoch: number;
  cancelled: boolean;
  suspended: boolean;
}

class Host implements Session {
  private sock: net.Socket | null = null;
  private nextId = 0;
  private pending = new Map<number, Pending>();
  private calls = new Map<string, Running>();
  private epoch = 0;
  private stopping = false;
  private draining = false;
  private exitCode = EXIT_STOPPED;
  private active = 0;
  private queued: Array<() => void> = [];
  private readonly imported: Imported;
  private readonly socketPath: string;
  private readonly slots: number;

  constructor(imported: Imported, socketPath: string, slots: number) {
    this.imported = imported;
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
      log("reply_dropped", { id, error: String(err) });
    }
  }

  private replyError(id: unknown, name: wire.ErrorName, message: string, epoch: number,
                     opts: { details?: Record<string, unknown>; traceback?: string; code?: number } = {}): void {
    if (epoch !== this.epoch) return;
    try {
      this.send(wire.errorReply(id, name, message, opts));
    } catch (err) {
      log("reply_dropped", { id, error: String(err) });
    }
  }

  // --- Session, for MotetContext ---

  private register(call: string, method: string, onPart?: (part: any, last: boolean) => void): [number, Promise<wire.Message>] {
    const id = ++this.nextId;
    const promise = new Promise<wire.Message>((resolve) => this.pending.set(id, { call, method, resolve, onPart, parts: 0 }));
    return [id, promise];
  }

  private async roundTrip(call: string, method: string, params: Record<string, unknown>,
                          onPart?: (part: any, last: boolean) => void): Promise<any> {
    const [id, promise] = this.register(call, method, onPart);
    try {
      this.send(wire.request(method, { call, ...params }, id));
    } catch (err) {
      this.pending.delete(id);
      if (err instanceof wire.FrameError) throw err; // over the frame limit: the bundle's to handle
      throw new ProcessGone("motet.bundle.ProcessGone", `session closed while sending ${method}: ${err}`);
    }
    const reply = await promise;
    if ("error" in reply) {
      const name = wire.errorName(reply.error);
      if (name === "motet.bundle.Suspended") {
        const running = this.calls.get(call);
        if (running) running.suspended = true;
      }
      throw exceptionForError(name, reply.error);
    }
    return reply.result;
  }

  upcall(call: string, method: string, params: Record<string, unknown>): Promise<any> {
    return this.roundTrip(call, method, params);
  }

  upcallStream(call: string, method: string, params: Record<string, unknown>, onPart: (part: any, last: boolean) => void): Promise<any> {
    return this.roundTrip(call, method, params, onPart);
  }

  notify(call: string, method: string, params: Record<string, unknown>): void {
    try {
      this.send(wire.notification(method, call ? { call, ...params } : params));
    } catch {
      // the session is gone; a notification has no answer to fail
    }
  }

  // --- receiving ---

  private onReply(message: wire.Message): void {
    const id = message.id as number;
    const pending = this.pending.get(id);
    if (!pending) return;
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
    if (message.more && pending.parts % wire.ACK_EVERY === 0) {
      this.notify("", "more.ack", { id, received: pending.parts });
    }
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
        void runHooks(this.imported, params.kind, Number(params.timeout_seconds ?? HOOK_TIMEOUT_S)).then((r) => this.reply(id, r, epoch));
        return;
      case "quiesce": {
        const gc = (globalThis as any).gc as (() => void) | undefined;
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
        return this.replyError(id, "motet.bundle.Protocol", `method ${JSON.stringify(method)} is not served here`, epoch, { code: -32601 });
    }
  }

  private async drainAndExit(drainS: number): Promise<void> {
    const deadline = performance.now() + drainS * 1000;
    while (this.calls.size && performance.now() < deadline) await new Promise((r) => setTimeout(r, 50));
    this.exitCode = EXIT_RELOAD;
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
    const running: Running = { context, epoch, cancelled: false, suspended: false };
    this.calls.set(call, running);
    try {
      let value: unknown;
      try {
        value = await currentCall.run(context, () => this.invoke(String(params.kind), String(params.name), params.data, context));
      } catch (err) {
        if (running.cancelled) return; // the runtime answered the call already; the reply is dropped
        if (err instanceof CallSuspended || running.suspended) {
          return this.replyError(id, "motet.bundle.Suspended", "the body suspended", epoch);
        }
        if (err instanceof CallCancelled) return this.replyError(id, "motet.bundle.Cancelled", err.message, epoch);
        if ((err as any)?.code === "MOTET_NOT_FOUND") return this.replyError(id, "motet.bundle.NotFound", (err as Error).message, epoch);
        const [name, message, details, traceback] = errorFromException(err);
        return this.replyError(id, name, message, epoch, { details, traceback });
      }
      if (running.cancelled) return;
      // A body that caught the suspension and returned still ends the slice.
      if (running.suspended) return this.replyError(id, "motet.bundle.Suspended", "the body suspended (the suspension was caught)", epoch);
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
    if (!found || (kind !== "command" && kind !== "tool") || found.kind !== kind) {
      const err = new Error(`no ${kind} ${JSON.stringify(name)} in bundle ${JSON.stringify(this.imported.bundleId)}`);
      (err as any).code = "MOTET_NOT_FOUND";
      throw err;
    }
    const parsed = found.spec.input.safeParse(data ?? {});
    if (!parsed.success) {
      // Named as the Python SDK names them: a tool's ToolInputError, a command's ValidationError.
      class InputError extends Error {}
      Object.defineProperty(InputError, "name", { value: kind === "tool" ? "ToolInputError" : "ValidationError" });
      const fields = parsed.error.issues.map((i) => i.path.join(".") || "(input)").join(", ");
      throw new InputError(`${name} input does not match its schema (${fields}):\n${z.prettifyError(parsed.error)}`);
    }
    return await found.fn(parsed.data, context);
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
              log("session_open", { epoch: this.epoch, socket: this.socketPath, slots: this.slots, pid: process.pid,
                                    ready_ms: Math.round(performance.now()) });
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
      const iface = interfaceInfo();
      readyId = ++this.nextId;
      sock.write(wire.encodeFrame(wire.request("ready", {
        protocol: { name: wire.PROTOCOL_NAME, version: wire.PROTOCOL_VERSION },
        interface: iface,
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
    for (const running of this.calls.values()) running.context._cancel(reason);
  }

  async serve(connectTimeoutS: number): Promise<number> {
    let first = true;
    while (!this.stopping) {
      const sock = await this.connect(first ? connectTimeoutS : Number.POSITIVE_INFINITY);
      if (!sock) {
        if (this.stopping) break;
        log("no_socket", { path: this.socketPath, seconds: connectTimeoutS });
        return EXIT_NO_SOCKET;
      }
      first = false;
      const ok = await this.session(sock);
      if (!ok) return EXIT_NO_SOCKET;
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

// --- entry point ---

function args(argv: string[]): { mode: string; opts: Record<string, string> } {
  const [mode, ...rest] = argv;
  const opts: Record<string, string> = {
    bundle: process.env.MOTET_BUNDLE_DIR ?? "",
    "bundle-id": process.env.MOTET_WORKER_BUNDLE_ID ?? "",
    socket: process.env.MOTET_BUNDLE_SOCKET ?? "",
    slots: process.env.MOTET_BUNDLE_SLOTS ?? String(DEFAULT_SLOTS),
    "connect-timeout": String(CONNECT_TIMEOUT_S),
  };
  for (let i = 0; i < rest.length; i += 2) {
    if (rest[i].startsWith("--")) opts[rest[i].slice(2)] = rest[i + 1] ?? "";
  }
  return { mode: mode ?? "", opts };
}

export async function main(argv: string[]): Promise<number> {
  const { mode, opts } = args(argv);
  if (mode !== "serve" && mode !== "describe") {
    log("usage", { expected: "serve|describe" });
    return 2;
  }
  if (!opts.bundle) {
    log("no_bundle_dir");
    return 2;
  }
  interfaceFile = process.env.MOTET_BUNDLE_INTERFACE
    ?? path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../../src/motet_sdk/process/interface_v1.json");
  if (mode === "serve") tagOutput();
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
    return 0;
  }
  if (!opts.socket) {
    log("no_socket_path");
    return 2;
  }
  const names = [...registrations().keys()].filter((n) => n.startsWith(`${imported.namespace}.`));
  log("imported", { bundle: imported.bundleId, modules: imported.modules.length, names: names.length,
                    import_ms: Math.round(performance.now() - importStarted), since_start_ms: Math.round(performance.now()),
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
