// Motet TypeScript SDK - a motet context for a bundle's unit tests.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// createMockContext() is a MotetContext whose upcalls never leave the
// process: in-memory state, facts and artifacts, the bundle's own commands
// and tools (the ones registered in this process, or the stubs a test passes)
// behind composition and tools.execute, and a stub model. It records every
// upcall and notification, and what the call published, streamed, logged and
// warned. publishEvent follows the runtime's event rules (the kind under the
// bundle's namespace, the call's tenant stamped in). A method it has no fake
// for throws, naming the answers option that stands in for it. The Python
// SDK's counterpart is motet_sdk.testing.MockMotetContext; for a run with
// the seat's permission policy and every message checked against the
// interface, use motet bundle run.
//
// runResumeCheck() runs a resumable command the way the runtime runs it:
// every do / join / apply / maybe with suspend: true completes its children,
// ends the slice (CallSuspended) and re-enters the body from the top against
// the recorded answers. It fails when re-entry calls in another order, or
// when the body catches the suspension and goes on (rethrow it:
// isControlError). Its Python counterpart is motet_sdk.run_resume_check.
//
//   import { createMockContext, runRegistered, runResumeCheck } from "@motet/sdk/testing";
//   const motet = createMockContext({ namespace: "shop" });
//   const out = await runRegistered(formatTable, { rows: [["a"]] }, motet);
//   const report = await runResumeCheck(research, { topic: "x" }, { commands: { fetch_page: () => ({ text: "..." }) } });
//   report.resume_count;   // one per suspended wait

import { randomUUID } from "node:crypto";

import { MotetContext, type CallContext, type Session } from "./context.ts";
import { CallSuspended, HelperError } from "./errors.ts";
import type { MemoryFact, MemoryForgetResult, MemoryRecallResult, MemoryStoreResult } from "./interface.ts";
import { registrations, type CommandSpec, type Handle, type ToolSpec } from "./registry.ts";

type Fn = (input: any, motet: MotetContext) => unknown;
type Answer = ((params: Record<string, any>) => unknown) | Record<string, unknown> | unknown[] | string | number | boolean | null;

export interface MockOptions {
  /** The bundle's namespace: registered commands and tools under it are reachable by name; event kinds go under it. */
  namespace?: string;
  tenant_id?: string;
  principal_id?: string;
  project_id?: string;
  conversation_id?: string;
  bundle_id?: string;
  /** The state the mock starts with, by key (project scope). */
  state?: Record<string, unknown>;
  /** Commands composition reaches, by name, in place of the registered ones. */
  commands?: Record<string, Fn>;
  /** Tools tools.execute reaches, by name, in place of the registered ones. */
  tools?: Record<string, Fn>;
  /** The model's answer to models.infer and models.stream; the default is a fixed stub reply. */
  model?: (params: Record<string, any>) => unknown;
  /** An answer for any upcall, by method (a value, or a function of the wire params). */
  answers?: Record<string, Answer>;
}

export interface Recorded {
  method: string;
  params: Record<string, any>;
}

/** What a mock call recorded, beside the context itself. */
export interface MockRecord {
  readonly upcalls: Recorded[];
  readonly published: Array<Record<string, any>>;
  readonly warnings: string[];
  readonly logs: Array<{ level: string; event: string; fields: Record<string, unknown> }>;
  readonly tokens: string[];
  readonly stream_events: Array<{ event_type: string; fields: Record<string, unknown> }>;
  readonly tool_output: Array<{ stream: string; text: string }>;
  /** The state now, as `<scope>:<key>` -> value. */
  readonly state: Map<string, unknown>;
}

export type MockMotetContext = MotetContext & { readonly mock: MockRecord };

const STUB_REPLY = "This is the mock model's reply.";

function nowIso(): string {
  return new Date().toISOString();
}

class MockSession implements Session {
  readonly namespace: string;
  readonly record: MockRecord;
  private readonly opts: MockOptions;
  private readonly facts: MemoryFact[] = [];
  private readonly artifacts = new Map<string, { payload: unknown; meta: Record<string, any> }>();
  private readonly context: CallContext;

  constructor(opts: MockOptions, context: CallContext) {
    this.opts = opts;
    this.namespace = opts.namespace ?? "";
    this.context = context;
    const state = new Map<string, unknown>();
    for (const [key, value] of Object.entries(opts.state ?? {})) state.set(`project:${key}`, value);
    this.record = { upcalls: [], published: [], warnings: [], logs: [], tokens: [], stream_events: [], tool_output: [], state };
  }

  async upcall(_call: string, method: string, params: Record<string, any>): Promise<any> {
    this.record.upcalls.push({ method, params });
    const answers = this.opts.answers ?? {};
    if (method in answers) {
      const answer = answers[method];
      return typeof answer === "function" ? await (answer as (p: Record<string, any>) => unknown)(params) : answer;
    }
    return this.fake(method, params);
  }

  async upcallStream(call: string, method: string, params: Record<string, any>,
                     onPart: (part: any, last: boolean) => void): Promise<any> {
    const first = await this.upcall(call, method, params);
    if (method === "events.observe") queueMicrotask(() => onPart({ closed: true, dropped: 0 }, true));
    return first ?? { subscription: randomUUID() };
  }

  notify(_call: string, method: string, params: Record<string, any>): void {
    this.record.upcalls.push({ method, params });
    switch (method) {
      case "events.publish":
        this.record.published.push({ ...params.event, event_id: randomUUID().replaceAll("-", "") });
        return;
      case "warning":
        this.record.warnings.push(String(params.message));
        return;
      case "log":
        this.record.logs.push({ level: params.level, event: params.event, fields: params.fields ?? {} });
        return;
      case "stream.token":
        this.record.tokens.push(String(params.token));
        return;
      case "stream.event":
        this.record.stream_events.push({ event_type: params.event_type, fields: params.fields ?? {} });
        return;
      case "tool_output.send":
        this.record.tool_output.push({ stream: params.stream ?? "stdout", text: params.text ?? "" });
        return;
      default:
    }
  }

  private find(name: string, kind: "command" | "tool"): Fn | null {
    const stubs = kind === "command" ? this.opts.commands : this.opts.tools;
    if (stubs && name in stubs) return stubs[name];
    const found = registrations().get(name);
    if (!found || found.kind !== kind) return null;
    const spec = found.spec as CommandSpec<any> | ToolSpec<any>;
    return (input, motet) => found.fn(spec.input.parse(input ?? {}), motet);
  }

  private async run(name: string, data: unknown, kind: "command" | "tool"): Promise<unknown> {
    const fn = this.find(name, kind);
    if (!fn) throw new HelperError("motet.bundle.HelperError", `the mock has no ${kind} ${JSON.stringify(name)}; register it or pass ${kind === "command" ? "commands" : "tools"}: { ${JSON.stringify(name)}: fn }`, { exception: "LookupError" });
    const child = new MotetContext(this, randomUUID(), { ...this.context, command_id: randomUUID() });
    return fn(data, child);
  }

  private async runEnvelope(name: string, data: unknown): Promise<{ data: unknown; error: Record<string, unknown> | null }> {
    try {
      return { data: await this.run(name, data, "command"), error: null };
    } catch (err) {
      const e = err as Error;
      return { data: null, error: { type: e?.name ?? "Error", message: e?.message ?? String(err), command_type: name } };
    }
  }

  private fail(name: string, error: Record<string, unknown>): never {
    throw new HelperError("motet.bundle.HelperError", `${name} failed: ${error.message}`, error);
  }

  private async fake(method: string, p: Record<string, any>): Promise<any> {
    const state = this.record.state;
    const key = `${p.scope ?? "project"}:${p.key}`;
    switch (method) {
      case "context.replaying":
        return { replaying: false };
      case "state.get":
        return { value: state.has(key) ? state.get(key) : null };
      case "state.set":
        if (p.if_absent && state.has(key)) return { stored: false };
        state.set(key, p.value);
        return { stored: true };
      case "state.delete":
        return { deleted: state.delete(key) };
      case "state.keys": {
        const prefix = `${p.scope ?? "project"}:${p.prefix ?? ""}`;
        return { keys: [...state.keys()].filter((k) => k.startsWith(prefix)).map((k) => k.slice(k.indexOf(":") + 1)).sort() };
      }
      case "memory.store": {
        const id = randomUUID();
        this.facts.push({ id, text: String(p.text), kind: p.kind ?? "knowledge", subject: p.subject ?? null, source: "bundle",
                          owner: "you", bundle: this.namespace || null, status: "current", conflicts_with: [],
                          valid_from: nowIso(), valid_to: null, superseded_by: null, relevance: null });
        return { result: { id, stored: true, status: "current", superseded: [], duplicate_of: null } } satisfies MemoryStoreResult;
      }
      case "memory.recall": {
        const words = String(p.query ?? "").toLowerCase().split(/\s+/).filter(Boolean);
        const hits = this.facts.filter((f) => !words.length || words.some((w) => String(f.text).toLowerCase().includes(w)));
        return { facts: [...hits].reverse().slice(0, p.limit ?? 10) } satisfies MemoryRecallResult;
      }
      case "memory.forget": {
        const ids = new Set<string>(p.memory_ids ?? []);
        const forgotten = this.facts.filter((f) => ids.has(f.id)).map((f) => ({ id: f.id, text: f.text }));
        for (let i = this.facts.length - 1; i >= 0; i -= 1) if (ids.has(this.facts[i].id)) this.facts.splice(i, 1);
        return { result: { forgotten, cascaded: [], candidates: [] } } satisfies MemoryForgetResult;
      }
      case "compose.do": {
        const out = await this.runEnvelope(p.command, p.data);
        if (out.error) this.fail(p.command, out.error);
        return { data: out.data, metadata: null };
      }
      case "compose.maybe":
        return { ...(await this.runEnvelope(p.command, p.data)), metadata: null };
      case "commands.run": {
        const out = await this.runEnvelope(p.command_type, p.data);
        if (out.error) this.fail(p.command_type, out.error);
        return { result: out.data, metadata: null };
      }
      case "compose.join": {
        const outs = await Promise.all((p.commands ?? []).map((c: any) => this.runEnvelope(c.command, c.data)));
        const failed = outs.find((o) => o.error);
        if (failed) this.fail("join", failed.error!);
        return { results: outs.map((o) => o.data), metadata: null };
      }
      case "compose.apply": {
        const outs = await Promise.all((p.inputs ?? []).map((i: unknown) => this.runEnvelope(p.command, i)));
        return { results: outs.filter((o) => !o.error).map((o) => o.data), metadata: null };
      }
      case "compose.dispatch":
        for (const c of p.commands ?? []) void this.runEnvelope(c.command, c.data);
        return { command_ids: (p.commands ?? []).map(() => randomUUID()) };
      case "tools.execute": {
        const result = await this.run(p.name, p.params, "tool");
        return { result: result && typeof result === "object" ? result : { result } };
      }
      case "tools.list":
        return { tools: [...registrations().values()].filter((r) => r.kind === "tool").map((r) => ({ name: r.name, description: (r.spec as ToolSpec<any>).description })) };
      case "commands.list":
        return { commands: [...registrations().values()].filter((r) => r.kind === "command" && (!p.bundle_id || r.name.startsWith(`${this.namespace}.`))).map((r) => r.name).sort() };
      case "models.infer":
      case "models.stream": {
        const reply = this.opts.model ? await this.opts.model(p) : { content: STUB_REPLY, provider: p.provider, model_name: p.model_name };
        return { result: reply };
      }
      case "models.list":
        return { models: [{ provider: "mock", name: "mock" }] };
      case "artifacts.put": {
        const id = randomUUID();
        const size = p.payload instanceof Uint8Array ? p.payload.byteLength : JSON.stringify(p.payload ?? null).length;
        this.artifacts.set(id, { payload: p.payload, meta: { artifact_id: id, content_type: p.content_type ?? "application/json",
          kind: p.kind ?? "unknown", metadata: p.metadata ?? {}, size_bytes: size, created_at: nowIso(),
          source_artifact_id: p.source_artifact_id ?? null } });
        return { artifact_id: id };
      }
      case "artifacts.get": {
        const found = this.artifacts.get(p.artifact_id);
        return found ? { present: true, payload: found.payload } : { present: false, payload: null };
      }
      case "artifacts.get_range": {
        const found = this.artifacts.get(p.artifact_id);
        const payload = found?.payload;
        const bytes = payload instanceof Uint8Array ? payload : new TextEncoder().encode(typeof payload === "string" ? payload : JSON.stringify(payload ?? null));
        return { payload: found ? bytes.slice(p.start, p.end) : null };
      }
      case "artifacts.get_metadata":
        return { metadata: this.artifacts.get(p.artifact_id)?.meta ?? null };
      case "artifacts.update_metadata": {
        const found = this.artifacts.get(p.artifact_id);
        if (found) found.meta = { ...found.meta, metadata: { ...found.meta.metadata, ...(p.metadata_patch ?? {}) } };
        return { metadata: found?.meta ?? null };
      }
      case "artifacts.list":
        return { artifacts: [...this.artifacts.values()].map((a) => a.meta).filter((m) => !p.kind || m.kind === p.kind).slice(p.offset ?? 0, (p.offset ?? 0) + (p.limit ?? 50)) };
      case "artifacts.delete":
        return { deleted: this.artifacts.delete(p.artifact_id) };
      case "events.observe":
        return { subscription: randomUUID() };
      default:
        throw new HelperError("motet.bundle.HelperError",
          `the mock context has no fake for ${method}; pass answers: { ${JSON.stringify(method)}: <result or (params) => result> }`,
          { exception: "NotImplementedError" });
    }
  }
}

/** A motet context for a unit test: in-process fakes behind every upcall, everything recorded on `motet.mock`. */
export function createMockContext(opts: MockOptions = {}): MockMotetContext {
  const namespace = opts.namespace ?? "";
  const context: CallContext = {
    task_id: "mock-task", command_id: "mock-command", conversation_id: opts.conversation_id ?? "mock-conversation",
    tenant_id: opts.tenant_id ?? "mock-tenant", principal_id: opts.principal_id ?? "mock-user",
    project_id: opts.project_id ?? "default", bundle_id: opts.bundle_id ?? namespace,
  };
  const session = new MockSession(opts, context);
  const motet = new MotetContext(session, "mock-call", context) as MockMotetContext;
  Object.defineProperty(motet, "mock", { value: session.record, enumerable: false });
  return motet;
}

/** Run a registered command or tool's function with its input validated, as the host would, on a mock context. */
export async function runRegistered<I, O>(handle: Handle<any, O> | string, input: I,
                                          motet: MotetContext = createMockContext()): Promise<O> {
  const name = typeof handle === "string" ? handle : handle.name;
  const found = registrations().get(name);
  if (!found || found.kind === "handler") throw new Error(`no command or tool ${JSON.stringify(name)} is registered`);
  const spec = found.spec as CommandSpec<any> | ToolSpec<any>;
  try {
    return await found.fn(spec.input.parse(input ?? {}), motet) as O;
  } finally {
    motet._end(); // the call ends as the host ends it: tool output sent, observations closed
  }
}

/** A resumable command broke the re-entry contract (runResumeCheck). */
export class ResumeCheckError extends Error {
  override name = "ResumeCheckError";
}

export interface ResumeCheckOptions extends MockOptions {
  /** Re-entries allowed before the check calls it an endless suspend loop (default 50). */
  max_resumes?: number;
}

export interface ResumeCheckReport<O = unknown> {
  /** Suspended waits forced through a re-entry (one per suspend: true call reached live). */
  resume_count: number;
  /** Composition calls recorded. */
  journal_entries: number;
  /** Children run, each once however many re-entries replayed it. */
  child_executions: number;
  /** What the last re-entry returned. */
  result: O;
}

type Outcome = { ok: true; value: unknown } | { ok: false; error: unknown };

function compositionLabel(method: string, p: Record<string, any>): string {
  if (method === "compose.join" || method === "compose.dispatch") {
    return (p.commands ?? []).map((c: any) => String(c?.command ?? "")).join("+");
  }
  return String(p.command ?? "");
}

function childCount(method: string, p: Record<string, any>): number {
  if (method === "compose.join" || method === "compose.dispatch") return (p.commands ?? []).length;
  if (method === "compose.apply") return (p.inputs ?? []).length;
  return 1;
}

/** The mock session with the runtime's journal: composition calls recorded once and replayed on re-entry. */
class ResumeSession extends MockSession {
  readonly journal: Array<{ method: string; label: string; outcome: Outcome }> = [];
  cursor = 0;
  loaded = 0;
  childExecutions = 0;
  suspendedAt = -1;

  begin(): void {
    this.cursor = 0;
    this.loaded = this.journal.length;
    this.suspendedAt = -1;
  }

  override async upcall(call: string, method: string, params: Record<string, any>): Promise<any> {
    if (method === "context.replaying") {
      this.record.upcalls.push({ method, params });
      return { replaying: this.cursor < this.loaded };
    }
    if (!method.startsWith("compose.")) return super.upcall(call, method, params);
    const label = compositionLabel(method, params);
    const index = this.cursor;
    this.cursor += 1;
    const recorded = this.journal[index];
    if (recorded) {
      if (recorded.method !== method || recorded.label !== label) {
        throw new ResumeCheckError(`journal mismatch at call #${index}: recorded ${recorded.method} ${recorded.label}, `
          + `re-entry called ${method} ${label}. The order of composition calls must be the same on every re-entry `
          + "(no branching on the clock, randomness or state the journal does not hold)");
      }
      this.record.upcalls.push({ method, params });
      if (recorded.outcome.ok) return recorded.outcome.value;
      throw recorded.outcome.error;
    }
    this.childExecutions += childCount(method, params);
    let outcome: Outcome;
    try {
      outcome = { ok: true, value: await super.upcall(call, method, params) };
    } catch (error) {
      outcome = { ok: false, error };
    }
    this.journal.push({ method, label, outcome });
    if (params.suspend === true && method !== "compose.dispatch") {
      this.suspendedAt = index;
      throw new CallSuspended();
    }
    if (outcome.ok) return outcome.value;
    throw outcome.error;
  }
}

/**
 * Run a resumable command through every suspension it reaches, re-entering it from the top each time.
 *
 * Children run on the mock (the registered commands, or `commands` stubs), each once. Throws ResumeCheckError
 * when a re-entry calls in another order, when the body goes on after its wait suspended, or after `max_resumes`.
 */
export async function runResumeCheck<I, O>(handle: Handle<any, O> | string, input: I,
                                           opts: ResumeCheckOptions = {}): Promise<ResumeCheckReport<O>> {
  const name = typeof handle === "string" ? handle : handle.name;
  const found = registrations().get(name);
  if (!found || found.kind !== "command") throw new Error(`no command ${JSON.stringify(name)} is registered`);
  const spec = found.spec as CommandSpec<any>;
  const namespace = opts.namespace ?? "";
  const context: CallContext = {
    task_id: "resume-check-task", command_id: "resume-check-command", conversation_id: opts.conversation_id ?? "mock-conversation",
    tenant_id: opts.tenant_id ?? "mock-tenant", principal_id: opts.principal_id ?? "mock-user",
    project_id: opts.project_id ?? "default", bundle_id: opts.bundle_id ?? namespace,
  };
  const session = new ResumeSession(opts, context);
  const data = spec.input.parse(input ?? {});
  const maxResumes = opts.max_resumes ?? 50;
  for (let resumes = 0; resumes <= maxResumes; resumes += 1) {
    session.begin();
    const motet = new MotetContext(session, `resume-check-${resumes}`, context);
    let result: unknown;
    try {
      result = await found.fn(data, motet);
    } catch (error) {
      if (error instanceof CallSuspended && session.suspendedAt >= 0) continue;
      if (session.suspendedAt >= 0) {
        throw new ResumeCheckError(`call #${session.suspendedAt} suspended, but the body threw ${(error as Error)?.name ?? "an error"} `
          + "instead: a catch around the wait must rethrow it (if (isControlError(e)) throw e)");
      }
      throw error;
    } finally {
      motet._end();
    }
    if (session.suspendedAt >= 0) {
      throw new ResumeCheckError(`call #${session.suspendedAt} suspended, but the body went on and returned: a catch around `
        + "the wait swallowed CallSuspended; rethrow it (if (isControlError(e)) throw e)");
    }
    if (!spec.resumable && resumes > 0) {
      throw new ResumeCheckError(`${name} suspended but is not resumable: set resumable: true in its spec`);
    }
    return { resume_count: resumes, journal_entries: session.journal.length, child_executions: session.childExecutions,
             result: result as O };
  }
  throw new ResumeCheckError(`${name} did not finish within ${maxResumes} re-entries: an endless suspend loop?`);
}
