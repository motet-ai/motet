/**
 * Motet - Ops Dashboard - People Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-17
 *
 * Description:
 *     Organization › People, for the organization's admin: its people, by
 *     name (GET /api/v1/people). Each row is the person (name and email),
 *     Admin and any other role, their approver and reviewer duties (linking to where those
 *     are assigned: Oversight › Tool policy and Oversight › Action record),
 *     how many devices they registered (linking to Tools and skills ›
 *     Devices), the services they connected in their Lockbox, each tagged
 *     Connected or Needs reconnect (GET /api/v1/people/services), with how
 *     many services the organization's installs ask for they have not
 *     connected, and when they were last and first seen. Filters for
 *     admins, approvers and reviewers, and a search over name, email and
 *     id. Where the stack can change roles, each member's row has Change
 *     roles: a dialog with Organization admin and the person's other
 *     roles, saved one role at a time (PUT / DELETE
 *     /api/v1/people/{id}/roles/{role}), and Remove, which asks first
 *     (DELETE /api/v1/people/{id}). Removed people show under the Removed
 *     filter, with Restore. Invite people opens a box for email
 *     addresses (POST /api/v1/people/invitations, one each); invitations
 *     not yet accepted are listed above the people, with Resend and Cancel.
 *
 * Dependencies:
 *     - @tanstack/react-query: the people and the devices
 *     - ../api/people: fetchPeople, fetchPeopleServices, saveRoles, removePerson, restorePerson, invitePeople,
 *       resendInvitation, cancelInvitation, peopleKeys and the rules
 *     - ../api/health: fetchOrganizationDevices (devices per person)
 *     - ../api/costRules: formatUtc
 *
 * Usage:
 *     <Route path="/organization/people" element={<PeoplePage scope={scope} authority={authority} ownTenantId={userTenantId} />} />
 *
 * Notes:
 *     - Roles are per organization. With ``roles_current`` the list shows
 *       them as they are now and includes members who have not signed in;
 *       without it, roles are the ones each last sign-in carried and the
 *       page says so.
 *     - An invited person joins when they accept; the roles chosen in the
 *       dialog are given within minutes of that. Their invitation leaves
 *       the list when they join. A refused address is reported and
 *       the others are still sent.
 *     - Removing stops the person's work in the organization at once and
 *       takes their roles, duties and devices; their data stays (Privacy
 *       deletes it). The only admin cannot be removed.
 *     - The organization's only admin cannot be unticked; a role change
 *       reaches the person's requests when their sign-in refreshes.
 *     - A person who holds a duty but never signed in shows by id with
 *       "Never signed in".
 *     - Services are read only: a service's name and state, never a value,
 *       a token's last characters, the account or an expiry. Only the
 *       person connects, allows, reconnects or removes, in their own
 *       Lockbox. A services list that cannot be read shows a dash.
 *     - Refetches when a duty changes (the ``policy`` record), else polls
 *       every minute.
 */
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Alert, Button, Card, Checkbox, Input, Modal, Popconfirm, Radio, Select, Space, Table, Tag, Tooltip, Typography } from "antd";
import { TeamOutlined, UserAddOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import { message } from "../antdApp";
import { HttpError, errorText } from "../api/http";
import {
  canChangeRoles, cancelInvitation, dutyText, fetchPeople, fetchPeopleServices, filterPeople, invitationState, invitedEmails,
  invitedRoles, invitedRolesText, invitePeople, inviteProblem, knownRoles, onlyAdmin, otherRoles, peopleCounts, peopleKeys, resendInvitation,
  missingServices, missingServicesText, personName, personServices, removalText, removePerson, restorePerson,
  roleChanges, roleProblem, saveRoles, serviceStateColor, serviceStateText, shownFilter, TENANT_ADMIN_ROLE,
  type Invitation, type PeopleFilter, type Person, type PersonDuty,
} from "../api/people";
import { fetchOrganizationDevices, healthKeys } from "../api/health";
import { formatUtc } from "../api/costRules";
import { principalText } from "../api/principals";
import { scopedPath } from "../api/scope";
import type { Scope } from "../hooks/useScope";
import { useRecordsRefetch } from "../hooks/useRecordsRefetch";

const { Title, Text, Paragraph } = Typography;

interface PeoplePageProps {
  scope: Scope;
  authority: Authority;
  ownTenantId?: string | null;
}

function seen(value: string | null) {
  return value ? (
    <Tooltip title={`${new Date(value).toLocaleString()} (your time)`}>
      <span>{formatUtc(value)}</span>
    </Tooltip>
  ) : (
    <Text type="secondary">—</Text>
  );
}

interface InviteDialogProps {
  people: Person[];
  scope: Scope;
  onClose: () => void;
}

function InviteDialog({ people, scope, onClose }: InviteDialogProps) {
  const queryClient = useQueryClient();
  const [text, setText] = useState("");
  const [touched, setTouched] = useState(false);
  const [admin, setAdmin] = useState(false);
  const [roles, setRoles] = useState<string[]>([]);
  const roleProblems = roles.map(roleProblem).filter(Boolean);
  const problem = inviteProblem(text, people) || roleProblems[0] || "";
  const send = useMutation({
    mutationFn: () => invitePeople(scope, invitedEmails(text), invitedRoles(admin, roles)),
    onSuccess: (result) => {
      if (result.sent.length) message.success(`Invited ${result.sent.map((s) => s.email).join(", ")}`);
      if (result.failed.length) {
        // Keep the box open on what was not sent, with why.
        setText(result.failed.map((f) => f.email).join("\n"));
        message.error(result.failed.map((f) => `${f.email}: ${f.reason}`).join("; "), 8);
      } else {
        onClose();
      }
    },
    onError: (err: unknown) => message.error(errorText(err)),
    onSettled: () => void queryClient.invalidateQueries({ queryKey: ["people"] }),
  });
  return (
    <Modal
      open
      title="Invite people"
      okText="Send invitations"
      okButtonProps={{ disabled: Boolean(problem) }}
      confirmLoading={send.isPending}
      onOk={() => send.mutate()}
      onCancel={onClose}
    >
      <Space orientation="vertical" size={8} style={{ width: "100%" }}>
        <Text>Email addresses</Text>
        <Input.TextArea
          autoFocus
          rows={4}
          placeholder={"grace@example.com\nalan@example.com"}
          value={text}
          status={touched && problem ? "error" : undefined}
          onChange={(e) => {
            setText(e.target.value);
            setTouched(true);
          }}
        />
        {touched && problem ? <Text type="danger" style={{ fontSize: 12 }}>{problem}</Text> : null}
        <Checkbox checked={admin} onChange={(e) => setAdmin(e.target.checked)}>Organization admin</Checkbox>
        <div>
          <Text>Other roles</Text>
          <Select
            mode="tags"
            style={{ width: "100%", marginTop: 4 }}
            placeholder="Choose a role, or type a new one"
            value={roles}
            onChange={(next: string[]) => {
              setRoles(next.map((role) => role.trim()).filter(Boolean));
              setTouched(true);
            }}
            options={knownRoles(people).map((role) => ({ value: role, label: role }))}
            status={roleProblems.length ? "error" : undefined}
          />
        </div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          Each person is mailed a link and joins when they accept it. The roles chosen here are given to them
          within a few minutes of joining; you can change roles on their row afterwards.
        </Text>
      </Space>
    </Modal>
  );
}

interface RolesDialogProps {
  person: Person;
  people: Person[];
  scope: Scope;
  platformAdmin: boolean;
  onClose: () => void;
}

function RolesDialog({ person, people, scope, platformAdmin, onClose }: RolesDialogProps) {
  const queryClient = useQueryClient();
  const [admin, setAdmin] = useState(person.admin);
  const [roles, setRoles] = useState<string[]>(otherRoles(person));
  const lastAdmin = onlyAdmin(people, person) && !platformAdmin;
  const wanted = [...roles, ...(admin ? [TENANT_ADMIN_ROLE] : [])];
  const changes = roleChanges(person.roles, wanted);
  const problems = roles.map(roleProblem).filter(Boolean);
  const save = useMutation({
    mutationFn: () => saveRoles(scope, person.principal_id, changes),
    onSuccess: () => {
      message.success(`Roles saved for ${personName(person)}`);
      onClose();
    },
    onError: (err: unknown) => message.error(errorText(err)),
    // A refusal part way leaves the earlier roles changed: always show what is true now.
    onSettled: () => void queryClient.invalidateQueries({ queryKey: ["people"] }),
  });
  return (
    <Modal
      open
      title={`Roles for ${personName(person)}`}
      okText="Save"
      okButtonProps={{ disabled: problems.length > 0 || (changes.give.length === 0 && changes.take.length === 0) }}
      confirmLoading={save.isPending}
      onOk={() => save.mutate()}
      onCancel={onClose}
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <Tooltip title={lastAdmin ? "They are the only admin. Make someone else an admin first." : ""}>
          <Checkbox checked={admin} disabled={lastAdmin} onChange={(e) => setAdmin(e.target.checked)}>
            Organization admin
          </Checkbox>
        </Tooltip>
        <div>
          <Text>Other roles</Text>
          <Select
            mode="tags"
            style={{ width: "100%", marginTop: 4 }}
            placeholder="Choose a role, or type a new one"
            value={roles}
            onChange={(next: string[]) => setRoles(next.map((role) => role.trim()).filter(Boolean))}
            options={knownRoles(people).map((role) => ({ value: role, label: role }))}
            status={problems.length ? "error" : undefined}
          />
          {problems.length ? <Text type="danger" style={{ fontSize: 12 }}>{problems[0]}</Text> : (
            <Text type="secondary" style={{ fontSize: 12 }}>
              A role is a name your agents and tools check. It applies in this organization only.
            </Text>
          )}
        </div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          A change reaches their requests when their sign-in refreshes, within a few minutes.
        </Text>
      </Space>
    </Modal>
  );
}

export function PeoplePage({ scope, authority, ownTenantId }: PeoplePageProps) {
  const tenantId = authority.platformAdmin ? scope.tenantId : ownTenantId || scope.tenantId;
  const orgScope: Scope = { tenantId, projectId: null };
  const [editing, setEditing] = useState<Person | null>(null);
  const [inviting, setInviting] = useState(false);
  const queryClient = useQueryClient();
  const settled = () => void queryClient.invalidateQueries({ queryKey: ["people"] });
  const remove = useMutation({
    mutationFn: (p: Person) => removePerson(orgScope, p.principal_id),
    onSuccess: (result, p) => {
      const text = removalText(personName(p), result);
      if (result.incomplete.length) message.warning(text);
      else message.success(text);
    },
    onError: (err: unknown) => message.error(errorText(err)),
    onSettled: settled,
  });
  const resend = useMutation({
    mutationFn: (i: Invitation) => resendInvitation(orgScope, i.id),
    onSuccess: (_result, i) => message.success(`Mailed the invitation to ${i.email} again`),
    onError: (err: unknown) => message.error(errorText(err)),
    onSettled: settled,
  });
  const cancel = useMutation({
    mutationFn: (i: Invitation) => cancelInvitation(orgScope, i.id),
    onSuccess: (_result, i) => message.success(`Cancelled the invitation to ${i.email}`),
    onError: (err: unknown) => message.error(errorText(err)),
    onSettled: settled,
  });
  const restore = useMutation({
    mutationFn: (p: Person) => restorePerson(orgScope, p.principal_id),
    onSuccess: (result, p) =>
      result.incomplete.includes("membership")
        ? message.warning(`${personName(p)} is no longer a member in the identity provider; add them back there.`)
        : message.success(`Restored ${personName(p)}. Give back any role they need.`),
    onError: (err: unknown) => message.error(errorText(err)),
    onSettled: settled,
  });
  const [filter, setFilter] = useState<PeopleFilter>("all");
  const [search, setSearch] = useState("");
  const { every } = useRecordsRefetch(["policy"], [["people"]]);
  const people = useQuery({
    queryKey: peopleKeys.list(tenantId),
    queryFn: () => fetchPeople(orgScope),
    enabled: Boolean(tenantId),
    refetchInterval: every(60_000),
  });
  const devices = useQuery({
    queryKey: healthKeys.devices(tenantId),
    queryFn: () => fetchOrganizationDevices(orgScope),
    enabled: Boolean(tenantId),
    retry: false,
  });
  const services = useQuery({
    queryKey: peopleKeys.services(tenantId),
    queryFn: () => fetchPeopleServices(orgScope),
    enabled: Boolean(tenantId),
    refetchInterval: every(60_000),
    retry: false,
  });
  const devicesBy = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const d of devices.data?.devices ?? []) counts[d.principal_id] = (counts[d.principal_id] || 0) + 1;
    return counts;
  }, [devices.data]);
  const all = people.data?.people ?? [];
  const counts = peopleCounts(all);
  const shown = shownFilter(filter, counts);
  const rows = filterPeople(all, shown, search);
  const assigners = people.data?.principals ?? {};

  const dutyLink = (duty: PersonDuty) =>
    scopedPath(duty.kind === "reviewer" ? "/oversight/action-record" : "/oversight/tool-policy", orgScope);

  const columns = [
    {
      title: "Person",
      key: "person",
      sorter: (a: Person, b: Person) => personName(a).localeCompare(personName(b)),
      render: (_: unknown, p: Person) => (
        <Space orientation="vertical" size={0}>
          <Tooltip title={p.principal_id}>
            <Text strong={p.signed_in}>{personName(p)}</Text>
          </Tooltip>
          {p.email && p.display_name ? <Text type="secondary" style={{ fontSize: 12 }}>{p.email}</Text> : null}
        </Space>
      ),
    },
    {
      title: "Role",
      key: "role",
      render: (_: unknown, p: Person) => (
        <Space size={4} wrap>
          {p.admin ? <Tag color="blue">Admin</Tag> : <Text type="secondary">Member</Text>}
          {otherRoles(p).map((role) => <Tag key={role}>{role}</Tag>)}
        </Space>
      ),
    },
    {
      title: "Duties",
      key: "duties",
      render: (_: unknown, p: Person) =>
        p.duties.length === 0 ? (
          <Text type="secondary">—</Text>
        ) : (
          <Space orientation="vertical" size={0}>
            {p.duties.map((d) => (
              <Tooltip key={d.grant_id}
                       title={`Assigned by ${principalText(d.assigned_by, assigners)} on ${formatUtc(d.assigned_at)}`}>
                <Link to={dutyLink(d)}>{dutyText(d)}</Link>
              </Tooltip>
            ))}
          </Space>
        ),
    },
    {
      title: "Devices",
      key: "devices",
      align: "right" as const,
      render: (_: unknown, p: Person) =>
        devicesBy[p.principal_id] ? (
          <Link to={scopedPath("/tools/devices", orgScope)}>{devicesBy[p.principal_id]}</Link>
        ) : (
          <Text type="secondary">{devices.isError ? "—" : "0"}</Text>
        ),
    },
    {
      title: (
        <Tooltip title="What each person connected in their own Lockbox. Only they can connect, reconnect or remove a service.">
          <span>Services</span>
        </Tooltip>
      ),
      key: "services",
      render: (_: unknown, p: Person) => {
        if (services.isError) return <Text type="secondary">—</Text>;
        const held = personServices(services.data, p.principal_id);
        const missing = missingServices(services.data, p.principal_id);
        if (!held.length && !missing.length) return <Text type="secondary">None</Text>;
        return (
          <Space size={4} wrap>
            {held.map((s) => (
              <Tooltip key={s.service} title={serviceStateText(s.state)}>
                <Tag color={serviceStateColor(s.state)}>
                  {s.title}{s.state === "connected" ? "" : ` · ${serviceStateText(s.state)}`}
                </Tag>
              </Tooltip>
            ))}
            {missing.length ? (
              <Tooltip title={missingServicesText(missing)}>
                <Text type="secondary" style={{ fontSize: 12 }}>{missing.length} asked for, not connected</Text>
              </Tooltip>
            ) : null}
          </Space>
        );
      },
    },
    {
      title: "Last seen",
      key: "last_seen_at",
      sorter: (a: Person, b: Person) => (a.last_seen_at || "").localeCompare(b.last_seen_at || ""),
      render: (_: unknown, p: Person) => (p.signed_in ? seen(p.last_seen_at) : <Text type="secondary">Never signed in</Text>),
    },
    {
      title: "First seen",
      key: "first_seen_at",
      sorter: (a: Person, b: Person) => (a.first_seen_at || "").localeCompare(b.first_seen_at || ""),
      render: (_: unknown, p: Person) => seen(p.first_seen_at),
    },
    ...(people.data?.can_change_roles
      ? [{
          title: "",
          key: "actions",
          align: "right" as const,
          render: (_: unknown, p: Person) =>
            p.removed ? (
              <Button size="small" type="link" loading={restore.isPending && restore.variables?.principal_id === p.principal_id}
                      onClick={() => restore.mutate(p)}>Restore</Button>
            ) : canChangeRoles(people.data, p) ? (
              <Space size={0}>
                <Button size="small" type="link" onClick={() => setEditing(p)}>Change roles</Button>
                {onlyAdmin(all, p) && !authority.platformAdmin ? (
                  <Tooltip title="They are the only admin. Make someone else an admin first.">
                    <Button size="small" type="link" danger disabled>Remove</Button>
                  </Tooltip>
                ) : (
                  <Popconfirm
                    title={`Remove ${personName(p)} from this organization?`}
                    description={
                      <div style={{ maxWidth: 340 }}>
                        Their work here stops at once, and their roles, duties and devices go. Their conversations,
                        memory and files stay; delete those on{" "}
                        <Link to={scopedPath("/privacy", orgScope)}>Privacy</Link>.
                      </div>
                    }
                    okText="Remove"
                    okButtonProps={{ danger: true }}
                    onConfirm={() => remove.mutate(p)}
                  >
                    <Button size="small" type="link" danger
                            loading={remove.isPending && remove.variables?.principal_id === p.principal_id}>Remove</Button>
                  </Popconfirm>
                )}
              </Space>
            ) : p.member === false ? (
              <Tooltip title="The identity provider does not list them as a member of this organization.">
                <Text type="secondary">Not a member</Text>
              </Tooltip>
            ) : null,
        }]
      : []),
  ];

  return (
    <div>
      <div className="page-header">
        <Title level={2}>
          <TeamOutlined style={{ marginRight: 12 }} />
          People
        </Title>
        <Paragraph type="secondary" style={{ maxWidth: 820 }}>
          {people.data?.roles_current
            ? "This organization's members, with their roles as they are now."
            : "Everyone who has signed in, with the roles their last sign-in carried."}{" "}
          {people.data?.can_change_roles
            ? "Invite people by email, and change a person's roles or remove them on their row."
            : "People and roles are managed in your identity provider and show here at their next sign-in."}{" "}
          Roles are this organization's only: an admin of another organization is a member here.
        </Paragraph>
      </div>
      {inviting ? <InviteDialog people={all} scope={orgScope} onClose={() => setInviting(false)} /> : null}
      {editing ? (
        <RolesDialog key={editing.principal_id} person={editing} people={all} scope={orgScope}
                     platformAdmin={authority.platformAdmin} onClose={() => setEditing(null)} />
      ) : null}
      {!tenantId ? (
        <Alert type="info" showIcon title="Choose an organization in the header to see its people." />
      ) : people.isError ? (
        <Alert type="error" showIcon title="Could not load the organization's people"
               description={people.error instanceof HttpError ? people.error.message : String(people.error)} />
      ) : (
        <Card size="small">
          <Space wrap style={{ marginBottom: 12 }}>
            <Radio.Group
              size="small"
              optionType="button"
              value={shown}
              onChange={(e) => setFilter(e.target.value)}
              options={[
                { value: "all", label: `Everyone (${counts.all})` },
                { value: "admins", label: `Admins (${counts.admins})` },
                { value: "approvers", label: `Approvers (${counts.approvers})` },
                { value: "reviewers", label: `Reviewers (${counts.reviewers})` },
                ...(counts.removed ? [{ value: "removed", label: `Removed (${counts.removed})` }] : []),
              ]}
            />
            <Input.Search allowClear size="small" placeholder="Name or email" style={{ width: 240 }}
                          value={search} onChange={(e) => setSearch(e.target.value)} />
            {people.data?.can_change_roles && people.data.roles_current ? (
              <Button size="small" type="primary" icon={<UserAddOutlined />} onClick={() => setInviting(true)}>
                Invite people
              </Button>
            ) : null}
          </Space>
          {people.data?.invitations?.length ? (
            <Table<Invitation>
              rowKey="id"
              size="small"
              style={{ marginBottom: 16 }}
              title={() => <Text strong>Invited, not yet joined ({people.data?.invitations?.length})</Text>}
              dataSource={people.data.invitations}
              pagination={false}
              columns={[
                {
                  title: "Person",
                  key: "person",
                  render: (_: unknown, i: Invitation) => (
                    <Space orientation="vertical" size={0}>
                      <Text>{i.display_name || i.email}</Text>
                      {i.display_name ? <Text type="secondary" style={{ fontSize: 12 }}>{i.email}</Text> : null}
                    </Space>
                  ),
                },
                {
                  title: "Invitation",
                  key: "status",
                  render: (_: unknown, i: Invitation) =>
                    i.status === "EXPIRED" ? <Tag color="orange">{invitationState(i)}</Tag> : <Tag>{invitationState(i)}</Tag>,
                },
                {
                  title: "Roles on joining",
                  key: "roles",
                  render: (_: unknown, i: Invitation) =>
                    invitedRolesText(i) || <Text type="secondary">Member</Text>,
                },
                { title: "Sent", key: "sent_at", render: (_: unknown, i: Invitation) => seen(i.sent_at) },
                { title: "Link ends", key: "expires_at", render: (_: unknown, i: Invitation) => seen(i.expires_at) },
                {
                  title: "",
                  key: "actions",
                  align: "right" as const,
                  render: (_: unknown, i: Invitation) => (
                    <Space size={0}>
                      <Button size="small" type="link" loading={resend.isPending && resend.variables?.id === i.id}
                              onClick={() => resend.mutate(i)}>Resend</Button>
                      <Popconfirm title={`Cancel the invitation to ${i.email}?`}
                                  description="The link they were mailed stops working."
                                  okText="Cancel invitation" cancelText="Keep" okButtonProps={{ danger: true }}
                                  onConfirm={() => cancel.mutate(i)}>
                        <Button size="small" type="link" danger
                                loading={cancel.isPending && cancel.variables?.id === i.id}>Cancel</Button>
                      </Popconfirm>
                    </Space>
                  ),
                },
              ]}
            />
          ) : null}
          {people.data?.can_change_roles && !people.data.roles_current ? (
            <Alert type="warning" showIcon style={{ marginBottom: 12 }}
                   title="The identity provider could not be read."
                   description="Roles shown are the ones each person's last sign-in carried, and they cannot be changed until it answers." />
          ) : null}
          {people.data?.truncated ? (
            <Alert type="warning" showIcon style={{ marginBottom: 12 }}
                   title={`Showing the first ${all.length} people by name.`} />
          ) : null}
          <Table<Person>
            rowKey="principal_id"
            size="small"
            loading={people.isLoading}
            dataSource={rows}
            columns={columns}
            pagination={{ pageSize: 50, hideOnSinglePage: true }}
            locale={{ emptyText: all.length ? "No one matches" : "No one is in this organization yet" }}
          />
        </Card>
      )}
    </div>
  );
}
