// Motet TypeScript SDK spike - the remote MotetContext.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// The `motet` argument of one call: every helper is an upcall the runtime
// answers. Options are camelCase here and go out as the interface's
// snake_case names; an option left undefined is not sent, so a `kwargs`
// object holds only the named options (`additionalProperties: false`).
// Covers the spike's slice of motet_sdk/process/remote_context.py.

import { CallCancelled } from "./errors.ts";
import { STREAM_WINDOW } from "./wire.ts";
import type { Handle } from "./registry.ts";

export interface Session {
  upcall(call: string, method: string, params: Record<string, unknown>): Promise<any>;
  upcallStream(call: string, method: string, params: Record<string, unknown>,
               onPart: (part: any, last: boolean) => void): Promise<any>;
  notify(call: string, method: string, params: Record<string, unknown>): void;
}

export type StateScope = "namespace" | "project" | "user" | "conversation";

export interface CallContext {
  task_id: string;
  command_id: string;
  conversation_id: string;
  tenant_id: string;
  principal_id: string;
  project_id: string;
  bundle_id: string;
  metadata?: Record<string, unknown>;
  stream_key?: string;
}

/** One events.observe subscription: an AsyncIterable of events that sends events.unobserve when left. */
export class Observation implements AsyncIterable<Record<string, any>> {
  subscription = "";
  dropped = 0;
  private queue: Array<{ part: any; last: boolean }> = [];
  private waiter: (() => void) | null = null;
  private done = false;
  private readonly motet: MotetContext;

  constructor(motet: MotetContext) {
    this.motet = motet;
  }

  onPart(part: any, last: boolean): void {
    this.queue.push({ part, last });
    this.waiter?.();
  }

  close(): void {
    if (this.subscription && !this.done) {
      this.done = true;
      this.motet._notify("events.unobserve", { subscription: this.subscription });
    }
    this.onPart({ closed: true }, true);
  }

  async *[Symbol.asyncIterator](): AsyncGenerator<Record<string, any>> {
    try {
      for (;;) {
        while (!this.queue.length) await new Promise<void>((r) => (this.waiter = r));
        this.waiter = null;
        const { part, last } = this.queue.shift()!;
        if (part && typeof part.event === "object") yield part.event;
        if (part && part.closed) {
          this.dropped = Number(part.dropped ?? 0);
          this.done = true;
          return;
        }
        if (last) return;
      }
    } finally {
      this.close();
    }
  }
}

export class MotetContext {
  readonly callId: string;
  readonly context: CallContext;
  /** Aborted when the runtime cancels the call (deadline or caller). */
  readonly signal: AbortSignal;
  private readonly session: Session;
  private readonly abort = new AbortController();
  private cancelled = false;
  private observations = new Set<Observation>();
  lastMetadata: Record<string, unknown> | null = null;

  constructor(session: Session, callId: string, context: CallContext) {
    this.session = session;
    this.callId = callId;
    this.context = context;
    this.signal = this.abort.signal;
  }

  get commandId(): string { return this.context.command_id; }
  get taskId(): string { return this.context.task_id; }
  get conversationId(): string { return this.context.conversation_id; }
  get tenantId(): string { return this.context.tenant_id; }
  get principalId(): string { return this.context.principal_id; }
  get projectId(): string { return this.context.project_id; }
  get bundleId(): string { return this.context.bundle_id; }

  // --- the session (the host's) ---

  _cancel(reason: string): void {
    this.cancelled = true;
    this.abort.abort(new CallCancelled("motet.bundle.Cancelled", `call ${this.callId} was cancelled: ${reason}`));
  }

  _end(): void {
    for (const o of this.observations) o.close();
    this.observations.clear();
  }

  private up(method: string, params: Record<string, unknown>): Promise<any> {
    if (this.cancelled) return Promise.reject(new CallCancelled("motet.bundle.Cancelled", `call ${this.callId} was cancelled`));
    return this.session.upcall(this.callId, method, params);
  }

  _notify(method: string, params: Record<string, unknown>): void {
    if (!this.cancelled) this.session.notify(this.callId, method, params);
  }

  // --- helpers ---

  replaying(): Promise<boolean> {
    return this.up("context.replaying", {}).then((r) => Boolean(r.replaying));
  }

  readonly state = {
    get: async (key: string, opts: { scope?: StateScope } = {}): Promise<unknown> =>
      (await this.up("state.get", { key, scope: opts.scope })).value,
    set: async (key: string, value: unknown,
                opts: { scope?: StateScope; ttlSeconds?: number; ifAbsent?: boolean } = {}): Promise<boolean> =>
      (await this.up("state.set", { key, value, scope: opts.scope, ttl_seconds: opts.ttlSeconds, if_absent: opts.ifAbsent })).stored,
    delete: async (key: string, opts: { scope?: StateScope } = {}): Promise<boolean> =>
      (await this.up("state.delete", { key, scope: opts.scope })).deleted,
    keys: async (prefix = "", opts: { scope?: StateScope } = {}): Promise<string[]> =>
      (await this.up("state.keys", { prefix, scope: opts.scope })).keys,
  };

  readonly models = {
    infer: async (req: {
      provider: string; modelName: string; messages: unknown[];
      temperature?: number; maxTokens?: number; stop?: unknown; enableThinking?: boolean;
      reasoningEffort?: string; tools?: unknown[]; modelSettings?: Record<string, unknown>;
    }): Promise<any> =>
      (await this.up("models.infer", {
        provider: req.provider, model_name: req.modelName, messages: req.messages,
        kwargs: {
          temperature: req.temperature, max_tokens: req.maxTokens, stop: req.stop, enable_thinking: req.enableThinking,
          reasoning_effort: req.reasoningEffort, tools: req.tools, model_settings: req.modelSettings,
        },
      })).result,
  };

  readonly events = {
    /** Fire and forget, as in Python: the runtime stamps and routes it. */
    publish: (event: { kind: string; data?: Record<string, unknown> }): void => this._notify("events.publish", { event }),
  };

  /** A streamed upcall: the runtime's filter by type lets events through until the observation closes. */
  async observeEvents(eventTypes: string[], opts: { priority?: number } = {}): Promise<Observation> {
    if (this.cancelled) throw new CallCancelled("motet.bundle.Cancelled", `call ${this.callId} was cancelled`);
    const observation = new Observation(this);
    const first = await this.session.upcallStream(this.callId, "events.observe",
      { event_types: [...eventTypes].sort(), priority: opts.priority, window: STREAM_WINDOW },
      (part, last) => observation.onPart(part, last));
    observation.subscription = String(first?.subscription ?? "");
    this.observations.add(observation);
    return observation;
  }

  readonly artifacts = {
    put: async (payload: unknown, opts: { contentType?: string; kind?: string; metadata?: Record<string, unknown>; ttlSeconds?: number } = {}): Promise<string> =>
      (await this.up("artifacts.put", { payload, content_type: opts.contentType, kind: opts.kind, metadata: opts.metadata,
                                        ttl_seconds: opts.ttlSeconds })).artifact_id,
    get: async (artifactId: string): Promise<unknown> => {
      const r = await this.up("artifacts.get", { artifact_id: artifactId });
      return r.present ? r.payload : null;
    },
    getRange: async (artifactId: string, start: number, end: number): Promise<Uint8Array> =>
      (await this.up("artifacts.get_range", { artifact_id: artifactId, start, end })).payload,
  };

  // --- composition ---

  async do<O = unknown>(command: Handle<any, O> | string, data: unknown = {}, opts: { suspend?: boolean } = {}): Promise<O> {
    const name = typeof command === "string" ? command : command.name;
    const r = await this.up("compose.do", { command: name, data, suspend: Boolean(opts.suspend) });
    this.lastMetadata = r.metadata ?? null;
    return r.data as O;
  }

  async maybe<O = unknown>(command: Handle<any, O> | string, data: unknown = {}, opts: { suspend?: boolean } = {}): Promise<[O | null, any]> {
    const name = typeof command === "string" ? command : command.name;
    const r = await this.up("compose.maybe", { command: name, data, suspend: Boolean(opts.suspend) });
    this.lastMetadata = r.metadata ?? null;
    return [r.data as O | null, r.error ?? null];
  }

  log(level: "debug" | "info" | "warning" | "error", event: string, fields: Record<string, unknown> = {}): void {
    this.session.notify(this.callId, "log", { level, event, fields });
  }
}
