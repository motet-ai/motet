// Motet TypeScript SDK - the motet context of a call.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// The `motet` argument a command, tool or event handler receives. Every
// helper is an upcall the seat's runtime answers, as in the Python SDK
// (motet_sdk/process/remote_context.py), and returns what the Python helper
// returns. Methods are camelCase; every key is snake_case, as the runtime,
// the Python SDK, workflows and the model name it. A helper's leading
// identifiers are positional (state.get(key), tools.execute(name, params));
// the rest are one options object, typed from the interface (<Method>Options
// in interface.ts). toWire puts the options the interface groups under
// kwargs inside kwargs and refuses a name the interface does not list.
// Results are the interface's own shapes, as the runtime sends them. The
// call's identity reads as the Python context's does (motet.task_id,
// motet.conversation_id).

import { CallCancelled, LockboxEntryUnavailable } from "./errors.ts";
import {
  FRAME, WIRE_NAMES, type UpcallName, type UpcallTypes,
} from "./interface.ts";

/** A person's Lockbox entry as given to a bundle's code for one use. Never put value in a result, an event or a log line. */
export interface LockboxEntry {
  entry: string;
  value: string;
  /** token (a pasted token) or sign_in (a sign-in's access token). */
  kind: string;
  /** The account the entry acts as at its service. */
  account: string;
  /** When the value expires (ISO, UTC), when the service says. */
  expires_at: string | null;
  /** The hosts this bundle's code may reach, as its config/exec.yaml declares them. */
  hosts: string[];
}

/** What the host gives a context: the session's requests and notifications. */
export interface Session {
  /** The bundle's namespace: an event kind without a dot is published under it. */
  readonly namespace: string;
  upcall(call: string, method: string, params: Record<string, unknown>): Promise<any>;
  upcallStream(call: string, method: string, params: Record<string, unknown>,
               onPart: (part: any, last: boolean) => void): Promise<any>;
  notify(call: string, method: string, params: Record<string, unknown>): void;
}

/** The call's identity, as the runtime sends it with the call. */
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

type Options<M extends UpcallName> = UpcallTypes[M]["options"];
type Result<M extends UpcallName> = UpcallTypes[M]["result"];
/** A helper's options: the method's, without the ones the helper takes positionally. */
type Rest<M extends UpcallName, K extends keyof Options<M> = never> = Omit<Options<M>, K>;

/** A composition target: a registered name, or a handle from command() or motet.commands.get. */
export type CommandTarget = string | { readonly name: string };

/** The params of method: the options under kwargs grouped there; undefined options are left out. */
export function toWire(method: UpcallName, options: Record<string, unknown>): Record<string, unknown> {
  const names = WIRE_NAMES[method] as Record<string, string>;
  const params: Record<string, unknown> = {};
  let kwargs: Record<string, unknown> | null = null;
  for (const [option, value] of Object.entries(options)) {
    const wireName = names[option];
    if (wireName === undefined) {
      const known = Object.keys(names).sort().join(", ") || "none";
      throw new TypeError(`${method} takes no option ${JSON.stringify(option)} (its options: ${known})`);
    }
    if (value === undefined) continue;
    if (wireName.startsWith("kwargs.")) {
      kwargs ??= {};
      kwargs[wireName.slice("kwargs.".length)] = value;
    } else {
      params[wireName] = value;
    }
  }
  if (Object.values(names).some((n) => n.startsWith("kwargs."))) params.kwargs = kwargs ?? {};
  return params;
}

/** The registered name of a composition target. */
export function commandName(target: CommandTarget): string {
  if (typeof target === "string" && target) return target;
  if (target && typeof target === "object" && typeof target.name === "string" && target.name) return target.name;
  throw new TypeError("a command is its registered name, a handle from command(), or one from motet.commands.get");
}

const LIFECYCLE_ENDINGS = ["_started", "_completed", "_failed"];
const STREAM_TTL_SECONDS = [60, 86400] as const;
const TOOL_OUTPUT_STREAMS = ["stdout", "stderr"] as const;

/** The kind a bundle in namespace publishes kind as; throws outside its namespace. */
export function namespacedKind(namespace: string, kind: unknown): string {
  const name = String(kind ?? "").trim();
  const owner = namespace.trim();
  if (!owner || owner === "core") return name;
  if (!name) throw new TypeError("motet.events.publish(): the event has no kind");
  if (LIFECYCLE_ENDINGS.some((e) => name.endsWith(e))) {
    throw new TypeError(`motet.events.publish(): ${JSON.stringify(name)} ends in ${LIFECYCLE_ENDINGS.join(", ")}, which name `
      + "a command's lifecycle; the platform publishes those. Name the event another way (e.g. order_done)");
  }
  if (!name.includes(".")) return `${owner}.${name}`;
  if (name.startsWith(`${owner}.`)) return name;
  throw new TypeError(`motet.events.publish(): a bundle in namespace ${JSON.stringify(owner)} publishes only ${owner}.* `
    + `events, and ${JSON.stringify(name)} is not one; publish a kind without a dot or under ${owner}.`);
}

/** The event as a call of tenant publishes it: the tenant stamped in; throws when it names another tenant. */
export function eventForTenant(event: Record<string, any>, tenant: string): Record<string, any> {
  const own = tenant.trim();
  const named = [event.tenant_id, event.data && typeof event.data === "object" ? event.data.tenant_id : undefined]
    .filter((t) => t !== undefined && t !== null && String(t).trim());
  for (const t of named) {
    if (String(t).trim().toLowerCase() === own.toLowerCase()) continue;
    throw new TypeError(own
      ? `motet.events.publish(): this command publishes as tenant ${JSON.stringify(own)}, and the event names tenant `
        + `${JSON.stringify(t)}; leave tenant_id out and the command's tenant is used`
      : `motet.events.publish(): this command has no tenant, and the event names tenant ${JSON.stringify(t)}; leave tenant_id out of the event`);
  }
  if (!own) return { ...event };
  if (event.data && typeof event.data === "object" && !Array.isArray(event.data)) return { ...event, data: { ...event.data, tenant_id: own } };
  return { ...event, tenant_id: own };
}

/** One events.observe subscription: an AsyncIterable of events that unsubscribes when the loop is left. */
export class Observation implements AsyncIterable<Record<string, any>> {
  subscription = "";
  /** Events the runtime dropped because this side read too slowly; known once the observation closed. */
  dropped = 0;
  private queue: Array<{ part: any; last: boolean }> = [];
  private waiter: (() => void) | null = null;
  private done = false;
  private readonly onClose: (subscription: string) => void;

  constructor(onClose: (subscription: string) => void) {
    this.onClose = onClose;
  }

  /** The host's: one streamed part. */
  push(part: any, last: boolean): void {
    this.queue.push({ part, last });
    this.waiter?.();
  }

  /** Unsubscribe; the iterator ends. */
  close(): void {
    if (this.done) return;
    this.done = true;
    if (this.subscription) this.onClose(this.subscription);
    this.push({ closed: true }, true);
  }

  async *[Symbol.asyncIterator](): AsyncGenerator<Record<string, any>> {
    try {
      for (;;) {
        while (!this.queue.length) await new Promise<void>((resolve) => (this.waiter = resolve));
        this.waiter = null;
        const { part, last } = this.queue.shift()!;
        if (part && typeof part.event === "object" && part.event !== null) yield part.event;
        if (part && part.closed) {
          this.dropped = Number(part.dropped ?? this.dropped);
          return;
        }
        if (last) return;
      }
    } finally {
      this.close();
    }
  }
}

/** The motet argument of one call. */
export class MotetContext {
  readonly call_id: string;
  readonly context: CallContext;
  /** Aborted when the runtime cancels the call (its deadline passed, or its caller cancelled). */
  readonly signal: AbortSignal;
  /** The metadata of the last do, join, apply, maybe or commands.run. */
  last_metadata: Record<string, unknown> | null = null;
  private readonly session: Session;
  private readonly abort = new AbortController();
  private cancelled = false;
  private readonly observations = new Set<Observation>();
  private readonly toolOutputText: Record<string, string> = { stdout: "", stderr: "" };

  constructor(session: Session, callId: string, context: CallContext) {
    this.session = session;
    this.call_id = callId;
    this.context = context;
    this.signal = this.abort.signal;
  }

  get task_id(): string { return this.context.task_id; }
  get command_id(): string { return this.context.command_id; }
  get conversation_id(): string { return this.context.conversation_id; }
  get tenant_id(): string { return this.context.tenant_id; }
  get principal_id(): string { return this.context.principal_id; }
  get project_id(): string { return this.context.project_id; }
  get bundle_id(): string { return this.context.bundle_id; }
  get metadata(): Record<string, unknown> { return { ...(this.context.metadata ?? {}) }; }
  get stream_key(): string { return this.context.stream_key ?? ""; }

  // --- the host's ---

  /** The runtime cancelled the call: abort the signal; later upcalls throw CallCancelled. */
  _cancel(reason: string): void {
    if (this.cancelled) return;
    this.cancelled = true;
    this.abort.abort(new CallCancelled("motet.bundle.Cancelled", `call ${this.call_id} was cancelled: ${reason}`));
    for (const o of this.observations) o.push({ closed: true }, true);
  }

  /** The call ended: close its observations and send the output still held. */
  _end(): void {
    for (const o of this.observations) o.close();
    this.observations.clear();
    this.flushToolOutput();
  }

  private refuseIfCancelled(): void {
    if (this.cancelled) throw new CallCancelled("motet.bundle.Cancelled", `call ${this.call_id} was cancelled`);
  }

  /** One upcall: options by their wire names, the call id added. */
  private async up<M extends UpcallName>(method: M, options: Options<M>): Promise<Result<M>> {
    this.refuseIfCancelled();
    return this.session.upcall(this.call_id, method, toWire(method, options as Record<string, unknown>));
  }

  private send<M extends UpcallName>(method: M, options: Options<M>): void {
    if (!this.cancelled) this.session.notify(this.call_id, method, toWire(method, options as Record<string, unknown>));
  }

  private noteMetadata(metadata: unknown): void {
    this.last_metadata = metadata && typeof metadata === "object" ? metadata as Record<string, unknown> : null;
  }

  // --- context ---

  /** True while the runtime replays a resumable body's completed waits. */
  async replaying(): Promise<boolean> {
    return Boolean((await this.up("context.replaying", {})).replaying);
  }

  resolveConversationId(explicitId?: string): string {
    return explicitId || this.conversation_id || "";
  }

  logFields(extra: Record<string, unknown> = {}): Record<string, unknown> {
    return { tenant_id: this.tenant_id, principal_id: this.principal_id, project_id: this.project_id,
             task_id: this.task_id, command_id: this.command_id, ...extra };
  }

  /** A structured log line in the seat's log, under this call. */
  log(level: "debug" | "info" | "warning" | "error", event: string, fields: Record<string, unknown> = {}): void {
    this.send("log", { level, event, fields });
  }

  /** A non-fatal warning the runtime copies onto the call's response. */
  addWarning(message: string): void {
    const text = String(message).trim();
    if (text) this.send("warning", { message: text });
  }

  // --- the bundle's state ---

  readonly state = {
    get: async (key: string, opts: Rest<"state.get", "key"> = {}): Promise<unknown> =>
      (await this.up("state.get", { key, scope: "project", ...opts })).value,
    set: async (key: string, value: unknown, opts: Rest<"state.set", "key" | "value"> = {}): Promise<boolean> =>
      Boolean((await this.up("state.set", { key, value, scope: "project", ...opts })).stored),
    delete: async (key: string, opts: Rest<"state.delete", "key"> = {}): Promise<boolean> =>
      Boolean((await this.up("state.delete", { key, scope: "project", ...opts })).deleted),
    keys: async (prefix = "", opts: Rest<"state.keys", "prefix"> = {}): Promise<string[]> =>
      [...(await this.up("state.keys", { prefix, scope: "project", ...opts })).keys],
  };

  // --- memory ---

  readonly memory = {
    store: async (text: string, opts: Rest<"memory.store", "text"> = {}) =>
      (await this.up("memory.store", { text, ...opts })).result,
    recall: async (opts: Options<"memory.recall"> = {}) =>
      (await this.up("memory.recall", { query: "", limit: 10, include_superseded: false, ...opts })).facts,
    forget: async (opts: Options<"memory.forget"> = {}) =>
      (await this.up("memory.forget", opts)).result,
  };

  // --- tools ---

  readonly tools = {
    get: async (name: string) => (await this.up("tools.get", { name })).tool,
    list: async () => (await this.up("tools.list", {})).tools,
    describe: async (name: string) => (await this.up("tools.describe", { name })).tool,
    /** Run a tool; a tool-level failure is the observation, only transport errors throw. */
    execute: async (name: string, params: Record<string, unknown> = {}, opts: Rest<"tools.execute", "name" | "params"> = {}) =>
      (await this.up("tools.execute", { name, params, ...opts })).result,
  };

  // --- agents, models, workflows ---

  readonly agents = {
    list: async (opts: Options<"agents.list"> = {}) => (await this.up("agents.list", opts)).agents,
    get: async (agentId: string) => (await this.up("agents.get", { agent_id: agentId })).agent,
    turn: async (agentId: string, messages: unknown[], opts: Rest<"agents.turn", "agent_id" | "messages"> = {}) =>
      (await this.up("agents.turn", { agent_id: agentId, messages, ...opts })).result,
  };

  readonly models = {
    list: async (opts: Options<"models.list"> = {}) => (await this.up("models.list", opts)).models,
    get: async (provider: string, name: string) => (await this.up("models.get", { provider, name })).model,
    infer: async (opts: Options<"models.infer">) => (await this.up("models.infer", opts)).result,
    stream: async (opts: Options<"models.stream">) => (await this.up("models.stream", opts)).result,
  };

  readonly workflows = {
    list: async () => [...(await this.up("workflows.list", {})).workflows],
    get: async (workflowId: string) => (await this.up("workflows.get", { workflow_id: workflowId })).workflow,
    run: async (workflowId: string, opts: Rest<"workflows.run", "workflow_id"> = {}) =>
      (await this.up("workflows.run", { workflow_id: workflowId, ...opts })).result,
    start: async (workflowId: string, opts: Rest<"workflows.start", "workflow_id"> = {}): Promise<string> =>
      String((await this.up("workflows.start", { workflow_id: workflowId, ...opts })).run_id),
    status: async (runId: string) => (await this.up("workflows.status", { run_id: runId })).status,
    cancel: async (runId: string, opts: Rest<"workflows.cancel", "run_id"> = {}) =>
      (await this.up("workflows.cancel", { run_id: runId, ...opts })).result,
  };

  // --- schedules, commands, conversations ---

  readonly schedules = {
    create: async (opts: Options<"schedules.create">) => (await this.up("schedules.create", opts)).result,
    list: async (opts: Options<"schedules.list"> = {}) => (await this.up("schedules.list", opts)).schedules,
    get: async (scheduleId: string, opts: Rest<"schedules.get", "schedule_id"> = {}) =>
      (await this.up("schedules.get", { schedule_id: scheduleId, ...opts })).schedule,
    suspend: async (scheduleId: string, opts: Rest<"schedules.suspend", "schedule_id"> = {}) =>
      (await this.up("schedules.suspend", { schedule_id: scheduleId, ...opts })).result,
    resume: async (scheduleId: string, opts: Rest<"schedules.resume", "schedule_id"> = {}) =>
      (await this.up("schedules.resume", { schedule_id: scheduleId, ...opts })).result,
    cancel: async (scheduleId: string, opts: Rest<"schedules.cancel", "schedule_id"> = {}) =>
      (await this.up("schedules.cancel", { schedule_id: scheduleId, ...opts })).result,
    delete: async (scheduleId: string, opts: Rest<"schedules.delete", "schedule_id"> = {}) =>
      (await this.up("schedules.delete", { schedule_id: scheduleId, ...opts })).result,
  };

  readonly commands = {
    list: async (opts: Options<"commands.list"> = {}) => [...(await this.up("commands.list", opts)).commands],
    /** A command's descriptor, which composition accepts as a target; null when there is none. */
    get: async (commandType: string) => (await this.up("commands.get", { command_type: commandType })).command,
    run: async (commandType: string, data: unknown = {}, opts: Rest<"commands.run", "command_type" | "data"> = {}) => {
      const result = await this.up("commands.run", { command_type: commandType, data: data ?? {}, ...opts });
      this.noteMetadata((result as { metadata?: unknown }).metadata);
      return result.result;
    },
  };

  readonly conversations = {
    list: async (opts: Options<"conversations.list"> = {}) =>
      (await this.up("conversations.list", { limit: 100, ...opts })).conversations,
    get: async (conversationId: string, opts: Rest<"conversations.get", "conversation_id"> = {}) =>
      (await this.up("conversations.get", { conversation_id: conversationId, page_size: 50, ...opts })).conversation,
    clear: async (conversationId: string) => (await this.up("conversations.clear", { conversation_id: conversationId })).result,
    register: async (conversationId: string, opts: Rest<"conversations.register", "conversation_id"> = {}) =>
      (await this.up("conversations.register", { conversation_id: conversationId, ...opts })).result,
    rename: async (conversationId: string, title: string) =>
      (await this.up("conversations.rename", { conversation_id: conversationId, title })).result,
    search: async (query: string, opts: Rest<"conversations.search", "query"> = {}) =>
      (await this.up("conversations.search", { query, limit: 5, include_current: false, include_older: false, ...opts })).result,
  };

  // --- vault ---

  readonly vault = {
    getCredential: async (credentialKey: string, opts: Rest<"vault.get_credential", "credential_key"> = {}) =>
      (await this.up("vault.get_credential", { credential_key: credentialKey, ...opts })).credential,
    storeCredential: async (credentialKey: string, credentialData: Record<string, unknown>,
                            opts: Rest<"vault.store_credential", "credential_key" | "credential_data"> = {}): Promise<boolean> =>
      Boolean((await this.up("vault.store_credential", { credential_key: credentialKey, credential_data: credentialData, ...opts })).stored),
    deleteCredential: async (credentialKey: string, opts: Rest<"vault.delete_credential", "credential_key"> = {}): Promise<boolean> =>
      Boolean((await this.up("vault.delete_credential", { credential_key: credentialKey, ...opts })).deleted),
    getSharedCredential: async (name: string, opts: Rest<"vault.get_shared_credential", "credential_key"> = {}) =>
      (await this.up("vault.get_shared_credential", { credential_key: name, ...opts })).credential,
    getApiKey: async (serviceName: string) => (await this.up("vault.get_api_key", { service_name: serviceName })).api_key,
    getBearerToken: async (serviceName: string) => (await this.up("vault.get_bearer_token", { service_name: serviceName })).token,
  };

  // --- lockbox ---

  readonly lockbox = {
    /**
     * The Lockbox entry of the person the call runs as, for this bundle: its value, the account it acts as
     * and when it expires. The manifest names the entry under permissions.entries, config/exec.yaml declares
     * the hosts the code reaches, and the person allowed the bundle in the project; otherwise it throws
     * (LockboxEntryUnavailable with the entry's state when the person has to connect, allow or reconnect, and
     * the scopes their sign-in lacks with needs_scopes).
     * Read it when you need it; nothing is kept between calls.
     */
    use: async (entry: string): Promise<LockboxEntry> => {
      const use = (await this.up("lockbox.use", { entry })).use;
      if (use.state !== "connected" || typeof use.value !== "string" || !use.value) {
        throw new LockboxEntryUnavailable(entry, String(use.state || "needs_connection"), String(use.reason ?? ""),
          (use.missing_scopes ?? []).map(String));
      }
      return {
        entry, value: use.value, kind: String(use.kind ?? ""), account: String(use.account ?? ""),
        expires_at: use.expires_at ?? null, hosts: [...(use.hosts ?? [])],
      };
    },
  };

  // --- events ---

  readonly events = {
    /** Publish on the tenant's event bus; fire and forget. A kind without a dot goes under the bundle's namespace. */
    publish: (event: Record<string, any>): void => this.publishEvent(event),
  };

  publishEvent(event: Record<string, any>): void {
    const kind = namespacedKind(this.session.namespace, event?.kind);
    this.send("events.publish", { event: eventForTenant({ ...event, kind }, this.tenant_id) });
  }

  /** Observe the tenant's events of these types while the loop runs: `for await (const e of await motet.observeEvents([...]))`. */
  async observeEvents(eventTypes: string[], opts: { priority?: number } = {}): Promise<Observation> {
    this.refuseIfCancelled();
    const observation = new Observation((subscription) => this.send("events.unobserve", { subscription }));
    const first = await this.session.upcallStream(this.call_id, "events.observe",
      toWire("events.observe", { event_types: [...new Set(eventTypes)].sort(), priority: opts.priority, window: FRAME.streamWindow }),
      (part, last) => observation.push(part, last));
    observation.subscription = String(first?.subscription ?? "");
    this.observations.add(observation);
    return observation;
  }

  // --- streams ---

  ensureStream(opts: { ttl_seconds?: number; stream_key?: string } = {}): void {
    const ttl = Math.min(Math.max(Math.trunc(opts.ttl_seconds ?? 3600), STREAM_TTL_SECONDS[0]), STREAM_TTL_SECONDS[1]);
    this.send("stream.ensure", { ttl_seconds: ttl, stream_key: opts.stream_key });
  }

  streamEvent(eventType: string, fields: Record<string, unknown> = {}, opts: { stream_key?: string } = {}): void {
    this.send("stream.event", { event_type: eventType, stream_key: opts.stream_key, fields });
  }

  streamToken(token: string, opts: { stream_key?: string } = {}): void {
    this.send("stream.token", { token: String(token), stream_key: opts.stream_key });
  }

  /** Live output of a tool call, shown as it runs; sent with the next flush or when the call ends. */
  toolOutput(text: string, stream: "stdout" | "stderr" = "stdout"): void {
    if (!TOOL_OUTPUT_STREAMS.includes(stream)) throw new TypeError(`stream must be stdout or stderr, not ${JSON.stringify(stream)}`);
    this.toolOutputText[stream] += String(text);
  }

  flushToolOutput(): void {
    for (const stream of TOOL_OUTPUT_STREAMS) {
      const text = this.toolOutputText[stream];
      this.toolOutputText[stream] = "";
      if (text) this.send("tool_output.send", { stream, text });
    }
  }

  // --- artifacts ---

  readonly artifacts = {
    put: async (payload: unknown, opts: Rest<"artifacts.put", "payload"> = {}): Promise<string> =>
      String((await this.up("artifacts.put", { payload, content_type: "application/json", kind: "unknown", ...opts } as Options<"artifacts.put">)).artifact_id),
    get: async (artifactId: string): Promise<unknown> => {
      const result = await this.up("artifacts.get", { artifact_id: artifactId });
      return result.present ? result.payload : null;
    },
    getRange: async (artifactId: string, start: number, end: number) =>
      (await this.up("artifacts.get_range", { artifact_id: artifactId, start: Math.trunc(start), end: Math.trunc(end) })).payload,
    getMetadata: async (artifactId: string) => (await this.up("artifacts.get_metadata", { artifact_id: artifactId })).metadata,
    updateMetadata: async (artifactId: string, metadataPatch: Record<string, unknown>) =>
      (await this.up("artifacts.update_metadata", { artifact_id: artifactId, metadata_patch: metadataPatch })).metadata,
    list: async (opts: Options<"artifacts.list"> = {}) =>
      (await this.up("artifacts.list", { limit: 50, offset: 0, ...opts })).artifacts,
    delete: async (artifactId: string): Promise<boolean> =>
      Boolean((await this.up("artifacts.delete", { artifact_id: artifactId })).deleted),
    findDerived: async (sourceArtifactId: string, kind: string) =>
      (await this.up("artifacts.find_derived", { source_artifact_id: sourceArtifactId, kind })).metadata,
  };

  // --- composition ---

  /** Run a command and return its data; a failure throws CommandExecutionError. */
  async do<O = unknown>(command: CommandTarget, data: unknown = {},
                        opts: Rest<"compose.do", "command" | "data"> = {}): Promise<O> {
    const result = await this.up("compose.do", { command: commandName(command), data: data ?? {}, suspend: false, ...opts });
    this.noteMetadata(result.metadata);
    return result.data as O;
  }

  /** Run several commands at once; their data in order. */
  async join(pairs: Array<[CommandTarget, unknown]>, opts: Rest<"compose.join", "commands"> = {}): Promise<unknown[]> {
    const commands = pairs.map((pair) => {
      if (!Array.isArray(pair) || pair.length !== 2) throw new TypeError("join takes [command, data] pairs");
      return { command: commandName(pair[0]), data: pair[1] ?? {} };
    });
    const result = await this.up("compose.join", { commands, fail_fast: false, suspend: false, ...opts });
    this.noteMetadata(result.metadata);
    return [...result.results];
  }

  /** Run one command on many inputs at once; the data of those that succeeded. */
  async apply<O = unknown>(command: CommandTarget, inputs: unknown[],
                           opts: Rest<"compose.apply", "command" | "inputs"> = {}): Promise<O[]> {
    const result = await this.up("compose.apply", {
      command: commandName(command), inputs: inputs.map((i) => i ?? {}), suspend: false, ...opts,
    });
    this.noteMetadata(result.metadata);
    return [...result.results] as O[];
  }

  /** Run a command; [data, null] when it succeeded, [null, error] when it failed. */
  async maybe<O = unknown>(command: CommandTarget, data: unknown = {},
                           opts: Rest<"compose.maybe", "command" | "data"> = {}): Promise<[O | null, Record<string, unknown> | null]> {
    const result = await this.up("compose.maybe", { command: commandName(command), data: data ?? {}, suspend: false, ...opts });
    this.noteMetadata(result.metadata);
    return [(result.data ?? null) as O | null, (result.error ?? null) as Record<string, unknown> | null];
  }

  /** Send commands without waiting; their command ids. */
  async dispatch(pairs: Array<[CommandTarget, unknown]>, opts: Rest<"compose.dispatch", "commands"> = {}): Promise<string[]> {
    const commands = pairs.map((pair) => {
      if (!Array.isArray(pair) || pair.length !== 2) throw new TypeError("dispatch takes [command, data] pairs");
      return { command: commandName(pair[0]), data: pair[1] ?? {} };
    });
    return [...(await this.up("compose.dispatch", { commands, ...opts })).command_ids];
  }
}
