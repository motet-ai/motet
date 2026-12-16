/**
 * Motet - Ops Dashboard - People rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-17
 *
 * Description:
 *     Duties in words, the name a person shows under, the roles beside
 *     Admin, the filter and its counts, and each person's connected
 *     services: their words, colour, and what is asked for and missing.
 *     Run: npx tsx --test src/api/peopleRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  canChangeRoles, dutyText, filterPeople, knownRoles, onlyAdmin, otherRoles, peopleCounts, personName, roleChanges,
  invitationState, invitedEmails, invitedRoles, invitedRolesText, inviteProblem, removalText, roleProblem,
  shownFilter, type Person, missingServices, missingServicesText, personServices, serviceStateColor, serviceStateText,
  type PeopleServices,
} from "./peopleRules";

const duty = (kind: string, project_id: string | null = null, agent_id: string | null = null) => ({
  grant_id: `${kind}-${project_id}-${agent_id}`, kind, project_id, agent_id, assigned_by: "u-admin", assigned_at: "2026-10-20T09:00:00Z",
});

const person = (principal_id: string, extra: Partial<Person> = {}): Person => ({
  principal_id, display_name: "", email: "", roles: [], admin: false, signed_in: true,
  first_seen_at: null, last_seen_at: null, duties: [], ...extra,
});

const PEOPLE = [
  person("u-admin", { display_name: "Acme Admin", email: "admin@acme.localhost", roles: ["tenant-admin"], admin: true }),
  person("u-ada", { display_name: "Ada Lovelace", email: "ada@acme.localhost", duties: [duty("approver", "default")] }),
  person("u-ghost", { signed_in: false, duties: [duty("reviewer", null, "core.default")] }),
];

test("a duty says what it is and where", () => {
  assert.equal(dutyText(duty("approver", "default")), "Approver in project default");
  assert.equal(dutyText(duty("approver")), "Approver in every project");
  assert.equal(dutyText(duty("reviewer", null, "core.default")), "Reviewer in every project, agent core.default");
});

test("a person shows under their name, else their email, else their id", () => {
  assert.equal(personName(PEOPLE[0]), "Acme Admin");
  assert.equal(personName({ display_name: "", email: "e@acme.localhost", principal_id: "x" }), "e@acme.localhost");
  assert.equal(personName(PEOPLE[2]), "u-ghost");
});

test("the admin role is the Admin tag, not one of the roles", () => {
  assert.deepEqual(otherRoles({ roles: ["tenant-admin", "finance"] }), ["finance"]);
});

test("the filter keeps admins, approvers or reviewers, and searches name, email and id", () => {
  assert.deepEqual(filterPeople(PEOPLE, "admins").map((p) => p.principal_id), ["u-admin"]);
  assert.deepEqual(filterPeople(PEOPLE, "approvers").map((p) => p.principal_id), ["u-ada"]);
  assert.deepEqual(filterPeople(PEOPLE, "reviewers").map((p) => p.principal_id), ["u-ghost"]);
  assert.deepEqual(filterPeople(PEOPLE, "all", " ADA@").map((p) => p.principal_id), ["u-ada"]);
  assert.deepEqual(filterPeople(PEOPLE, "all", "ghost").map((p) => p.principal_id), ["u-ghost"]);
  assert.deepEqual(peopleCounts(PEOPLE), { all: 3, admins: 1, approvers: 1, reviewers: 1, removed: 0 });
});

test("a role name is checked before it is sent", () => {
  assert.equal(roleProblem("finance"), "");
  assert.equal(roleProblem(" tenant-admin "), "");
  assert.match(roleProblem(""), /Type a role/);
  assert.match(roleProblem("has space"), /letters, digits/);
  assert.match(roleProblem("-lead"), /starting with/);
  assert.match(roleProblem("x".repeat(65)), /1 to 64/);
  for (const name of ["admin", "operator", "motet_admin", "motet-admin"]) assert.match(roleProblem(name), /cannot be given/);
});

test("a role change is the roles to give and the roles to take", () => {
  assert.deepEqual(roleChanges(["finance", "tenant-admin"], ["tenant-admin", "approver", " ops "]),
                   { give: ["approver", "ops"], take: ["finance"] });
  assert.deepEqual(roleChanges(["a"], ["a"]), { give: [], take: [] });
});

test("the picker offers the roles people hold, without the admin and platform roles", () => {
  const people = [{ roles: ["tenant-admin", "finance"] }, { roles: ["approver", "finance", "motet-admin"] }, { roles: [] }];
  assert.deepEqual(knownRoles(people), ["approver", "finance"]);
});

test("the only admin is told apart from one of several", () => {
  assert.equal(onlyAdmin(PEOPLE, PEOPLE[0]), true);
  assert.equal(onlyAdmin(PEOPLE, PEOPLE[1]), false);
  const two = [...PEOPLE, person("u-eve", { admin: true })];
  assert.equal(onlyAdmin(two, PEOPLE[0]), false);
});

test("roles are changed only where the stack allows it, the roles are current and the person is a member", () => {
  assert.equal(canChangeRoles({ can_change_roles: true, roles_current: true }, {}), true);
  assert.equal(canChangeRoles({ can_change_roles: true, roles_current: true }, { member: false }), false);
  assert.equal(canChangeRoles({ can_change_roles: true, roles_current: false }, {}), false);
  assert.equal(canChangeRoles({ can_change_roles: false, roles_current: false }, {}), false);
  assert.equal(canChangeRoles(undefined, {}), false);
});

test("removed people show only under Removed and cannot have their roles changed", () => {
  const people = [...PEOPLE, person("u-gone", { removed: true, admin: true, duties: [duty("approver")] })];
  assert.deepEqual(filterPeople(people, "all").map((p) => p.principal_id), ["u-admin", "u-ada", "u-ghost"]);
  assert.deepEqual(filterPeople(people, "admins").map((p) => p.principal_id), ["u-admin"]);
  assert.deepEqual(filterPeople(people, "removed").map((p) => p.principal_id), ["u-gone"]);
  assert.deepEqual(peopleCounts(people), { all: 3, admins: 1, approvers: 1, reviewers: 1, removed: 1 });
  assert.equal(canChangeRoles({ can_change_roles: true, roles_current: true }, { removed: true }), false);
});

test("a removal says what went with it", () => {
  const nothing = { roles_taken: [], duties_closed: 0, devices_revoked: 0, incomplete: [] };
  assert.equal(removalText("Ada", nothing), "Removed Ada.");
  assert.equal(removalText("Ada", { ...nothing, roles_taken: ["a", "b"], duties_closed: 1, devices_revoked: 2 }),
               "Removed Ada: 2 roles taken, 1 duty closed, 2 devices revoked.");
  assert.equal(removalText("Ada", { ...nothing, incomplete: ["devices"] }),
               "Removed Ada. Not finished: devices. Remove them again to retry.");
});

test("the invite box takes addresses separated any way, once each", () => {
  assert.deepEqual(invitedEmails(" a@x.io, b@x.io;c@x.io\nA@x.io  "), ["a@x.io", "b@x.io", "c@x.io"]);
  assert.deepEqual(invitedEmails("  "), []);
});

test("the invite box says what is wrong before anything is sent", () => {
  const people = [...PEOPLE, person("u-gone", { email: "gone@acme.localhost", removed: true })];
  assert.equal(inviteProblem("grace@acme.example", people), "");
  assert.match(inviteProblem("", people), /at least one/);
  assert.match(inviteProblem("grace@acme.example, nope", people), /Not an email address: nope/);
  assert.match(inviteProblem("ADA@acme.localhost", people), /Already in this organization: ADA@acme.localhost/);
  assert.match(inviteProblem("gone@acme.localhost", people), /restore instead: gone@acme.localhost/);
});

test("an invitation is pending until its link expires", () => {
  assert.equal(invitationState({ status: "PENDING" }), "Pending");
  assert.equal(invitationState({ status: "EXPIRED" }), "Expired");
});

test("the Removed filter falls back to Everyone when the last removed person is restored", () => {
  assert.equal(shownFilter("removed", { removed: 1 }), "removed");
  assert.equal(shownFilter("removed", { removed: 0 }), "all");
  assert.equal(shownFilter("admins", { removed: 0 }), "admins");
});

test("an invitation's roles are the admin role when ticked and the others, once each", () => {
  assert.deepEqual(invitedRoles(true, ["finance", " approver ", "finance"]), ["approver", "finance", "tenant-admin"]);
  assert.deepEqual(invitedRoles(false, []), []);
  assert.equal(invitedRolesText({ roles: ["approver", "tenant-admin"] }), "Admin, approver");
  assert.equal(invitedRolesText({ roles: [] }), "");
  assert.equal(invitedRolesText({}), "");
});

const SERVICES: PeopleServices = {
  tenant_id: "acme",
  people: [
    { principal_id: "u-ada", services: [
      { service: "github", title: "GitHub", state: "connected" },
      { service: "google_workspace", title: "Google Workspace", state: "needs_reconnect" },
    ] },
  ],
  asked: [{ service: "github", title: "GitHub" }, { service: "slack", title: "Slack" }],
  asked_known: true,
};

test("a person's services are theirs alone, and someone not listed has none", () => {
  assert.deepEqual(personServices(SERVICES, "u-ada").map((s) => s.service), ["github", "google_workspace"]);
  assert.deepEqual(personServices(SERVICES, "u-ghost"), []);
  assert.deepEqual(personServices(undefined, "u-ada"), []);
});

test("a service's state reads as words, coloured by who can fix it", () => {
  assert.equal(serviceStateText("connected"), "Connected");
  assert.equal(serviceStateText("needs_reconnect"), "Needs reconnect");
  assert.equal(serviceStateText("unknown"), "State unknown");
  assert.equal(serviceStateColor("connected"), "green");
  assert.equal(serviceStateColor("needs_reconnect"), "orange");
  assert.equal(serviceStateColor("unknown"), undefined);
});

test("what is asked for and not connected counts a dead entry as connected, and everything for someone with none", () => {
  assert.deepEqual(missingServices(SERVICES, "u-ada").map((s) => s.service), ["slack"]);
  assert.deepEqual(missingServices(SERVICES, "u-ghost").map((s) => s.service), ["github", "slack"]);
  assert.deepEqual(missingServices({ ...SERVICES, asked: [], asked_known: false }, "u-ghost"), []);
  assert.equal(missingServicesText(missingServices(SERVICES, "u-ghost")), "Not connected: GitHub, Slack");
  assert.equal(missingServicesText([]), "");
});

test("a person's service carries an id, a title and a state, nothing secret", () => {
  for (const s of personServices(SERVICES, "u-ada")) assert.deepEqual(Object.keys(s).sort(), ["service", "state", "title"]);
});
