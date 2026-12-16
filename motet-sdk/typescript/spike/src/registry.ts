// Motet TypeScript SDK spike - command and tool registration.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// `command(spec, fn)` and `tool(spec, fn)` register on import, as Python's
// decorators do: the host imports each module under commands/ and tools/
// with the bundle's namespace active, so a command named `format_table`
// registers as `<namespace>.format_table`. Each returns a handle that
// composition (`motet.do(handle, data)`) accepts.

import type { z } from "zod";
import type { MotetContext } from "./context.ts";

export interface CommandSpec<I extends z.ZodType> {
  name: string;
  description: string;
  input: I;
  timeoutSeconds?: number;
  priority?: number;
  resumable?: boolean;
  activity?: string;
}

export interface ToolSpec<I extends z.ZodType> {
  name: string;
  description: string;
  input: I;
  category?: string;
  keywords?: string[];
  timeoutSeconds?: number;
  exposeToAgents?: boolean;
}

export interface Registered {
  kind: "command" | "tool";
  name: string;
  spec: CommandSpec<z.ZodType> | ToolSpec<z.ZodType>;
  fn: (data: any, motet: MotetContext) => unknown;
}

export interface Handle<I extends z.ZodType, O> {
  readonly name: string;
  readonly kind: "command" | "tool";
  readonly __types?: { input: z.input<I>; output: O };
}

const registered = new Map<string, Registered>();
let activeNamespace = "";

/** The host's: names registered from now on go under `namespace`. */
export function setActiveNamespace(namespace: string): void {
  activeNamespace = namespace;
}

export function registrations(): Map<string, Registered> {
  return registered;
}

function qualified(name: string): string {
  if (!activeNamespace) throw new Error(`${name}: registered outside a bundle import (no namespace is active)`);
  if (!/^[a-z0-9_]+$/.test(name)) throw new Error(`${name}: a name is lower case letters, digits and underscores`);
  return `${activeNamespace}.${name}`;
}

export function command<I extends z.ZodType, O>(
  spec: CommandSpec<I>,
  fn: (data: z.output<I>, motet: MotetContext) => O | Promise<O>,
): Handle<I, Awaited<O>> {
  const name = qualified(spec.name);
  if (registered.has(name)) throw new Error(`${name} is registered twice`);
  registered.set(name, { kind: "command", name, spec, fn });
  return { name, kind: "command" };
}

export function tool<I extends z.ZodType, O>(
  spec: ToolSpec<I>,
  fn: (params: z.output<I>, motet: MotetContext) => O | Promise<O>,
): Handle<I, Awaited<O>> {
  const name = qualified(spec.name);
  if (registered.has(name)) throw new Error(`${name} is registered twice`);
  registered.set(name, { kind: "tool", name, spec, fn });
  return { name, kind: "tool" };
}
