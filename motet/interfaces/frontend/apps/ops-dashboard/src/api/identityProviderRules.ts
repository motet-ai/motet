/**
 * Motet - Ops Dashboard - App sign-in rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     The types and pure rules behind Organization › App sign-ins: an
 *     organization's identity providers (GET / POST / PATCH / DELETE
 *     /api/v1/identity-providers) and the people each has signed in (GET
 *     /api/v1/identity-providers/{id}/people). A provider is the sign-in
 *     of one of the organization's own applications; its users reach Motet
 *     through that application only.
 *
 *     The form holds lists as text, one entry a line, and the token
 *     lifetime in minutes. ``formProblems`` says what the API would
 *     refuse before it is asked; ``createBody`` and ``changeBody`` build
 *     the request, the second with only the fields that differ.
 *
 * Usage:
 *     const problems = formProblems(form, true);
 *     if (!problems.length) await createProvider(scope, createBody(form));
 *     await changeProvider(scope, provider.provider_id, changeBody(provider, form));
 *
 * Notes:
 *     - Run: npx tsx --test src/api/identityProviderRules.test.ts
 *     - Keys are found one of three ways: read from the issuer's OpenID
 *       configuration (when adding only), a key endpoint, or stored public
 *       keys. Naming one of the last two replaces the other.
 *     - The limits here match the API's: 5 audiences, 5 surfaces, 10
 *       origins, 5 stored keys, a token lifetime of 1 minute to 24 hours.
 */

export const MAX_AUDIENCES = 5;
export const MAX_SURFACES = 5;
export const MAX_ORIGINS = 10;
export const MAX_PUBLIC_KEYS = 5;
export const MIN_TOKEN_MINUTES = 1;
export const MAX_TOKEN_MINUTES = 1440;
export const DEFAULT_TOKEN_MINUTES = 60;
export const AUDIENCE_CLAIMS = ["aud", "azp", "client_id"] as const;
export const PEOPLE_PAGE_SIZE = 50;

/** One identity provider as the API returns it. */
export interface IdentityProvider {
  tenant_id: string;
  provider_id: string;
  issuer: string;
  audiences: string[];
  audience_claim: string;
  jwks_url: string;
  public_keys: Record<string, unknown>[];
  project_id: string;
  surfaces: string[];
  origins: string[];
  max_token_seconds: number;
  name_claim: string;
  daily_limit_usd?: number | null;
  monthly_limit_usd?: number | null;
  disabled_at?: string | null;
  created_by: string;
  created_at: string;
  updated_at: string;
}

export interface IdentityProviderList {
  providers: IdentityProvider[];
  total: number;
  tenant_id: string;
}

/** One person a provider signed in. */
export interface ProviderPerson {
  principal_id: string;
  display_name: string;
  first_seen_at?: string | null;
  last_seen_at?: string | null;
}

export interface ProviderPeoplePage {
  tenant_id: string;
  provider_id: string;
  people: ProviderPerson[];
  total: number;
  next_cursor?: string | null;
}

/** How a provider's keys are found. */
export type KeySource = "discover" | "url" | "stored";

/** The add and edit form's values. */
export interface ProviderForm {
  provider_id: string;
  issuer: string;
  /** One audience a line. */
  audiences: string;
  audience_claim: string;
  key_source: KeySource;
  jwks_url: string;
  /** A JSON array of public JWKs. */
  public_keys: string;
  project_id: string;
  surfaces: string[];
  /** One origin a line. */
  origins: string;
  max_token_minutes: number | null;
  name_claim: string;
  daily_limit_usd: number | null;
  monthly_limit_usd: number | null;
}

/** The fields a request may carry. */
export type ProviderBody = Partial<{
  provider_id: string;
  issuer: string;
  audiences: string[];
  audience_claim: string;
  jwks_url: string;
  public_keys: Record<string, unknown>[];
  project_id: string;
  surfaces: string[];
  origins: string[];
  max_token_seconds: number;
  name_claim: string;
  daily_limit_usd: number;
  monthly_limit_usd: number;
  disabled: boolean;
}>;

/** The entries of a text box: one a line (or comma), trimmed, without blanks or repeats. */
export function lines(text: string): string[] {
  const seen = new Set<string>();
  for (const part of (text || "").split(/[\n,]/)) {
    const entry = part.trim();
    if (entry) seen.add(entry);
  }
  return [...seen];
}

export function emptyForm(): ProviderForm {
  return {
    provider_id: "", issuer: "", audiences: "", audience_claim: "aud", key_source: "discover", jwks_url: "",
    public_keys: "", project_id: "", surfaces: [], origins: "", max_token_minutes: DEFAULT_TOKEN_MINUTES,
    name_claim: "name", daily_limit_usd: null, monthly_limit_usd: null,
  };
}

/** The form that shows ``provider`` as it is stored. */
export function formFromProvider(provider: IdentityProvider): ProviderForm {
  const stored = provider.public_keys.length > 0;
  return {
    provider_id: provider.provider_id,
    issuer: provider.issuer,
    audiences: provider.audiences.join("\n"),
    audience_claim: provider.audience_claim,
    key_source: stored ? "stored" : "url",
    jwks_url: provider.jwks_url,
    public_keys: stored ? JSON.stringify(provider.public_keys, null, 2) : "",
    project_id: provider.project_id,
    surfaces: [...provider.surfaces],
    origins: provider.origins.join("\n"),
    max_token_minutes: Math.round(provider.max_token_seconds / 60),
    name_claim: provider.name_claim,
    daily_limit_usd: provider.daily_limit_usd ?? null,
    monthly_limit_usd: provider.monthly_limit_usd ?? null,
  };
}

/** The stored keys the form's text names, or why it does not name any. */
export function parsePublicKeys(text: string): { keys: Record<string, unknown>[]; problem?: string } {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return { keys: [], problem: "Public keys must be JSON: a list of keys, or a document with a keys list." };
  }
  // A whole JWKS document ({"keys": [...]}) is what most sign-ins publish; accept it as pasted.
  const list = Array.isArray(parsed) ? parsed : (parsed as { keys?: unknown } | null)?.keys;
  if (!Array.isArray(list) || list.length === 0) {
    return { keys: [], problem: "Public keys must hold at least one key." };
  }
  if (list.length > MAX_PUBLIC_KEYS) return { keys: [], problem: `At most ${MAX_PUBLIC_KEYS} public keys.` };
  for (const key of list) {
    if (!key || typeof key !== "object" || Array.isArray(key)) {
      return { keys: [], problem: "Each public key must be a JSON object (a JWK)." };
    }
    // d, and an RSA key's primes, are the private half.
    if (["d", "p", "q", "dp", "dq", "qi", "k"].some((field) => field in (key as object))) {
      return { keys: [], problem: "That is a private key. Paste the public key only, and replace the key pair: it has left your system." };
    }
  }
  return { keys: list as Record<string, unknown>[] };
}

function originProblem(origin: string): string | null {
  let url: URL;
  try {
    url = new URL(origin);
  } catch {
    return `${origin} is not an origin (https://app.example.com).`;
  }
  const local = url.hostname === "localhost" || url.hostname === "127.0.0.1";
  if (url.protocol !== "https:" && !(url.protocol === "http:" && local)) {
    return `${origin} must be https (http is allowed on localhost only).`;
  }
  if (url.origin !== origin) return `${origin} must be an origin only, with no path: ${url.origin}`;
  return null;
}

/** What the API would refuse in ``form``, in the order the fields appear; empty when it can be sent. */
export function formProblems(form: ProviderForm, adding: boolean): string[] {
  const problems: string[] = [];
  if (adding && !/^[a-z0-9-]{1,40}$/.test(form.provider_id.trim())) {
    problems.push("The name is 1 to 40 characters of a-z, 0-9 and '-'.");
  }
  if (!form.issuer.trim()) problems.push("The issuer is the iss claim your application's tokens carry.");
  const audiences = lines(form.audiences);
  if (audiences.length < 1 || audiences.length > MAX_AUDIENCES) {
    problems.push(`Give 1 to ${MAX_AUDIENCES} audiences.`);
  }
  if (form.key_source === "discover" && !adding) problems.push("Name a key endpoint or stored public keys.");
  if (form.key_source === "url" && !/^https:\/\/\S+$/.test(form.jwks_url.trim())) {
    problems.push("The key endpoint is an https address.");
  }
  if (form.key_source === "stored") {
    const { problem } = parsePublicKeys(form.public_keys);
    if (problem) problems.push(problem);
  }
  if (!form.project_id) problems.push("Choose the project its people work in.");
  if (form.surfaces.length < 1 || form.surfaces.length > MAX_SURFACES) {
    problems.push(`Choose 1 to ${MAX_SURFACES} surfaces.`);
  }
  const origins = lines(form.origins);
  if (origins.length > MAX_ORIGINS) problems.push(`At most ${MAX_ORIGINS} origins.`);
  for (const origin of origins) {
    const problem = originProblem(origin);
    if (problem) problems.push(problem);
  }
  const minutes = form.max_token_minutes;
  if (minutes == null || !Number.isInteger(minutes) || minutes < MIN_TOKEN_MINUTES || minutes > MAX_TOKEN_MINUTES) {
    problems.push(`The longest token lifetime is ${MIN_TOKEN_MINUTES} to ${MAX_TOKEN_MINUTES} minutes.`);
  }
  for (const [label, limit] of [["daily", form.daily_limit_usd], ["monthly", form.monthly_limit_usd]] as const) {
    if (limit != null && limit < 0) problems.push(`The ${label} limit is zero (no limit) or more.`);
  }
  return problems;
}

function bodyOf(form: ProviderForm): Required<Omit<ProviderBody, "provider_id" | "disabled">> {
  return {
    issuer: form.issuer.trim(),
    audiences: lines(form.audiences),
    audience_claim: form.audience_claim,
    jwks_url: form.key_source === "url" ? form.jwks_url.trim() : "",
    public_keys: form.key_source === "stored" ? parsePublicKeys(form.public_keys).keys : [],
    project_id: form.project_id,
    surfaces: [...form.surfaces],
    origins: lines(form.origins),
    max_token_seconds: (form.max_token_minutes ?? DEFAULT_TOKEN_MINUTES) * 60,
    name_claim: form.name_claim.trim() || "name",
    daily_limit_usd: form.daily_limit_usd ?? 0,
    monthly_limit_usd: form.monthly_limit_usd ?? 0,
  };
}

/** The request that adds the form's provider. With keys to be discovered, it names neither way to find them. */
export function createBody(form: ProviderForm): ProviderBody {
  const { jwks_url, public_keys, daily_limit_usd, monthly_limit_usd, ...rest } = bodyOf(form);
  const body: ProviderBody = { provider_id: form.provider_id.trim(), ...rest };
  if (form.key_source === "url") body.jwks_url = jwks_url;
  if (form.key_source === "stored") body.public_keys = public_keys;
  if (daily_limit_usd) body.daily_limit_usd = daily_limit_usd;
  if (monthly_limit_usd) body.monthly_limit_usd = monthly_limit_usd;
  return body;
}

const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

/** The request that makes ``provider`` match the form: only the fields that differ; empty when nothing does. */
export function changeBody(provider: IdentityProvider, form: ProviderForm): ProviderBody {
  const wanted = bodyOf(form);
  const stored: typeof wanted = {
    issuer: provider.issuer,
    audiences: provider.audiences,
    audience_claim: provider.audience_claim,
    jwks_url: provider.jwks_url,
    public_keys: provider.public_keys,
    project_id: provider.project_id,
    surfaces: provider.surfaces,
    origins: provider.origins,
    max_token_seconds: provider.max_token_seconds,
    name_claim: provider.name_claim,
    daily_limit_usd: provider.daily_limit_usd ?? 0,
    monthly_limit_usd: provider.monthly_limit_usd ?? 0,
  };
  const body: Record<string, unknown> = {};
  for (const field of Object.keys(wanted) as (keyof typeof wanted)[]) {
    if (!same(wanted[field], stored[field])) body[field] = wanted[field];
  }
  // Naming one way to find keys replaces the other, so the emptied one is never sent.
  if (form.key_source === "url") delete body.public_keys;
  if (form.key_source === "stored") delete body.jwks_url;
  return body as ProviderBody;
}

/** Where a provider's keys come from, in a few words. */
export function keySourceLabel(provider: Pick<IdentityProvider, "jwks_url" | "public_keys">): string {
  const stored = provider.public_keys.length;
  if (stored) return stored === 1 ? "1 stored key" : `${stored} stored keys`;
  return provider.jwks_url ? "Key endpoint" : "None";
}

/** A token lifetime in words: "1 hour", "90 minutes", "24 hours". */
export function tokenLifetime(seconds: number): string {
  const minutes = Math.round(seconds / 60);
  if (minutes % 60 === 0) return minutes === 60 ? "1 hour" : `${minutes / 60} hours`;
  return minutes === 1 ? "1 minute" : `${minutes} minutes`;
}

/** The part of a person's id their application knows them by: the token's subject. */
export function subjectOf(principalId: string, providerId: string): string {
  const prefix = `idp:${providerId}:`;
  return principalId.startsWith(prefix) ? principalId.slice(prefix.length) : principalId;
}

/** "3 of 1,284" above the people loaded so far. */
export function peopleCountLabel(shown: number, total: number): string {
  if (total === 0) return "No one has used this sign-in yet";
  const people = total === 1 ? "1 person" : `${total.toLocaleString("en-US")} people`;
  return shown >= total ? people : `${shown.toLocaleString("en-US")} of ${people}`;
}
