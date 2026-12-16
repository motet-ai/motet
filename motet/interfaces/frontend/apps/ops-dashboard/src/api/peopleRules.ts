/**
 * Motet - Ops Dashboard - People rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-17
 *
 * Description:
 *     Organization › People without React: the types GET /api/v1/people
 *     returns, a duty in words ("Approver in project default"), a person's
 *     name for the table (their name, else their email, else their id), the
 *     roles to show beside Admin, what a role change needs (a name that
 *     can be given, the roles to give and take, the roles the picker
 *     offers, the only admin, who can be changed), the filter (everyone, admins,
 *     approvers, reviewers, or a search over name and email), and the
 *     services each person connected in their Lockbox
 *     (GET /api/v1/people/services): each one's words and colour, and how
 *     many of the services the organization's installs ask for they have
 *     not connected.
 *
 * Dependencies:
 *     - ./oversightRules: ruleWhere (where a duty applies)
 *
 * Usage:
 *     dutyText({ kind: "approver", project_id: "default", agent_id: null })  // "Approver in project default"
 *     filterPeople(people, "approvers", "ada")
 *     serviceStateText("needs_reconnect")  // "Needs reconnect"
 *     missingServices(list, "u-ada")       // [{ service: "github", title: "GitHub" }]
 *
 * Notes:
 *     - ``tenant-admin`` is shown as the Admin tag, not among the roles.
 *     - A person's services carry an id, a title and a state only: never a
 *       value, a token's last characters, an account or an expiry. Only the
 *       person changes their entries, in their own Lockbox.
 */
import type { PrincipalLabels } from "./principals";
import { ruleWhere } from "./oversightRules";

export interface PersonDuty {
  grant_id: string;
  kind: "approver" | "reviewer" | string;
  project_id: string | null;
  agent_id: string | null;
  assigned_by: string;
  assigned_at: string;
}

export interface Person {
  principal_id: string;
  display_name: string;
  email: string;
  roles: string[];
  admin: boolean;
  signed_in: boolean;
  /** False when the identity provider does not list them as a member (only known when roles_current). */
  member?: boolean;
  /** An admin removed them from the organization. */
  removed?: boolean;
  first_seen_at: string | null;
  last_seen_at: string | null;
  duties: PersonDuty[];
}

export interface PeopleList {
  tenant_id: string;
  people: Person[];
  truncated: boolean;
  principals: PrincipalLabels;
  /** Roles and members were read from the identity provider just now. */
  roles_current?: boolean;
  /** This stack can give and take roles from Manage. */
  can_change_roles?: boolean;
  /** Invitations not yet accepted, newest first. */
  invitations?: Invitation[];
}

/** An invitation to the organization that has not been accepted. */
export interface Invitation {
  id: string;
  email: string;
  display_name: string;
  status: "PENDING" | "EXPIRED" | string;
  /** The roles they are given once they have joined. */
  roles?: string[];
  sent_at: string | null;
  expires_at: string | null;
}

/** POST /api/v1/people/invitations: the invitation that was mailed. */
export interface InvitationSent {
  tenant_id: string;
  email: string;
  existing_account: boolean;
  roles?: string[];
}

/** The roles an invitation asks for: the admin role when ticked, and the others, without repeats, in name order. */
export function invitedRoles(admin: boolean, roles: string[]): string[] {
  const wanted = new Set(roles.map((role) => role.trim()).filter(Boolean));
  if (admin) wanted.add(TENANT_ADMIN_ROLE);
  return [...wanted].sort();
}

/** What an invitation's roles read as in the table: "Admin, approver", or "" for none. */
export function invitedRolesText(invitation: Pick<Invitation, "roles">): string {
  const roles = invitation.roles ?? [];
  return [...(roles.includes(TENANT_ADMIN_ROLE) ? ["Admin"] : []), ...roles.filter((r) => r !== TENANT_ADMIN_ROLE)].join(", ");
}

const EMAIL = /^[^@\s]{1,64}@[^@\s]{1,253}\.[^@\s.]{2,}$/;

/** The addresses typed into the invite box: split on commas, semicolons and whitespace, without repeats. */
export function invitedEmails(text: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const part of text.split(/[\s,;]+/)) {
    const email = part.trim();
    if (!email || seen.has(email.toLowerCase())) continue;
    seen.add(email.toLowerCase());
    out.push(email);
  }
  return out;
}

/** Why the invite box cannot be sent, or "" when it can. */
export function inviteProblem(text: string, people: Pick<Person, "email" | "removed">[] = []): string {
  const emails = invitedEmails(text);
  if (!emails.length) return "Type at least one email address";
  const bad = emails.filter((email) => !EMAIL.test(email));
  if (bad.length) return `Not an email address: ${bad.join(", ")}`;
  const known = new Map(people.filter((p) => p.email).map((p) => [p.email.toLowerCase(), p]));
  const members = emails.filter((email) => known.has(email.toLowerCase()));
  if (members.length) {
    const removed = members.filter((email) => known.get(email.toLowerCase())?.removed);
    return removed.length
      ? `Removed from this organization, restore instead: ${removed.join(", ")}`
      : `Already in this organization: ${members.join(", ")}`;
  }
  return "";
}

/** "Pending" or "Expired": an expired invitation's link no longer works until it is resent. */
export function invitationState(invitation: Pick<Invitation, "status">): string {
  return invitation.status === "EXPIRED" ? "Expired" : "Pending";
}

/** PUT or DELETE /api/v1/people/{id}/roles/{role}: the person's roles after the change. */
export interface PersonRoles {
  tenant_id: string;
  principal_id: string;
  roles: string[];
  admin: boolean;
  changed: boolean;
}

export type PeopleFilter = "all" | "admins" | "approvers" | "reviewers" | "removed";

/** DELETE /api/v1/people/{id} or POST .../restore: what the removal, or its undoing, did. */
export interface PersonRemoval {
  tenant_id: string;
  principal_id: string;
  removed: boolean;
  changed: boolean;
  roles_taken: string[];
  duties_closed: number;
  devices_revoked: number;
  incomplete: string[];
}

/** What a removal did, for the message shown after it. */
export function removalText(name: string, result: Pick<PersonRemoval, "roles_taken" | "duties_closed" | "devices_revoked" | "incomplete">): string {
  const parts = [
    result.roles_taken.length ? `${result.roles_taken.length} role${result.roles_taken.length === 1 ? "" : "s"} taken` : "",
    result.duties_closed ? `${result.duties_closed} dut${result.duties_closed === 1 ? "y" : "ies"} closed` : "",
    result.devices_revoked ? `${result.devices_revoked} device${result.devices_revoked === 1 ? "" : "s"} revoked` : "",
  ].filter(Boolean);
  const done = `Removed ${name}${parts.length ? `: ${parts.join(", ")}` : ""}.`;
  return result.incomplete.length ? `${done} Not finished: ${result.incomplete.join(", ")}. Remove them again to retry.` : done;
}

export const TENANT_ADMIN_ROLE = "tenant-admin";
/** Names that grant nothing, and the platform's own role: an organization cannot give them. */
export const UNGRANTABLE_ROLES = ["admin", "operator", "motet_admin", "motet-admin"];
const ROLE_NAME = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;

/** Why a role name cannot be given, or "" when it can. */
export function roleProblem(role: string): string {
  const name = role.trim();
  if (!name) return "Type a role name";
  if (!ROLE_NAME.test(name)) return "Use 1 to 64 letters, digits, '-', '_' or '.', starting with a letter or digit";
  if (UNGRANTABLE_ROLES.includes(name)) return `'${name}' cannot be given by an organization`;
  return "";
}

/** The roles to give and to take to move a person from `before` to `after`, each in name order. */
export function roleChanges(before: string[], after: string[]): { give: string[]; take: string[] } {
  const had = new Set(before);
  const wants = new Set(after.map((role) => role.trim()).filter(Boolean));
  return {
    give: [...wants].filter((role) => !had.has(role)).sort(),
    take: [...had].filter((role) => !wants.has(role)).sort(),
  };
}

/** Every role someone in the organization holds, besides the admin role, in name order: the picker's choices. */
export function knownRoles(people: Pick<Person, "roles">[]): string[] {
  const names = new Set<string>();
  for (const person of people) for (const role of person.roles) if (!UNGRANTABLE_ROLES.includes(role)) names.add(role);
  names.delete(TENANT_ADMIN_ROLE);
  return [...names].sort();
}

/** Whether this person is the organization's only admin: they keep the role until someone else has it. */
export function onlyAdmin(people: Pick<Person, "admin" | "principal_id">[], person: Pick<Person, "principal_id">): boolean {
  const admins = people.filter((p) => p.admin);
  return admins.length === 1 && admins[0].principal_id === person.principal_id;
}

/** Whether a person's roles can be changed here: the stack allows it and they are a member. */
export function canChangeRoles(
  list: Pick<PeopleList, "can_change_roles" | "roles_current"> | undefined, person: Pick<Person, "member" | "removed">,
): boolean {
  return Boolean(list?.can_change_roles && list.roles_current && person.member !== false && !person.removed);
}

/** "Approver in project default", "Reviewer in every project, agent core.default". */
export function dutyText(duty: Pick<PersonDuty, "kind" | "project_id" | "agent_id">): string {
  const word = duty.kind === "approver" ? "Approver" : duty.kind === "reviewer" ? "Reviewer" : duty.kind;
  return `${word} in ${ruleWhere(duty)}`;
}

/** The name the table shows: their name, else their email, else their id. */
export function personName(person: Pick<Person, "display_name" | "email" | "principal_id">): string {
  return person.display_name || person.email || person.principal_id;
}

/** The roles shown beside the Admin tag (the admin role is the tag). */
export function otherRoles(person: Pick<Person, "roles">): string[] {
  return person.roles.filter((role) => role !== TENANT_ADMIN_ROLE);
}

/** The people one filter and a search (name, email or id, any case) leave. */
export function filterPeople(people: Person[], filter: PeopleFilter, query = ""): Person[] {
  const text = query.trim().toLowerCase();
  return people.filter((p) => {
    // Removed people show only under Removed.
    if (Boolean(p.removed) !== (filter === "removed")) return false;
    if (filter === "admins" && !p.admin) return false;
    if (filter === "approvers" && !p.duties.some((d) => d.kind === "approver")) return false;
    if (filter === "reviewers" && !p.duties.some((d) => d.kind === "reviewer")) return false;
    if (!text) return true;
    return [p.display_name, p.email, p.principal_id].some((field) => field.toLowerCase().includes(text));
  });
}

/** How many of each the filter offers ("Admins (2)"). */
/** The filter to show: Removed falls back to Everyone once no one is removed, since its button is then gone. */
export function shownFilter(filter: PeopleFilter, counts: Pick<Record<PeopleFilter, number>, "removed">): PeopleFilter {
  return filter === "removed" && !counts.removed ? "all" : filter;
}

export function peopleCounts(people: Person[]): Record<PeopleFilter, number> {
  return {
    all: filterPeople(people, "all").length,
    admins: filterPeople(people, "admins").length,
    approvers: filterPeople(people, "approvers").length,
    reviewers: filterPeople(people, "reviewers").length,
    removed: filterPeople(people, "removed").length,
  };
}

/** A service a person connected, as the organization's admin sees it. */
export interface PersonService {
  service: string;
  title: string;
  state: "connected" | "needs_reconnect" | "unknown" | string;
}

/** A service something the organization installed asks its people to connect. */
export interface AskedService {
  service: string;
  title: string;
}

/** GET /api/v1/people/services: each person's connected services; someone not listed has connected none. */
export interface PeopleServices {
  tenant_id: string;
  people: { principal_id: string; services: PersonService[] }[];
  asked: AskedService[];
  /** False when what is installed could not be read, so asked is empty. */
  asked_known: boolean;
}

/** One person's connected services, by name (none when they are not listed). */
export function personServices(list: PeopleServices | undefined, principalId: string): PersonService[] {
  return list?.people.find((p) => p.principal_id === principalId)?.services ?? [];
}

/** A service's state in words. */
export function serviceStateText(state: PersonService["state"]): string {
  if (state === "connected") return "Connected";
  if (state === "needs_reconnect") return "Needs reconnect";
  return "State unknown";
}

/** The tag colour for a state: green when it works, orange when only the person can fix it, plain otherwise. */
export function serviceStateColor(state: PersonService["state"]): string | undefined {
  if (state === "connected") return "green";
  if (state === "needs_reconnect") return "orange";
  return undefined;
}

/** The services something installed asks for that this person has not connected, by name. */
export function missingServices(list: PeopleServices | undefined, principalId: string): AskedService[] {
  const have = new Set(personServices(list, principalId).map((s) => s.service));
  return (list?.asked ?? []).filter((a) => !have.has(a.service));
}

/** "Not connected: GitHub, Slack" for the tooltip, or "" when nothing asked for is missing. */
export function missingServicesText(missing: AskedService[]): string {
  return missing.length ? `Not connected: ${missing.map((m) => m.title).join(", ")}` : "";
}
