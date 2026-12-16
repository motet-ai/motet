/**
 * Motet - Ops Dashboard - Token Service Fields
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     The fields of a token service the organization adds, controlled by
 *     its dialog (``ServiceDefinitionDialog``): a name, an id (only when
 *     adding; made from the name when left empty), a description, how
 *     people make a token, the exact hosts a token is sent to (at most
 *     five; a host that is a pattern, an address or has a scheme is said
 *     while it is typed), where the token goes in a request
 *     (``Authorization: Bearer`` or a header of the service's own with the
 *     raw token) and an optional check address on one of the hosts.
 *     ``ProxyFields`` (the hosts and the header) and ``Field`` are shared
 *     with a sign-in's fields (``SignInServiceFields``).
 *
 * Dependencies:
 *     - ../api/servicesRules: the form's type and its limits (pure)
 *
 * Usage:
 *     <TokenServiceFields form={form} onChange={setForm} adding />
 *
 * Notes:
 *     - Each field has a label a screen reader reads (a label element, or
 *       aria-label where the control has no single input).
 */
import { Input, Radio, Select, Space, Typography } from "antd";
import type { ReactNode } from "react";
import { MAX_HOSTS, hostProblem, slugFromTitle, type TokenServiceForm } from "../api/servicesRules";

const { Text } = Typography;

interface FieldsProps {
  form: TokenServiceForm;
  onChange: (form: TokenServiceForm) => void;
  /** Adding a service: its id can be chosen. Changing one: its id is shown. */
  adding: boolean;
  /** The service's id when changing it. */
  service?: string;
}

export function Field({ label, help, children, htmlFor }: { label: string; help?: string; children: ReactNode;
                                                      htmlFor?: string }) {
  return (
    <div className="service-field">
      <label htmlFor={htmlFor}><Text strong>{label}</Text></label>
      <div style={{ marginTop: 4 }}>{children}</div>
      {help ? <Text type="secondary" style={{ fontSize: 12 }}>{help}</Text> : null}
    </div>
  );
}

/** What both kinds of service say of where a credential goes: the hosts, and the header it goes in. */
export interface ProxyForm {
  hosts: string[];
  header_format: "bearer" | "named";
  header_name: string;
}

/** The hosts a credential is sent to and the header it goes in, shared by a token service and a sign-in.
 *  ``what`` names the credential ("token", "access token"). */
export function ProxyFields<F extends ProxyForm>({ form, onChange, what = "token" }: {
  form: F; onChange: (form: F) => void; what?: string;
}) {
  const set = (changes: Partial<ProxyForm>) => onChange({ ...form, ...changes });
  const hostErrors = form.hosts.map(hostProblem).filter(Boolean);
  const label = `Hosts the ${what} is sent to`;
  return (
    <>
      <Field label={label}
             help={`Each person's ${what} goes to these hosts and nowhere else. Exact names like api.example.com, at most ${MAX_HOSTS}. A use held to reading may send GET and HEAD.`}>
        <Select<string[]> mode="tags" aria-label={label} style={{ width: "100%" }}
                          value={form.hosts} tokenSeparators={[",", " "]} open={false} suffixIcon={null}
                          placeholder="api.example.com"
                          status={hostErrors.length ? "error" : undefined}
                          onChange={(hosts) => set({ hosts: hosts.map((h) => h.trim().toLowerCase()).filter(Boolean) })} />
        {hostErrors.length ? <div><Text type="danger" style={{ fontSize: 12 }}>{hostErrors[0]}</Text></div> : null}
      </Field>
      <Field label={`Where the ${what} goes in a request`}>
        <Radio.Group value={form.header_format} onChange={(e) => set({ header_format: e.target.value })}
                     aria-label={`Where the ${what} goes in a request`}>
          <Space orientation="vertical" size={4}>
            <Radio value="bearer"><Text code>Authorization: Bearer &lt;token&gt;</Text></Radio>
            <Radio value="named">A header of the service's own, with the token as it is</Radio>
          </Space>
        </Radio.Group>
        {form.header_format === "named" ? (
          <div style={{ marginTop: 8, marginLeft: 24 }}>
            <Input aria-label="Header name" value={form.header_name} maxLength={64} placeholder="X-API-Key"
                   style={{ maxWidth: 260 }} onChange={(e) => set({ header_name: e.target.value })} />
          </div>
        ) : null}
      </Field>
    </>
  );
}

/** The form's fields, controlled: what an admin says of a token service. */
export function TokenServiceFields({ form, onChange, adding, service }: FieldsProps) {
  const set = (changes: Partial<TokenServiceForm>) => onChange({ ...form, ...changes });
  return (
    <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
      <Field label="Name" help="What people see in their Lockbox." htmlFor="service-title">
        <Input id="service-title" value={form.title} maxLength={60} placeholder="Acme CRM"
               onChange={(e) => set({ title: e.target.value })} />
      </Field>
      {adding ? (
        <Field label="Id" htmlFor="service-id"
               help="MCP servers and bundles your organization publishes name the service by this. It can't be changed later.">
          <Input id="service-id" addonBefore="org_" value={form.id ?? ""} maxLength={31}
                 placeholder={slugFromTitle(form.title) || "acme_crm"}
                 onChange={(e) => set({ id: e.target.value })} />
        </Field>
      ) : (
        <Text type="secondary">Id: <Text code>{service}</Text></Text>
      )}
      <Field label="Description" help="Optional. One line on what it is for." htmlFor="service-description">
        <Input id="service-description" value={form.description} maxLength={200}
               onChange={(e) => set({ description: e.target.value })} />
      </Field>
      <Field label="How to make a token" htmlFor="service-help"
             help="Shown beside the token field. Say where in the service people create a token and what it needs.">
        <Input.TextArea id="service-help" value={form.help} maxLength={2000} autoSize={{ minRows: 2, maxRows: 6 }}
                        placeholder="In Acme CRM, open Settings › API tokens and create a read token."
                        onChange={(e) => set({ help: e.target.value })} />
      </Field>
      <ProxyFields form={form} onChange={onChange} />
      <Field label="Check address" htmlFor="service-check"
             help="Optional. When someone saves a token, one GET is sent here with it: 200 means it works, 401 means it doesn't. It must be on one of the hosts above.">
        <Input id="service-check" value={form.check_url} placeholder="https://api.example.com/me"
               onChange={(e) => set({ check_url: e.target.value })} />
        {form.check_url.trim() ? (
          <Input aria-label="Field naming the account" value={form.account_field} maxLength={64}
                 placeholder="Field of the answer that names the account, like email (optional)"
                 style={{ marginTop: 8 }} onChange={(e) => set({ account_field: e.target.value })} />
        ) : null}
      </Field>
    </Space>
  );
}
