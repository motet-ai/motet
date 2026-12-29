/**
 * Motet - Ops Dashboard - App sign-ins Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     Organization › App sign-ins, for the organization's admin: the
 *     identity providers it trusts (GET /api/v1/identity-providers). A
 *     provider is the sign-in of one of the organization's own
 *     applications; a person who presents its token works in the
 *     provider's one project, on its surfaces, with the ``limited`` role.
 *
 *     Each row is the provider (its name and issuer), where its people
 *     work and the origins its application runs on, its spend limits and
 *     whether it is enabled. Add sign-in and Edit open one form with the
 *     record's fields (POST, PATCH); Disable and Enable stop and resume
 *     accepting its tokens; Delete removes a disabled one. People opens a
 *     drawer with the people it has signed in, most recently seen first,
 *     a page at a time (GET .../{id}/people), each with Sign out, Disable
 *     or Enable (POST /api/v1/grants/principals/{id}/...).
 *
 * Dependencies:
 *     - @tanstack/react-query: the providers, their people and who is disabled
 *     - ../api/identityProviders: the calls and the rules
 *     - ../api/surfaces, ../api/tenants: the surfaces and projects the form offers
 *     - ../api/costRules: formatUtc, money
 *
 * Usage:
 *     <Route path="/organization/app-sign-ins"
 *            element={<IdentityProvidersPage scope={scope} authority={authority} ownTenantId={userTenantId} />} />
 *
 * Notes:
 *     - These people are not the organization's members: they are not on
 *       Organization › People, hold no role an admin gives, and cannot
 *       sign in to Chat Explorer or Manage.
 *     - A provider's keys are read once before it is saved, so one whose
 *       keys cannot be read is refused with the reason.
 *     - Disabling a provider refuses all its people within seconds;
 *       disabling one person refuses that person whatever token they hold.
 *       Signing a person out refuses the tokens they hold now and leaves
 *       them able to sign in again.
 *     - What a person made (conversations, files, memory) stays when they
 *       are disabled or their provider is deleted; Privacy deletes it.
 *     - The people list holds those who have called Motet. Someone the
 *       application has signed in who has not used it is not listed.
 */
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Drawer,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Radio,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { ApiOutlined, PlusOutlined, ReloadOutlined } from "@ant-design/icons";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { message } from "../antdApp";
import { formatUtc, money } from "../api/costRules";
import { errorText, isClientError } from "../api/http";
import {
  AUDIENCE_CLAIMS,
  MAX_TOKEN_MINUTES,
  MIN_TOKEN_MINUTES,
  changeBody,
  changeProvider,
  createBody,
  createProvider,
  deleteProvider,
  disablePerson,
  emptyForm,
  enablePerson,
  fetchDisabledPrincipals,
  fetchProviderPeople,
  fetchProviders,
  formFromProvider,
  formProblems,
  keySourceLabel,
  peopleCountLabel,
  providerKeys,
  signOutPerson,
  subjectOf,
  tokenLifetime,
  type IdentityProvider,
  type ProviderForm,
  type ProviderPerson,
} from "../api/identityProviders";
import { scopedPath } from "../api/scope";
import { fetchSurfaces, surfacesQueryKey } from "../api/surfaces";
import { fetchTenant } from "../api/tenants";
import { PageIntro } from "../components/PageIntro";
import type { Scope } from "../hooks/useScope";

const { Title, Text, Paragraph } = Typography;

interface IdentityProvidersPageProps {
  scope: Scope;
  authority: { platformAdmin: boolean; tenantAdmin: boolean };
  ownTenantId: string | null;
}

const retry = (count: number, error: unknown) => !isClientError(error) && count < 2;

function ProviderDialog({ provider, scope, onClose }: {
  provider: IdentityProvider | null;
  scope: Scope;
  onClose: () => void;
}) {
  const adding = provider === null;
  const [form, setForm] = useState<ProviderForm>(() => (provider ? formFromProvider(provider) : emptyForm()));
  const [problems, setProblems] = useState<string[]>([]);
  const queryClient = useQueryClient();
  const set = <K extends keyof ProviderForm>(field: K, value: ProviderForm[K]) => setForm((f) => ({ ...f, [field]: value }));

  const surfaces = useQuery({ queryKey: surfacesQueryKey(scope), queryFn: () => fetchSurfaces(scope), retry });
  const tenant = useQuery({
    queryKey: ["identity-providers", scope.tenantId, "projects"],
    queryFn: () => fetchTenant(scope.tenantId as string, true),
    enabled: Boolean(scope.tenantId),
    retry,
  });
  const projects = (tenant.data?.projects ?? []).filter((p) => !p.status || p.status === "active");

  const save = useMutation({
    mutationFn: async () => {
      if (adding) return createProvider(scope, createBody(form));
      const body = changeBody(provider, form);
      return Object.keys(body).length ? changeProvider(scope, provider.provider_id, body) : provider;
    },
    onSuccess: (saved) => {
      message.success(adding ? `Added ${saved.provider_id}` : `Saved ${saved.provider_id}`);
      void queryClient.invalidateQueries({ queryKey: providerKeys.list(scope.tenantId) });
      onClose();
    },
    // The API's reason is the one to act on (an unreadable key endpoint, an issuer already taken).
    onError: (err: unknown) => setProblems([errorText(err)]),
  });

  const submit = () => {
    const found = formProblems(form, adding);
    setProblems(found);
    if (!found.length) save.mutate();
  };

  return (
    <Modal
      open
      width={680}
      title={adding ? "Add a sign-in" : `Edit ${provider.provider_id}`}
      okText={adding ? "Add sign-in" : "Save"}
      onOk={submit}
      onCancel={onClose}
      confirmLoading={save.isPending}
      destroyOnHidden
    >
      <Form layout="vertical" size="middle">
        {adding ? (
          <Form.Item label="Name" extra="How this sign-in is named in Motet: a-z, 0-9 and '-'. It cannot be changed.">
            <Input value={form.provider_id} placeholder="portal" maxLength={40}
                   onChange={(e) => set("provider_id", e.target.value)} />
          </Form.Item>
        ) : null}
        <Form.Item label="Issuer" extra="The iss claim your application's tokens carry, compared exactly.">
          <Input value={form.issuer} placeholder="https://login.acme.example" onChange={(e) => set("issuer", e.target.value)} />
        </Form.Item>
        <Space align="start" size="large" style={{ display: "flex" }}>
          <Form.Item label="Audiences" extra="One a line, up to 5. A token must carry one of them." style={{ width: 380 }}>
            <Input.TextArea value={form.audiences} rows={2} placeholder="acme-portal"
                            onChange={(e) => set("audiences", e.target.value)} />
          </Form.Item>
          <Form.Item label="Audience claim">
            <Select value={form.audience_claim} style={{ width: 140 }} onChange={(v) => set("audience_claim", v)}
                    options={AUDIENCE_CLAIMS.map((claim) => ({ value: claim, label: claim }))} />
          </Form.Item>
        </Space>
        <Form.Item label="Signing keys" extra="Motet reads the keys once before saving, and refuses a sign-in whose keys it cannot read.">
          <Radio.Group value={form.key_source} onChange={(e) => set("key_source", e.target.value)}>
            <Space orientation="vertical">
              {adding ? <Radio value="discover">Find the key endpoint from the issuer's OpenID configuration</Radio> : null}
              <Radio value="url">A key endpoint (a JWKS document)</Radio>
              <Radio value="stored">Public keys stored here, for an application that signs its own tokens</Radio>
            </Space>
          </Radio.Group>
        </Form.Item>
        {form.key_source === "url" ? (
          <Form.Item label="Key endpoint" extra="An https address on the public internet.">
            <Input value={form.jwks_url} placeholder="https://login.acme.example/.well-known/jwks.json"
                   onChange={(e) => set("jwks_url", e.target.value)} />
          </Form.Item>
        ) : null}
        {form.key_source === "stored" ? (
          <Form.Item label="Public keys" extra="Up to 5 public JWKs: RSA of 2,048 bits or more, P-256 or Ed25519. Never a private key.">
            <Input.TextArea value={form.public_keys} rows={5} style={{ fontFamily: "monospace" }}
                            placeholder='[{"kty": "OKP", "crv": "Ed25519", "kid": "2026-12", "x": "…"}]'
                            onChange={(e) => set("public_keys", e.target.value)} />
          </Form.Item>
        ) : null}
        <Space align="start" size="large" style={{ display: "flex" }}>
          <Form.Item label="Project" extra="The one project its people work in." style={{ width: 240 }}>
            <Select value={form.project_id || undefined} placeholder="Choose a project" loading={tenant.isLoading}
                    onChange={(v) => set("project_id", v)}
                    options={projects.map((p) => ({ value: p.id, label: p.name && p.name !== p.id ? `${p.name} (${p.id})` : p.id }))} />
          </Form.Item>
          <Form.Item label="Surfaces" style={{ width: 340 }}
                     extra="Up to 5. Its people reach the agents allowed on these; a chat that names none gets the first.">
            <Select mode="multiple" value={form.surfaces} placeholder="Choose surfaces" loading={surfaces.isLoading}
                    onChange={(v) => set("surfaces", v)}
                    options={(surfaces.data?.surfaces ?? []).map((s) => ({ value: s.id, label: s.id }))} />
          </Form.Item>
        </Space>
        <Form.Item label="Origins"
                   extra="The browser origins your application runs on, one a line, up to 10 (https, or http on localhost). A request from a browser must come from one of them; a backend sends none.">
          <Input.TextArea value={form.origins} rows={2} placeholder="https://portal.acme.example"
                          onChange={(e) => set("origins", e.target.value)} />
        </Form.Item>
        <Space align="start" size="large" wrap style={{ display: "flex" }}>
          <Form.Item label="Longest token lifetime" extra="Minutes, up to 24 hours.">
            <InputNumber value={form.max_token_minutes} min={MIN_TOKEN_MINUTES} max={MAX_TOKEN_MINUTES} precision={0}
                         onChange={(v) => set("max_token_minutes", v)} />
          </Form.Item>
          <Form.Item label="Name claim" extra="Shown as the person's name; none keeps no name.">
            <Input value={form.name_claim} style={{ width: 150 }} onChange={(e) => set("name_claim", e.target.value)} />
          </Form.Item>
          <Form.Item label="Daily limit" extra="All its people together. Empty: no limit.">
            <InputNumber value={form.daily_limit_usd} min={0} prefix="$" onChange={(v) => set("daily_limit_usd", v)} />
          </Form.Item>
          <Form.Item label="Monthly limit" extra="All its people together.">
            <InputNumber value={form.monthly_limit_usd} min={0} prefix="$" onChange={(v) => set("monthly_limit_usd", v)} />
          </Form.Item>
        </Space>
      </Form>
      {problems.length ? (
        <Alert type="error" showIcon title={adding ? "This sign-in was not added" : "This sign-in was not saved"}
               description={problems.length === 1 ? problems[0] : (
                 <ul style={{ margin: 0, paddingLeft: 18 }}>{problems.map((p) => <li key={p}>{p}</li>)}</ul>
               )} />
      ) : null}
    </Modal>
  );
}

function PeopleDrawer({ provider, scope, onClose }: { provider: IdentityProvider; scope: Scope; onClose: () => void }) {
  const queryClient = useQueryClient();
  const people = useInfiniteQuery({
    queryKey: providerKeys.people(scope.tenantId, provider.provider_id),
    queryFn: ({ pageParam }) => fetchProviderPeople(scope, provider.provider_id, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (last) => last.next_cursor ?? null,
    retry,
  });
  const disabled = useQuery({
    queryKey: providerKeys.disabled(scope.tenantId),
    queryFn: () => fetchDisabledPrincipals(scope),
    retry,
  });
  const cutOff = useMemo(() => new Set(disabled.data ?? []), [disabled.data]);
  const rows = useMemo(() => (people.data?.pages ?? []).flatMap((page) => page.people), [people.data]);
  const total = people.data?.pages[0]?.total ?? 0;
  const nameOf = (p: ProviderPerson) => p.display_name || subjectOf(p.principal_id, provider.provider_id);

  const act = useMutation({
    mutationFn: ({ person, action }: { person: ProviderPerson; action: "disable" | "enable" | "sign-out" }) =>
      action === "disable" ? disablePerson(scope, person.principal_id)
        : action === "enable" ? enablePerson(scope, person.principal_id)
          : signOutPerson(scope, person.principal_id),
    onSuccess: (_result, { person, action }) => {
      const name = nameOf(person);
      message.success(
        action === "disable" ? `Disabled ${name}. They are refused within 5 seconds.`
          : action === "enable" ? `Enabled ${name}. They need a new token from your application.`
            : `Signed ${name} out. The tokens they hold are refused within 5 seconds.`);
    },
    onError: (err: unknown) => message.error(errorText(err)),
    onSettled: () => void queryClient.invalidateQueries({ queryKey: providerKeys.disabled(scope.tenantId) }),
  });

  const columns: ColumnsType<ProviderPerson> = [
    {
      title: "Person",
      key: "person",
      render: (_: unknown, p) => (
        <div>
          <Text strong>{nameOf(p)}</Text>
          {cutOff.has(p.principal_id) ? <Tag color="red" style={{ marginLeft: 8 }}>Disabled</Tag> : null}
          <div>
            <Text type="secondary" copyable={{ text: p.principal_id }} style={{ fontSize: 12, fontFamily: "monospace" }}>
              {p.principal_id}
            </Text>
          </div>
        </div>
      ),
    },
    {
      title: "Last seen",
      key: "last",
      width: 190,
      render: (_: unknown, p) => (p.last_seen_at ? formatUtc(p.last_seen_at) : "—"),
    },
    {
      title: "First seen",
      key: "first",
      width: 190,
      render: (_: unknown, p) => (p.first_seen_at ? formatUtc(p.first_seen_at) : "—"),
    },
    {
      title: "",
      key: "actions",
      width: 210,
      render: (_: unknown, p) => (
        <Space>
          <Popconfirm title={`Sign ${nameOf(p)} out?`} okText="Sign out"
                      description="The tokens they hold now are refused. They can sign in to your application again."
                      onConfirm={() => act.mutate({ person: p, action: "sign-out" })}>
            <Button size="small">Sign out</Button>
          </Popconfirm>
          {cutOff.has(p.principal_id) ? (
            <Button size="small" onClick={() => act.mutate({ person: p, action: "enable" })}>Enable</Button>
          ) : (
            <Popconfirm title={`Disable ${nameOf(p)}?`} okText="Disable" okButtonProps={{ danger: true }}
                        description="Motet refuses them whatever token they hold, until you enable them. What they made stays."
                        onConfirm={() => act.mutate({ person: p, action: "disable" })}>
              <Button size="small" danger>Disable</Button>
            </Popconfirm>
          )}
        </Space>
      ),
    },
  ];

  return (
    <Drawer open size={860} onClose={onClose} title={`People of ${provider.provider_id}`}>
      <Paragraph type="secondary">
        The people who have used Motet through this sign-in, most recently seen first. They are not members of the
        organization. To delete what one of them made, copy their id and use{" "}
        <Link to={scopedPath("/privacy", scope)}>Privacy</Link>.
      </Paragraph>
      {people.isError ? (
        <Alert type="error" showIcon title="Could not load this sign-in's people" description={errorText(people.error)}
               action={<Button size="small" onClick={() => void people.refetch()}>Retry</Button>} />
      ) : (
        <>
          {disabled.isError ? (
            <Alert type="warning" showIcon style={{ marginBottom: 12 }}
                   title="Who is disabled could not be loaded, so no one is marked Disabled"
                   description={errorText(disabled.error)} />
          ) : null}
          <Text type="secondary">{people.isLoading ? "Loading…" : peopleCountLabel(rows.length, total)}</Text>
          <Table size="small" rowKey="principal_id" style={{ marginTop: 8 }} loading={people.isLoading}
                 dataSource={rows} columns={columns} pagination={false}
                 locale={{ emptyText: "No one has used this sign-in yet" }} />
          {people.hasNextPage ? (
            <div style={{ textAlign: "center", marginTop: 12 }}>
              <Button onClick={() => void people.fetchNextPage()} loading={people.isFetchingNextPage}>Show more</Button>
            </div>
          ) : null}
        </>
      )}
    </Drawer>
  );
}

export function IdentityProvidersPage({ scope, authority, ownTenantId }: IdentityProvidersPageProps) {
  const tenantId = authority.platformAdmin ? scope.tenantId : ownTenantId || scope.tenantId;
  const orgScope: Scope = useMemo(() => ({ tenantId, projectId: null }), [tenantId]);
  const queryClient = useQueryClient();
  const [dialog, setDialog] = useState<{ provider: IdentityProvider | null } | null>(null);
  const [peopleOf, setPeopleOf] = useState<IdentityProvider | null>(null);

  const providers = useQuery({
    queryKey: providerKeys.list(tenantId),
    queryFn: () => fetchProviders(orgScope),
    enabled: Boolean(tenantId),
    retry,
  });
  const settled = () => void queryClient.invalidateQueries({ queryKey: providerKeys.list(tenantId) });
  const setDisabled = useMutation({
    mutationFn: ({ provider, disabled }: { provider: IdentityProvider; disabled: boolean }) =>
      changeProvider(orgScope, provider.provider_id, { disabled }),
    onSuccess: (_result, { provider, disabled }) =>
      message.success(disabled
        ? `Disabled ${provider.provider_id}. Its tokens are refused within seconds.`
        : `Enabled ${provider.provider_id}.`),
    onError: (err: unknown) => message.error(errorText(err)),
    onSettled: settled,
  });
  const remove = useMutation({
    mutationFn: (provider: IdentityProvider) => deleteProvider(orgScope, provider.provider_id),
    onSuccess: (_result, provider) => message.success(`Deleted ${provider.provider_id}`),
    onError: (err: unknown) => message.error(errorText(err)),
    onSettled: settled,
  });

  const rows = providers.data?.providers ?? [];
  const columns: ColumnsType<IdentityProvider> = [
    {
      title: "Sign-in",
      key: "provider",
      render: (_: unknown, p) => (
        <div>
          <Text strong style={{ fontFamily: "monospace" }}>{p.provider_id}</Text>
          {p.disabled_at ? <Tag color="red" style={{ marginLeft: 8 }}>Disabled</Tag> : null}
          <div><Text type="secondary" style={{ wordBreak: "break-all" }}>{p.issuer}</Text></div>
        </div>
      ),
    },
    {
      title: "Where",
      key: "reach",
      width: 210,
      render: (_: unknown, p) => (
        <div>
          <div>Project <Text code>{p.project_id}</Text></div>
          <Space size={[4, 4]} wrap>{p.surfaces.map((s) => <Tag key={s}>{s}</Tag>)}</Space>
          {p.origins.length ? p.origins.map((o) => <div key={o}><Text type="secondary">{o}</Text></div>) : (
            <Tooltip title="No browser origin is listed, so only a backend can call Motet with this sign-in's tokens.">
              <div><Text type="secondary">Backend only</Text></div>
            </Tooltip>
          )}
        </div>
      ),
    },
    {
      title: "Tokens",
      key: "tokens",
      width: 120,
      render: (_: unknown, p) => (
        <div>
          <div>{keySourceLabel(p)}</div>
          <Text type="secondary">Up to {tokenLifetime(p.max_token_seconds)}</Text>
        </div>
      ),
    },
    {
      title: "Spend limits",
      key: "limits",
      width: 120,
      render: (_: unknown, p) =>
        p.daily_limit_usd || p.monthly_limit_usd ? (
          <div>
            {p.daily_limit_usd ? <div>{money(p.daily_limit_usd)} a day</div> : null}
            {p.monthly_limit_usd ? <div>{money(p.monthly_limit_usd)} a month</div> : null}
          </div>
        ) : <Text type="secondary">None</Text>,
    },
    {
      title: "",
      key: "actions",
      width: 170,
      render: (_: unknown, p) => (
        <Space wrap>
          <Button size="small" onClick={() => setPeopleOf(p)}>People</Button>
          <Button size="small" onClick={() => setDialog({ provider: p })}>Edit</Button>
          {p.disabled_at ? (
            <>
              <Button size="small" onClick={() => setDisabled.mutate({ provider: p, disabled: false })}>Enable</Button>
              <Popconfirm title={`Delete ${p.provider_id}?`} okText="Delete" okButtonProps={{ danger: true }}
                          description="Its people can no longer be signed in. What they made stays until you delete it in Privacy."
                          onConfirm={() => remove.mutate(p)}>
                <Button size="small" danger>Delete</Button>
              </Popconfirm>
            </>
          ) : (
            <Popconfirm title={`Disable ${p.provider_id}?`} okText="Disable" okButtonProps={{ danger: true }}
                        description="Motet refuses every token of this sign-in within seconds, until you enable it."
                        onConfirm={() => setDisabled.mutate({ provider: p, disabled: true })}>
              <Button size="small" danger>Disable</Button>
            </Popconfirm>
          )}
        </Space>
      ),
    },
  ];

  return (
    <div>
      <div className="page-header" style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start" }}>
        <div>
          <Title level={2}>
            <ApiOutlined style={{ marginRight: 12 }} />
            App sign-ins
          </Title>
          <PageIntro guide="add-an-agent-to-your-app">
            The sign-ins of your own applications that this organization trusts (identity providers). Someone your
            application has signed in uses Motet through it, in one project, with their own conversations and files.
            Your staff do not sign in this way: they are on People.
          </PageIntro>
        </div>
        <Space>
          <Button icon={<ReloadOutlined />} onClick={() => void providers.refetch()} loading={providers.isFetching}
                  disabled={!tenantId}>
            Refresh
          </Button>
          <Button type="primary" icon={<PlusOutlined />} disabled={!tenantId} onClick={() => setDialog({ provider: null })}>
            Add sign-in
          </Button>
        </Space>
      </div>
      {dialog ? (
        <ProviderDialog key={dialog.provider?.provider_id ?? "new"} provider={dialog.provider} scope={orgScope}
                        onClose={() => setDialog(null)} />
      ) : null}
      {peopleOf ? <PeopleDrawer provider={peopleOf} scope={orgScope} onClose={() => setPeopleOf(null)} /> : null}
      {!tenantId ? (
        <Alert type="info" showIcon title="Choose an organization in the header to see its app sign-ins." />
      ) : providers.isError ? (
        <Alert type="error" showIcon title="Could not load the organization's app sign-ins"
               description={errorText(providers.error)}
               action={<Button size="small" onClick={() => void providers.refetch()}>Retry</Button>} />
      ) : (
        <Card size="small">
          <Table size="small" tableLayout="fixed" rowKey="provider_id" loading={providers.isLoading} dataSource={rows} columns={columns}
                 pagination={false}
                 locale={{ emptyText: "No app sign-in yet. Add one to let your application's users reach your agents." }} />
          <Paragraph type="secondary" style={{ marginTop: 12, marginBottom: 0 }}>
            An organization has at most 10. Everyone a sign-in brings has the same access: none can be given a role or
            made an admin.
          </Paragraph>
        </Card>
      )}
    </div>
  );
}
