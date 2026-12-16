// Motet TypeScript SDK - command, tool and event handler registration.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// command(spec, fn), tool(spec, fn) and handler(spec, fn) register on import,
// as the Python SDK's @motet.command, @motet.tool and @motet.on do: the host
// imports each module under commands/ and tools/ with the bundle's namespace
// active, so a command named format_table registers as
// <namespace>.format_table (as format_table when a test imports the module
// itself, with no namespace active). command and tool return a handle that
// composition accepts (motet.do(handle, data)), typed by the Zod input and
// the function's result. A spec's keys are snake_case, the descriptor's own
// names (timeout_seconds, expose_to_agents), as every key the SDK takes is.

import type { z } from "zod";

import type { MotetContext } from "./context.ts";

export interface CommandSpec<I extends z.ZodType> {
  /** The name under the bundle's namespace: lower case letters, digits and underscores. */
  name: string;
  description: string;
  /** The data's schema; the host validates each call's data with it. */
  input: I;
  timeout_seconds?: number;
  priority?: number;
  /** The body may suspend its waits (do / join / apply / maybe with suspend: true) and re-enters from the top. */
  resumable?: boolean;
  streaming_enabled?: boolean;
  stream_key?: string;
  /** A short label the activity view shows while the command runs. */
  activity?: string;
}

export interface ToolSpec<I extends z.ZodType> {
  name: string;
  /** What the tool does, when to use it and what it returns: the model reads it. */
  description: string;
  input: I;
  category?: string;
  keywords?: string[];
  presentation?: Record<string, unknown>;
  timeout_seconds?: number;
  priority?: number;
  expose_to_agents?: boolean;
}

export interface HandlerSpec<E extends z.ZodType | undefined = undefined> {
  name: string;
  /** The event kinds it receives, e.g. core.tool_execution_completed or shop.order_* (globs within one namespace). */
  events: string[];
  /** Field conditions on the event's data (or provenance.<field>): text equality, a glob, or a list of values. */
  where?: Record<string, unknown>;
  /** The most events one call receives (default 10). */
  batch?: number;
  /** How long the oldest waiting event waits for a fuller batch (default 0). */
  window_seconds?: number;
  /** The principal it runs as: the bundle's name (the default) or a name under <bundle>/ the manifest lists. */
  run_as?: string;
  /** How many of its batches may run at once (default 1). */
  concurrency?: number;
  /** The catalog event model the runtime describes its events with (default MotetEvent). */
  event_model?: string;
  /** A schema each delivered event is validated with. */
  event?: E;
}

/** The events one handler call receives, in stream order. */
export interface EventBatch<T> extends Iterable<T> {
  readonly events: T[];
  readonly event_ids: string[];
  readonly handler_id: string;
  readonly handler: string;
  readonly attempt: number;
  readonly length: number;
}

export type Kind = "command" | "tool" | "handler";

export interface Registered {
  kind: Kind;
  name: string;
  spec: CommandSpec<z.ZodType> | ToolSpec<z.ZodType> | HandlerSpec<z.ZodType | undefined>;
  fn: (input: any, motet: MotetContext) => unknown;
}

/** A registered command or tool, which composition accepts in place of its name. */
export interface Handle<I extends z.ZodType, O> {
  readonly name: string;
  readonly kind: "command" | "tool";
  /** Types only: the handle's input and output, for motet.do's typing. */
  readonly __types?: { input: z.input<I>; output: O };
}

const registered = new Map<string, Registered>();
let activeNamespace = "";
const NAME = /^[a-z0-9_]+$/;

/** The host's: names registered from now on go under namespace ("" stops registration). */
export function setActiveNamespace(namespace: string): void {
  activeNamespace = namespace;
}

/** Everything registered so far, by registered name. */
export function registrations(): ReadonlyMap<string, Registered> {
  return registered;
}

/** Tests': forget every registration. */
export function clearRegistrations(): void {
  registered.clear();
}

function register(kind: Kind, name: string, spec: Registered["spec"], fn: Registered["fn"]): string {
  if (!NAME.test(name)) throw new Error(`${name}: a name is lower case letters, digits and underscores`);
  if (kind !== "handler" && !String((spec as { description?: string }).description ?? "").trim()) {
    throw new Error(`${name}: a ${kind} needs a description`);
  }
  // Outside the host's import (a unit test importing the module) there is no namespace: the bare name, as in Python.
  const qualified = activeNamespace ? `${activeNamespace}.${name}` : name;
  if (registered.has(qualified)) throw new Error(`${qualified} is registered twice`);
  registered.set(qualified, { kind, name: qualified, spec, fn });
  return qualified;
}

/** Register a command; returns its handle. */
export function command<I extends z.ZodType, O>(
  spec: CommandSpec<I>,
  fn: (data: z.output<I>, motet: MotetContext) => O | Promise<O>,
): Handle<I, Awaited<O>> {
  return { name: register("command", spec.name, spec, fn), kind: "command" };
}

/** Register a tool; returns its handle. */
export function tool<I extends z.ZodType, O>(
  spec: ToolSpec<I>,
  fn: (params: z.output<I>, motet: MotetContext) => O | Promise<O>,
): Handle<I, Awaited<O>> {
  return { name: register("tool", spec.name, spec, fn), kind: "tool" };
}

type EventOf<E> = E extends z.ZodType ? z.output<E> : Record<string, any>;

/** Register an event handler: the platform calls it with batches of the events it matches, at least once per event. */
export function handler<E extends z.ZodType | undefined = undefined>(
  spec: HandlerSpec<E>,
  fn: (events: EventBatch<EventOf<E>>, motet: MotetContext) => unknown,
): string {
  const kinds = (spec.events ?? []).map((k) => String(k).trim()).filter(Boolean);
  if (!kinds.length) throw new Error(`${spec.name}: a handler needs at least one event kind`);
  const batch = spec.batch ?? 10;
  const concurrency = spec.concurrency ?? 1;
  const windowSeconds = spec.window_seconds ?? 0;
  if (!(Number.isInteger(batch) && batch >= 1) || !(Number.isInteger(concurrency) && concurrency >= 1) || windowSeconds < 0) {
    throw new Error(`${spec.name}: batch and concurrency are at least 1, window_seconds at least 0`);
  }
  return register("handler", spec.name, { ...spec, events: kinds }, fn as Registered["fn"]);
}

/** A handler's events as a batch. */
export function eventBatch<T>(events: T[], meta: { handler_id?: string; handler?: string; attempt?: number } = {}): EventBatch<T> {
  const list = [...events];
  return {
    events: list,
    event_ids: list.map((e) => String((e as { event_id?: unknown })?.event_id ?? "")),
    handler_id: meta.handler_id ?? "",
    handler: meta.handler ?? "",
    attempt: meta.attempt ?? 1,
    length: list.length,
    [Symbol.iterator]: () => list[Symbol.iterator](),
  };
}
