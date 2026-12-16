/**
 * Motet - Ops Dashboard - Service Definition Dialog
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-20
 *
 * Description:
 *     Credentials › Services' Add a service and Change dialog, for the
 *     organization's admin: a service of the organization's own that its
 *     people connect in their Lockbox, with a token they make or with a
 *     sign-in through the organization's own OAuth app. Adding one starts
 *     with that choice. A sign-in's form (``SignInServiceFields``) shows the
 *     redirect URL to register with the provider; it is added with POST
 *     /api/v1/services/sign-ins and changed with PUT
 *     /api/v1/services/{service}/sign-in, and a change that moves where
 *     people sign in or where their access goes says, before saving, that
 *     everyone who signed in signs in again. A token service's form (``TokenServiceFields``)
 *     asks for a name, an id (when adding), a description, how people make
 *     a token, the exact hosts a token is sent to (at most five), the header
 *     it goes in (``Authorization: Bearer`` or one of the service's own, with
 *     the raw token) and an optional check address on one of the hosts.
 *     Saving adds it (POST /api/v1/services) or changes it (PUT
 *     /api/v1/services/{service}). A change that moves where a token goes
 *     says, before saving, that everyone who connected it is asked again.
 *     Remove first asks how many people lose their connection (GET
 *     .../removal) and says so on its button (DELETE ...?people=N).
 *
 * Dependencies:
 *     - ../api/services: addService, changeService, fetchRemoval, removeService and the form rules
 *     - ./TokenServiceFields, ./SignInServiceFields: each kind's fields
 *
 * Notes:
 *     - The rules here are the API's limits, so a mistake is said while
 *       typing; the API checks again and also resolves each host (a host
 *       that reaches a private address is refused there).
 *     - Nothing here holds a token: the dialog defines where one may go. A
 *       sign-in's client secret is written only; the API never returns it.
 */
import { useState } from "react";
import { Alert, Button, Modal, Radio, Space, Typography } from "antd";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { message } from "../antdApp";
import { errorText } from "../api/http";
import {
  EMPTY_FORM, EMPTY_SIGN_IN_FORM, addService, addSignIn, callbackUrl, changeService, changeSignIn,
  fetchRemoval, formBody, formProblems, movedWords, previewService, previewSignIn, removalWords, removeButton,
  removeService, signInBody, signInMovedWords, signInProblems, slugFromTitle,
  type ServiceRemoval, type ServiceRow, type SignInServiceForm, type TokenServiceForm,
} from "../api/services";
import type { Scope } from "../hooks/useScope";
import { SignInServiceFields } from "./SignInServiceFields";
import { TokenServiceFields } from "./TokenServiceFields";

type Kind = "token" | "sign_in";

const { Text } = Typography;

interface DialogProps {
  scope: Scope;
  /** The service to change; none to add one. */
  row?: ServiceRow | null;
  /** The organization the services are, whose address a sign-in returns to. */
  tenantId?: string;
  onClose: () => void;
}

/** Add a service, or change or remove one the organization added. */
export function ServiceDefinitionDialog({ scope, row, tenantId = "", onClose }: DialogProps) {
  const queryClient = useQueryClient();
  const adding = !row;
  const [kind, setKind] = useState<Kind>(row?.sign_in_form ? "sign_in" : "token");
  const before = row?.form ?? EMPTY_FORM;
  const [form, setForm] = useState<TokenServiceForm>(before);
  const signInBefore = row?.sign_in_form ? { ...row.sign_in_form, client_secret: "" } : EMPTY_SIGN_IN_FORM;
  const [signIn, setSignIn] = useState<SignInServiceForm>(signInBefore);
  const [touched, setTouched] = useState(false);
  const [removal, setRemoval] = useState<ServiceRemoval | null>(null);
  const secretStored = !!row?.client_secret_set;
  const problems = kind === "sign_in"
    ? signInProblems(signIn, adding, secretStored, row?.sign_in_form ?? null) : formProblems(form, adding);
  const changed = adding || (kind === "sign_in"
    ? !!signIn.client_secret || JSON.stringify(signInBody(signInBefore, false)) !== JSON.stringify(signInBody(signIn, false))
    : JSON.stringify(formBody(before, false)) !== JSON.stringify(formBody(form, false)));
  // Whether the change asks everyone again is the server's answer (the revision it would store), for the form as
  // it would be saved: nothing here guesses it.
  const body = kind === "sign_in" ? signInBody(signIn, false) : formBody(form, false);
  const preview = useQuery({
    queryKey: ["services", "preview", row?.service ?? "", kind, JSON.stringify({ ...body, client_secret: "" })],
    queryFn: () => kind === "sign_in"
      ? previewSignIn(scope, row!.service, body as SignInServiceForm)
      : previewService(scope, row!.service, body as TokenServiceForm),
    enabled: !adding && changed && problems.length === 0,
    placeholderData: keepPreviousData,
    retry: false,
  });
  const moved = !adding && changed && problems.length === 0 && !!preview.data?.asks_again;
  const callback = row?.callback_urls?.[0]
    ?? callbackUrl(window.location.origin, tenantId || "…",
      row?.service ?? `org_${signIn.id?.trim() || slugFromTitle(signIn.title) || "…"}`);
  const done = () => {
    void queryClient.invalidateQueries({ queryKey: ["services"] });
    onClose();
  };
  const save = useMutation({
    mutationFn: () => {
      if (kind === "sign_in") {
        return adding ? addSignIn(scope, signInBody(signIn, true))
          : changeSignIn(scope, row!.service, signInBody(signIn, false));
      }
      return adding ? addService(scope, formBody(form, true)) : changeService(scope, row!.service, formBody(form, false));
    },
    onSuccess: (saved) => {
      const where = kind === "sign_in" && adding && saved.callback_urls?.length
        ? ` Register ${saved.callback_urls[0]} with the provider if you haven't yet.` : "";
      message.success(adding ? `Added ${saved.title}. People can connect it from their Lockbox.${where}`
        : `Saved ${saved.title}.`);
      done();
    },
    onError: (err: unknown) => message.error(errorText(err)),
  });
  const askRemoval = useMutation({
    mutationFn: () => fetchRemoval(scope, row!.service),
    onSuccess: (found) => setRemoval(found),
    onError: (err: unknown) => message.error(errorText(err)),
  });
  const remove = useMutation({
    mutationFn: () => removeService(scope, removal!.service, removal!.people),
    onSuccess: (gone) => {
      message.success(`Removed ${gone.title}.`);
      done();
    },
    onError: (err: unknown) => {
      message.error(errorText(err));
      setRemoval(null);
    },
  });
  const edit = (next: TokenServiceForm) => {
    setTouched(true);
    setForm(next);
  };
  const editSignIn = (next: SignInServiceForm) => {
    setTouched(true);
    setSignIn(next);
  };
  const title = row?.title ?? (kind === "sign_in" ? signIn.title : form.title);
  const footer = [
    ...(adding ? [] : [
      <Button key="remove" danger loading={askRemoval.isPending} style={{ float: "left" }}
              onClick={() => askRemoval.mutate()}>
        Remove…
      </Button>,
    ]),
    <Button key="cancel" onClick={onClose}>Cancel</Button>,
    <Button key="save" type="primary" loading={save.isPending} disabled={problems.length > 0 || !changed}
            onClick={() => save.mutate()}>
      {adding ? "Add service" : "Save"}
    </Button>,
  ];
  return (
    <>
      <Modal open title={adding ? "Add a service" : `Change ${row?.title}`} footer={footer} onCancel={onClose}
             width={kind === "sign_in" ? 680 : 620} destroyOnHidden>
        <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
          {adding ? (
            <Radio.Group value={kind} onChange={(e) => setKind(e.target.value)} aria-label="How people connect it">
              <Space orientation="vertical" size={4}>
                <Radio value="token">With a token they make in the service</Radio>
                <Radio value="sign_in">By signing in, through your organization's own OAuth app</Radio>
              </Space>
            </Radio.Group>
          ) : null}
          {kind === "sign_in" ? (
            <>
              <Text type="secondary">
                People sign in from their Lockbox with an OAuth app your organization registered with the provider.
                You decide where they sign in and where their access is sent; nothing here can see it. Use this for
                a service the platform doesn't offer yet.
              </Text>
              <SignInServiceFields form={signIn} onChange={editSignIn} adding={adding} service={row?.service}
                                   callback={callback} secretStored={secretStored} />
            </>
          ) : (
            <>
              <Text type="secondary">
                People in this organization connect it in their Lockbox with a token they make in the service. You
                decide where that token is sent; nothing here can see it.
              </Text>
              <TokenServiceFields form={form} onChange={edit} adding={adding} service={row?.service} />
            </>
          )}
          {moved ? (
            <Alert type="warning" showIcon
              title={kind === "sign_in" ? signInMovedWords(title, preview.data?.connected ?? row?.connected ?? 0)
                : movedWords(form.title, preview.data?.connected ?? row?.connected ?? 0)} />
          ) : null}
          {touched && problems.length ? (
            <Alert type="info" showIcon title="Before saving"
                   description={<ul style={{ margin: 0, paddingLeft: 18 }}>{problems.map((p) => <li key={p}>{p}</li>)}</ul>} />
          ) : null}
          <Text type="secondary" style={{ fontSize: 12 }}>Adding, changing and removing a service is recorded in the Audit log.</Text>
        </Space>
      </Modal>
      {removal ? (
        <Modal open title={`Remove ${removal.title}?`} onCancel={() => setRemoval(null)}
               footer={[
                 <Button key="keep" onClick={() => setRemoval(null)}>Keep it</Button>,
                 <Button key="remove" danger type="primary" loading={remove.isPending} onClick={() => remove.mutate()}>
                   {removeButton(removal)}
                 </Button>,
               ]}>
          <Text>{removalWords(removal)}</Text>
        </Modal>
      ) : null}
    </>
  );
}
