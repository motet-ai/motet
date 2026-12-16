/**
 * Motet - Ops Dashboard - Sign-in Service Fields
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     The fields of a sign-in the organization adds with its own OAuth
 *     client, controlled by its dialog (``ServiceDefinitionDialog``), in
 *     three groups. Where people sign in: the sign-in, token and optional
 *     revocation addresses (https on exact hosts; a mistake is said while
 *     it is typed), the scopes a sign-in asks for, and the extra
 *     parameters the provider takes (offline access, the prompt, granted
 *     scopes, an audience), each from its own short list. The
 *     organization's OAuth app: the redirect URL to register with the
 *     provider (copyable), the client id, the client secret (written only;
 *     a stored one is kept when the field is left empty) and how the client
 *     authenticates. Where the access token goes: the exact hosts and the
 *     header (``ProxyFields``), and an optional check address on one of
 *     them or on the sign-in's own host.
 *
 * Dependencies:
 *     - ../api/servicesRules: the form's type, its limits and the callback URL (pure)
 *     - ./TokenServiceFields: Field and ProxyFields, shared with a token service
 *
 * Usage:
 *     <SignInServiceFields form={form} onChange={setForm} adding callback={url} secretStored={false} />
 *
 * Notes:
 *     - Nothing here reads a secret back: the API never returns it.
 *     - Each field has a label a screen reader reads (a label element, or
 *       aria-label where the control has no single input).
 */
import { Divider, Input, Radio, Select, Space, Typography } from "antd";
import {
  SIGN_IN_PARAMS, addressProblem, slugFromTitle, type SignInServiceForm,
} from "../api/servicesRules";
import { Field, ProxyFields } from "./TokenServiceFields";

const { Text } = Typography;

interface FieldsProps {
  form: SignInServiceForm;
  onChange: (form: SignInServiceForm) => void;
  adding: boolean;
  /** The service's id when changing it. */
  service?: string;
  /** The redirect URL the provider must know for this sign-in. */
  callback: string;
  /** Whether the client's secret is stored already (changing a sign-in). */
  secretStored: boolean;
}

function AddressInput({ id, value, placeholder, what, onChange }: {
  id: string; value: string; placeholder: string; what: string; onChange: (value: string) => void;
}) {
  const why = value.trim() ? addressProblem(value, what) : "";
  return (
    <>
      <Input id={id} value={value} placeholder={placeholder} status={why ? "error" : undefined}
             onChange={(e) => onChange(e.target.value)} />
      {why ? <div><Text type="danger" style={{ fontSize: 12 }}>{why}</Text></div> : null}
    </>
  );
}

/** The form's fields, controlled: what an admin says of a sign-in with the organization's own client. */
export function SignInServiceFields({ form, onChange, adding, service, callback, secretStored }: FieldsProps) {
  const set = (changes: Partial<SignInServiceForm>) => onChange({ ...form, ...changes });
  const setParam = (name: string, value: string) => {
    const params = { ...form.params };
    if (value) params[name] = value;
    else delete params[name];
    set({ params });
  };
  const prompt = form.params.prompt ? form.params.prompt.split(" ") : [];
  return (
    <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
      <Field label="Name" help="What people see in their Lockbox and on the sign-in button." htmlFor="signin-title">
        <Input id="signin-title" value={form.title} maxLength={60} placeholder="Acme CRM"
               onChange={(e) => set({ title: e.target.value })} />
      </Field>
      {adding ? (
        <Field label="Id" htmlFor="signin-id"
               help="MCP servers and bundles your organization publishes name the service by this. It can't be changed later.">
          <Input id="signin-id" addonBefore="org_" value={form.id ?? ""} maxLength={31}
                 placeholder={slugFromTitle(form.title) || "acme_crm"} onChange={(e) => set({ id: e.target.value })} />
        </Field>
      ) : (
        <Text type="secondary">Id: <Text code>{service}</Text></Text>
      )}
      <Field label="Description" help="Optional. One line on what it is for." htmlFor="signin-description">
        <Input id="signin-description" value={form.description} maxLength={200}
               onChange={(e) => set({ description: e.target.value })} />
      </Field>
      <Field label="Before signing in" htmlFor="signin-help"
             help="Optional. Shown beside the sign-in button, for example which account to use.">
        <Input.TextArea id="signin-help" value={form.help} maxLength={2000} autoSize={{ minRows: 1, maxRows: 4 }}
                        placeholder="Sign in with your Acme work account."
                        onChange={(e) => set({ help: e.target.value })} />
      </Field>

      <Divider titlePlacement="start" plain style={{ margin: "4px 0" }}>Where people sign in</Divider>
      <Field label="Sign-in address" htmlFor="signin-auth"
             help="The provider's authorization page. https, an exact host, no query.">
        <AddressInput id="signin-auth" value={form.auth_url} what="sign-in address"
                      placeholder="https://login.example.com/oauth/authorize" onChange={(v) => set({ auth_url: v })} />
      </Field>
      <Field label="Token address" htmlFor="signin-token"
             help="Where codes and refresh tokens are exchanged. A refresh token is only ever sent here.">
        <AddressInput id="signin-token" value={form.token_url} what="token address"
                      placeholder="https://login.example.com/oauth/token" onChange={(v) => set({ token_url: v })} />
      </Field>
      <Field label="Revocation address" htmlFor="signin-revoke"
             help="Optional. When a person removes their sign-in, it is revoked here. Without it, it is only deleted in Motet.">
        <AddressInput id="signin-revoke" value={form.revoke_url} what="revocation address"
                      placeholder="https://login.example.com/oauth/revoke" onChange={(v) => set({ revoke_url: v })} />
      </Field>
      <Field label="Scopes" help="What a sign-in asks for. A reconnect never asks for more than these.">
        <Select<string[]> mode="tags" aria-label="Scopes" style={{ width: "100%" }} value={form.scopes}
                          tokenSeparators={[",", " "]} open={false} suffixIcon={null} placeholder="contacts.read"
                          onChange={(scopes) => set({ scopes: scopes.map((s) => s.trim()).filter(Boolean) })} />
      </Field>
      <Field label="Extra parameters" help="Optional. Only these can be sent; Motet sets the rest of the request itself.">
        <Space wrap size="small">
          <Select aria-label="access_type" style={{ width: 200 }} value={form.params.access_type ?? ""}
                  onChange={(v: string) => setParam("access_type", v)}
                  options={[{ value: "", label: "access_type: not sent" },
                            ...SIGN_IN_PARAMS.access_type.map((v) => ({ value: v, label: `access_type: ${v}` }))]} />
          <Select<string[]> mode="multiple" aria-label="prompt" style={{ minWidth: 200 }} value={prompt}
                            placeholder="prompt: not sent" onChange={(v) => setParam("prompt", v.join(" "))}
                            options={SIGN_IN_PARAMS.prompt.map((v) => ({ value: v, label: `prompt: ${v}` }))} />
          <Select aria-label="include_granted_scopes" style={{ width: 240 }}
                  value={form.params.include_granted_scopes ?? ""}
                  onChange={(v: string) => setParam("include_granted_scopes", v)}
                  options={[{ value: "", label: "include_granted_scopes: not sent" },
                            ...SIGN_IN_PARAMS.include_granted_scopes.map((v) => ({
                              value: v, label: `include_granted_scopes: ${v}` }))]} />
          <Input aria-label="audience" style={{ width: 240 }} value={form.params.audience ?? ""}
                 placeholder="audience (optional)" onChange={(e) => setParam("audience", e.target.value.trim())} />
        </Space>
      </Field>

      <Divider titlePlacement="start" plain style={{ margin: "4px 0" }}>Your organization's OAuth app</Divider>
      <Field label="Redirect URL" help="Register this with the provider for your app before people sign in. If people open Motet at another address, register that address's too.">
        <Text code copyable={{ text: callback }} style={{ wordBreak: "break-all" }}>{callback}</Text>
      </Field>
      <Field label="Client id" htmlFor="signin-client-id">
        <Input id="signin-client-id" value={form.client_id} maxLength={256} placeholder="From the provider's app settings"
               onChange={(e) => set({ client_id: e.target.value })} />
      </Field>
      <Field label="Client secret" htmlFor="signin-client-secret"
             help={secretStored && !adding
               ? "Stored, and never shown again. Leave it empty to keep it; enter one to replace it (needed with a new client id)."
               : "Kept in your organization's Lockbox and never shown again, to you included. Only the sign-in's token address receives it."}>
        <Input.Password id="signin-client-secret" value={form.client_secret} autoComplete="new-password"
                        placeholder={secretStored && !adding ? "Stored — leave empty to keep it" : ""}
                        visibilityToggle={false} onChange={(e) => set({ client_secret: e.target.value })} />
      </Field>
      <Field label="How the client authenticates">
        <Radio.Group value={form.client_auth} aria-label="How the client authenticates"
                     onChange={(e) => set({ client_auth: e.target.value })}>
          <Space orientation="vertical" size={4}>
            <Radio value="client_secret_post">In the request body (<Text code>client_secret_post</Text>)</Radio>
            <Radio value="client_secret_basic">With HTTP Basic (<Text code>client_secret_basic</Text>)</Radio>
          </Space>
        </Radio.Group>
      </Field>

      <Divider titlePlacement="start" plain style={{ margin: "4px 0" }}>Where the access token goes</Divider>
      <ProxyFields form={form} onChange={onChange} what="access token" />
      <Field label="Check address" htmlFor="signin-check"
             help="Optional. After a sign-in, one GET is sent here with the access token to name the account: on one of the hosts above, or the provider's own userinfo address.">
        <Input id="signin-check" value={form.check_url} placeholder="https://login.example.com/oauth/userinfo"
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
