/**
 * Motet - Ops Dashboard - Model Endpoint Rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     What the model endpoint form holds and what it sends: a new endpoint
 *     carries its sign-in, and a change leaves it out unless the admin gives
 *     a new one. A stored sign-in is never shown, only summarised.
 *
 * Notes:
 *     Secret headers are typed one per line as "name: value".
 */

export type EndpointProtocol = "chat_completions" | "responses";

export const PROTOCOL_LABELS: Record<EndpointProtocol, string> = {
  chat_completions: "Chat Completions",
  responses: "Responses",
};

export interface EndpointPrice {
  input_per_mtok: number;
  output_per_mtok: number;
  cache_read_per_mtok?: number | null;
}

export interface EndpointModel {
  name: string;
  display_name?: string | null;
  context_window_tokens: number;
  max_output_tokens: number;
  tools: boolean;
  structured_output: boolean;
  vision: boolean;
  thinking: boolean;
  price?: EndpointPrice | null;
}

export interface EndpointSignIn {
  api_key?: string;
  username?: string;
  password?: string;
  headers?: Record<string, string>;
}

export type SignInKind = "none" | "api_key" | "password" | "headers";

export type Capability = "tools" | "structured_output" | "vision" | "thinking";

export const CAPABILITY_LABELS: Record<Capability, string> = {
  tools: "Calls tools",
  structured_output: "Holds a JSON schema",
  vision: "Reads images",
  thinking: "Returns thinking",
};

const CAPABILITIES = Object.keys(CAPABILITY_LABELS) as Capability[];

export interface ModelRow {
  name?: string;
  display_name?: string;
  context_window_tokens?: number | null;
  max_output_tokens?: number | null;
  capabilities?: Capability[];
  price_in?: number | null;
  price_out?: number | null;
  price_cached?: number | null;
}

export interface EndpointForm {
  name?: string;
  base_url?: string;
  protocol?: EndpointProtocol;
  /** Editing only: keep the stored sign-in. */
  keep_sign_in?: boolean;
  sign_in_kind?: SignInKind;
  api_key?: string;
  username?: string;
  password?: string;
  /** Secret headers, one "name: value" per line; sent beside any other way of signing in. */
  headers?: string;
  models?: ModelRow[];
}

export const NEW_MODEL: ModelRow = { context_window_tokens: null, max_output_tokens: 4096, capabilities: ["tools"] };

export function parseHeaders(text: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    if (!line) continue;
    const at = line.indexOf(":");
    const name = at > 0 ? line.slice(0, at).trim() : "";
    const value = at > 0 ? line.slice(at + 1).trim() : "";
    // The line is not repeated back: it may be a secret typed without its name.
    if (!name || !value) throw new Error("Each header is one line: name: value");
    out[name] = value;
  }
  return out;
}

function signIn(form: EndpointForm): EndpointSignIn {
  const out: EndpointSignIn = {};
  if (form.sign_in_kind === "api_key") out.api_key = (form.api_key || "").trim();
  if (form.sign_in_kind === "password") {
    out.username = (form.username || "").trim();
    out.password = form.password || "";
  }
  if (form.sign_in_kind !== "none" && form.headers?.trim()) out.headers = parseHeaders(form.headers);
  return out;
}

function model(row: ModelRow): EndpointModel {
  const has = new Set(row.capabilities || []);
  const priced = row.price_in != null && row.price_out != null;
  return {
    name: (row.name || "").trim(),
    display_name: row.display_name?.trim() || null,
    context_window_tokens: Number(row.context_window_tokens),
    max_output_tokens: Number(row.max_output_tokens ?? 4096),
    tools: has.has("tools"),
    structured_output: has.has("structured_output"),
    vision: has.has("vision"),
    thinking: has.has("thinking"),
    price: priced
      ? { input_per_mtok: Number(row.price_in), output_per_mtok: Number(row.price_out),
          cache_read_per_mtok: row.price_cached ?? null }
      : null,
  };
}

export function saveBody(form: EndpointForm) {
  const body = {
    base_url: (form.base_url || "").trim(),
    protocol: form.protocol || ("chat_completions" as EndpointProtocol),
    models: (form.models || []).map(model),
  };
  return form.keep_sign_in ? body : { ...body, sign_in: signIn(form) };
}

export function editForm(endpoint: {
  name: string;
  base_url: string;
  protocol: EndpointProtocol;
  models: EndpointModel[];
}): EndpointForm {
  return {
    name: endpoint.name,
    base_url: endpoint.base_url,
    protocol: endpoint.protocol,
    keep_sign_in: true,
    sign_in_kind: "api_key",
    models: endpoint.models.map((m) => ({
      name: m.name,
      display_name: m.display_name || "",
      context_window_tokens: m.context_window_tokens,
      max_output_tokens: m.max_output_tokens,
      capabilities: CAPABILITIES.filter((c) => m[c]),
      price_in: m.price?.input_per_mtok ?? null,
      price_out: m.price?.output_per_mtok ?? null,
      price_cached: m.price?.cache_read_per_mtok ?? null,
    })),
  };
}

export function signInText(sign: { api_key_last_four: string | null; username: string | null; header_names: string[] }): string {
  const parts: string[] = [];
  if (sign.api_key_last_four) parts.push(`key …${sign.api_key_last_four}`);
  if (sign.username) parts.push(`user ${sign.username}`);
  if (sign.header_names.length) parts.push(`headers ${sign.header_names.join(", ")}`);
  return parts.join(" · ") || "no sign-in";
}
