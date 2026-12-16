/**
 * Motet - Ops Dashboard - Add or Review an Organization's MCP Server
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     The drawer a tenant admin adds one of the organization's own MCP
 *     servers with, and reviews one again: Where (by URL, then Check; from
 *     an image by digest with the program it runs; or from a PyPI or npm
 *     package at one exact version with the executable it runs; each with
 *     its arguments, plain environment and seat size (the classes the
 *     organization's plan allows, and the one it already runs in), checked
 *     as it is typed; an id), Sign-in (nothing, a key, for an
 *     image server the variable its key goes in, or for OAuth the
 *     organization's sign-in and the admin's own account), Review tools
 *     (each tool raw, on or off, its rule, what changed since the last
 *     review) and Turn on (for OAuth, a People's accounts line laid out as
 *     a package's "What it reaches": the server, each person's own
 *     sign-in; otherwise who shares an instance: the organization, each
 *     project or each person; whether it is shared and released when
 *     idle or one per conversation; and whether the organization trusts
 *     it to change its tools while it runs, ``TrustChangesSwitch``, and
 *     lets it ask people questions during a call, ``QuestionsSwitch``). Turning it on publishes the
 *     reviewed version through ``PUT /api/v1/mcp/tenant-servers/{id}``.
 *     Where also takes an MCP Registry server.json (Import a server.json:
 *     its remotes and packages as choices, one of which fills the form,
 *     with what the file leaves to fill in) and resolves an image named by
 *     tag to the digest it names now, filling in the program the image
 *     declares (Resolve).
 *
 * Usage:
 *     <TenantServerDrawer open tenantId="acme" server={null} sizeClasses={list.size_classes} onClose={...} onDone={...} />   // add
 *     <TenantServerDrawer open tenantId="acme" server={linear} onClose={...} onDone={...} /> // review again
 *
 * Notes:
 *     - Review shows the server's own descriptions raw: the model reads only
 *       the text reviewed here, and review limits what the model is offered,
 *       not what the server does behind a reviewed name.
 *     - An OAuth server runs one instance per person; its tools are listed
 *       with the admin's own connected account.
 *     - Reviewing a remote server that signs in with nothing or a stored key
 *       lists its tools as the drawer opens; an OAuth one lists them once
 *       the admin's account is connected. An image server lists its tools
 *       when asked: listing publishes a draft version (its image copied or
 *       its package built and audited, then run once in its own seat),
 *       which takes a while.
 */
import { useEffect, useRef, useState } from "react";
import { Alert, Button, Drawer, Input, Radio, Select, Space, Steps, Typography } from "antd";
import { QuestionsSwitch } from "./QuestionsSwitch";
import { TrustChangesSwitch } from "./TrustChangesSwitch";
import { useQuery } from "@tanstack/react-query";
import { connectInPopup } from "@motet/client";
import {
  connectedHere, importServerJson, probeTenantServer, resolveImage, reviewListing, setUpSignIn, turnOnTenantServer,
  type ImportChoice, type ImportResult,
  type ChangeKind, type ManualClient, type ProbeResult, type ServerAuth, type ServerKind,
  type Lifetime, type Share, type TenantServer, type ReviewedTool, type SignInSummary,
} from "../../api/tenantServers";
import { DeployApiError } from "../../api/deploy";
import { ReviewToolsTable } from "./ReviewToolsTable";
import { ReachRow } from "../bundles/reach";
import { errorText, getAuthHeaders } from "../../api/http";
import { SeatRunFields } from "./SeatRunFields";
import {
  imageBlockFrom, imageFormFrom, imageFormProblem, imageRefProblem, packageFormProblem, parseServerJson, resolvableTag,
  patchTool, peopleAccountWords, reviewRows, type ImageForm,
  serverIdProblem, signInEntry, signInSentence, suggestPackageServerId, suggestServerId,
} from "../../api/tenantServerRules";

const { Text, Paragraph } = Typography;

interface Props {
  open: boolean;
  tenantId: string | null;
  /** The server to review again, or null to add one. */
  server: TenantServer | null;
  /** The seat classes the organization's plan allows a server it adds (the listing's ``size_classes``). */
  sizeClasses?: readonly string[] | null;
  onClose: () => void;
  onDone: (server: TenantServer) => void;
}

const CLIENT_WORDS: Record<string, string> = {
  metadata_document: "this stack's client document (nothing to register)",
  dynamic: "a client it registers for us",
  manual: "a client you register with the provider",
};

export function TenantServerDrawer({ open, tenantId, server, sizeClasses, onClose, onDone }: Props) {
  const reviewing = server !== null;
  // The seat classes offered: the plan's, with the class the server already runs in kept.
  const offeredClasses = server?.size_classes ?? sizeClasses;
  const keptClass = server?.kind === "image" ? server.image?.size_class : null;
  const [step, setStep] = useState(0);
  const [kind, setKind] = useState<ServerKind>("remote");
  const [serverId, setServerId] = useState("");
  const [url, setUrl] = useState("");
  // A server in its own seat runs an image by digest, or a package the platform builds into one.
  const [form, setForm] = useState<ImageForm>(() => imageFormFrom(null));
  const patchForm = (patch: Partial<ImageForm>) => setForm((current) => ({ ...current, ...patch }));
  const { imageRef, fromPackage, pkg, command, keyEnv } = form;
  const [importText, setImportText] = useState<string | null>(null);
  const [imported, setImported] = useState<ImportResult | null>(null);
  const [needs, setNeeds] = useState<string[]>([]);
  const [resolvedFrom, setResolvedFrom] = useState("");
  const [probe, setProbe] = useState<ProbeResult | null>(null);
  const [auth, setAuth] = useState<ServerAuth>("none");
  const [key, setKey] = useState("");
  const [keyHeader, setKeyHeader] = useState("");
  const [signIn, setSignIn] = useState<SignInSummary | null>(null);
  const [needsClient, setNeedsClient] = useState(false);
  const [client, setClient] = useState<ManualClient>({ client_id: "" });
  const [waitingForConnect, setWaitingForConnect] = useState(false);
  const [rows, setRows] = useState<ReviewedTool[]>([]);
  const [changeOf, setChangeOf] = useState<Record<string, ChangeKind>>({});
  const [removed, setRemoved] = useState<string[]>([]);
  const [visibility, setVisibility] = useState<Share>("tenant");
  const [lifetime, setLifetime] = useState<Lifetime>("idle_timeout");
  const [trust, setTrust] = useState(false);
  const [questions, setQuestions] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const listedOnOpen = useRef(false);

  useEffect(() => {
    if (!open) return;
    listedOnOpen.current = false;
    setError(null);
    setProbe(null);
    setSignIn(null);
    setNeedsClient(false);
    setClient({ client_id: "" });
    setRows([]);
    setChangeOf({});
    setRemoved([]);
    setKey("");
    setWaitingForConnect(false);
    setImportText(null);
    setImported(null);
    setNeeds([]);
    setResolvedFrom("");
    setTrust(Boolean(server?.trust_changes));
    setQuestions(server?.questions !== false);
    setKind(server?.kind ?? "remote");
    setForm(imageFormFrom(server?.kind === "image" ? server.image : null));
    if (server) {
      setServerId(server.server_id);
      setUrl(server.url);
      setAuth(server.auth);
      setKeyHeader(server.key_header);
      setVisibility(server.visibility);
      setLifetime(server.lifecycle_duration ?? "idle_timeout");
      setStep(server.auth === "oauth" ? 1 : 2);
    } else {
      setServerId("");
      setUrl("");
      setAuth("none");
      setKeyHeader("");
      setVisibility("tenant");
      setLifetime("idle_timeout");
      setStep(0);
    }
  }, [open, server]);

  const connected = useQuery({
    queryKey: ["tenant-server-connected", serverId],
    queryFn: () => connectedHere(signInEntry(serverId)),
    enabled: open && auth === "oauth" && (signIn !== null || reviewing),
    refetchInterval: waitingForConnect ? 2000 : false,
  });
  useEffect(() => {
    if (connected.data) setWaitingForConnect(false);
  }, [connected.data]);

  const idProblem = reviewing ? null : serverIdProblem(serverId);
  const imageProblem = kind !== "image" ? null
    : fromPackage ? packageFormProblem(pkg.registry, pkg.name, pkg.version, form.envText)
    : imageFormProblem(imageRef, command, form.envText);
  // An image server signs in with its own key when the admin names the variable it goes in.
  useEffect(() => {
    if (kind === "image") setAuth(keyEnv.trim() ? "key" : "none");
  }, [kind, keyEnv]);

  // A key server sends the key the admin typed (kept when empty) and the header it goes in.
  const keyFields = () => auth !== "key" ? {} : {
    ...(key ? { key } : {}),
    ...(keyHeader ? { key_header: keyHeader } : {}),
  };

  async function run<T>(work: () => Promise<T>): Promise<T | undefined> {
    setBusy(true);
    setError(null);
    try {
      return await work();
    } catch (e) {
      setError(errorText(e));
      return undefined;
    } finally {
      setBusy(false);
    }
  }

  const readImport = () => run(async () => {
    const parsed = parseServerJson(importText ?? "");
    if (parsed.problem) throw new Error(parsed.problem);
    setImported(await importServerJson(tenantId, parsed.doc));
  });

  // A server.json choice fills the form; the admin still checks, signs in and reviews as for any server.
  const useChoice = (choice: ImportChoice) => {
    setKind(choice.kind);
    setProbe(null);
    if (!serverId && imported?.suggested_id) setServerId(imported.suggested_id);
    if (choice.kind === "remote") {
      setUrl(choice.url);
      setKeyHeader(choice.key_header);
    } else if (choice.image) {
      const image = choice.image;
      // An image choice keeps the package typed so far; a package choice fills it.
      setForm((current) => ({ ...imageFormFrom(image), pkg: image.package ?? current.pkg }));
    }
    setNeeds(choice.needs);
    setImportText(null);
    setImported(null);
  };

  const resolveTag = () => run(async () => {
    const found = await resolveImage(tenantId, imageRef);
    setResolvedFrom(found.tag ? `${imageRef}` : "");
    patchForm({
      imageRef: found.ref,
      ...(!command.trim() ? { command: found.command, ...(!form.argsText.trim() ? { argsText: found.args.join("\n") } : {}) } : {}),
    });
  });

  const check = () => run(async () => {
    const found = await probeTenantServer(tenantId, url);
    setProbe(found);
    setAuth(found.auth);
    return found;
  });

  const prepareSignIn = () => run(async () => {
    try {
      setSignIn(await setUpSignIn(tenantId, serverId, url, needsClient ? client : undefined));
    } catch (e) {
      if (e instanceof DeployApiError && e.status === 409) {
        setNeedsClient(true);
      }
      throw e;
    }
  });

  const loadReview = () => run(async () => {
    const found = kind === "image"
      ? await reviewListing(tenantId, { server_id: serverId, kind, url: "", image: imageBlockFrom(form), auth })
      : await reviewListing(tenantId, { server_id: serverId, kind, url, auth, ...keyFields() });
    setRows(reviewRows(found.tools, server?.tools));
    setChangeOf(Object.fromEntries(found.tools.filter((t) => t.change).map((t) => [t.name, t.change as ChangeKind])));
    setRemoved(found.removed ?? []);
    setStep(2);
  });

  // Review of a server that needs no sign-in of the admin's own lists its tools as it opens; the
  // state check waits for the open reset, so it never lists the server shown before.
  useEffect(() => {
    if (!open || !server || server.kind === "image" || step !== 2 || rows.length > 0 || listedOnOpen.current) return;
    if (serverId !== server.server_id || url !== server.url) return;
    listedOnOpen.current = true;
    void loadReview();
    // loadReview reads this render's state; the effect runs once per open on the values above.
  }, [open, server, step, rows.length, serverId, url]);

  const turnOn = () => run(async () => {
    const done = await turnOnTenantServer(tenantId, serverId, {
      kind, url: kind === "image" ? "" : url, auth, tools: rows,
      ...(kind === "image" ? { image: imageBlockFrom(form) } : {}),
      visibility: auth === "oauth" ? "user" : visibility,
      lifecycle_duration: lifetime,
      trust_changes: trust,
      questions,
      ...keyFields(),
    });
    onDone(done);
  });

  const setRow = (name: string, patch: Partial<ReviewedTool>) => setRows((current) => patchTool(current, name, patch));

  const offered = rows.filter((r) => r.state === "offered").length;
  const signInReady = auth !== "oauth" || Boolean(connected.data);
  const keyGiven = auth !== "key" || Boolean(key) || Boolean(reviewing && server?.key_stored);
  // A remote key server is listed with its key; an image server is listed without it and needs it to turn on.
  const keyReady = kind === "image" || keyGiven;


  const steps = [
    { title: "Where" },
    { title: "Sign-in" },
    { title: "Review tools" },
    { title: "Turn on" },
  ];

  return (
    <Drawer open={open} onClose={onClose} size="large" destroyOnHidden
      title={reviewing ? `Review ${server?.server_id}` : "Add MCP server"}>
      <Steps current={step} items={steps} size="small" style={{ marginBottom: 24 }} />
      {error && <Alert type="error" showIcon title={error} style={{ marginBottom: 16 }} />}

      {step === 0 && (
        <Space orientation="vertical" style={{ width: "100%" }}>
          {!reviewing && importText === null && (
            <Button type="link" style={{ padding: 0 }} onClick={() => setImportText("")}>Import a server.json</Button>
          )}
          {importText !== null && (
            <Space orientation="vertical" style={{ width: "100%" }}>
              <Text>Paste the server's server.json (the MCP Registry's description of it)</Text>
              <Input.TextArea rows={6} value={importText} onChange={(e) => setImportText(e.target.value)} />
              <Space>
                <Button onClick={readImport} loading={busy} disabled={!importText.trim()}>Read it</Button>
                <Button type="link" onClick={() => { setImportText(null); setImported(null); }}>Cancel</Button>
              </Space>
              {imported && (
                <Space orientation="vertical" style={{ width: "100%" }}>
                  <Text strong>{imported.title || imported.name} {imported.version}</Text>
                  <Text type="secondary">{imported.description}</Text>
                  {imported.choices.map((choice, i) => (
                    <Alert key={i} type={choice.supported ? "info" : "warning"} showIcon
                      title={choice.label}
                      description={choice.supported
                        ? (choice.needs.length ? `Still to fill in: ${choice.needs.join("; ")}` : undefined)
                        : choice.why_not}
                      action={choice.supported
                        ? <Button size="small" onClick={() => useChoice(choice)}>Use this</Button>
                        : undefined} />
                  ))}
                </Space>
              )}
            </Space>
          )}
          {needs.length > 0 && (
            <Alert type="warning" showIcon title="From the server.json, still to fill in"
              description={needs.join("; ")} closable onClose={() => setNeeds([])} />
          )}
          <Radio.Group value={kind === "remote" ? "remote" : fromPackage ? "package" : "image"} optionType="button"
            onChange={(e) => {
              setKind(e.target.value === "remote" ? "remote" : "image");
              patchForm({ fromPackage: e.target.value === "package" });
              setProbe(null);
            }}>
            <Radio value="remote">By URL</Radio>
            <Radio value="image">From an image</Radio>
            <Radio value="package">From a package</Radio>
          </Radio.Group>
          {kind === "remote" ? (
            <>
              <Text>The server's URL (Streamable HTTP, https)</Text>
              <Input placeholder="https://mcp.example.com/mcp" value={url}
                onChange={(e) => {
                  setUrl(e.target.value);
                  if (!serverId || serverId === suggestServerId(url)) setServerId(suggestServerId(e.target.value));
                }} />
            </>
          ) : fromPackage ? (
            <>
              <Text>The package, from PyPI or npm's public registry, at one exact version</Text>
              <Space.Compact style={{ width: "100%" }}>
                <Select style={{ width: 110 }} value={pkg.registry}
                  onChange={(registry) => patchForm({ pkg: { ...pkg, registry } })}
                  options={[{ value: "npm", label: "npm" }, { value: "pypi", label: "PyPI" }]} />
                <Input placeholder={pkg.registry === "npm" ? "@scope/server" : "mcp-server-x"} value={pkg.name}
                  onChange={(e) => {
                    const name = e.target.value.trim();
                    if (!serverId || serverId === suggestPackageServerId(pkg.name)) setServerId(suggestPackageServerId(name));
                    patchForm({ pkg: { ...pkg, name } });
                  }} />
                <Input style={{ width: 140 }} placeholder="1.2.3" value={pkg.version}
                  onChange={(e) => patchForm({ pkg: { ...pkg, version: e.target.value.trim() } })} />
              </Space.Compact>
              <Text type="secondary">Its executable to run (its only one, or the one named after it, when empty)</Text>
              <Input placeholder="server-x" value={pkg.bin}
                onChange={(e) => patchForm({ pkg: { ...pkg, bin: e.target.value.trim() } })} />
              <SeatRunFields form={form} onChange={patchForm} sizeClasses={offeredClasses} keep={keptClass} />
            </>
          ) : (
            <>
              <Text>The image, by digest, on a registry this stack pulls from</Text>
              <Space.Compact style={{ width: "100%" }}>
                <Input placeholder="ghcr.io/owner/server:1.2.0 or ...@sha256:..." value={imageRef}
                  status={imageRef && imageRefProblem(imageRef) && !resolvableTag(imageRef) ? "error" : ""}
                  onChange={(e) => {
                    patchForm({ imageRef: e.target.value.trim() });
                    setResolvedFrom("");
                    if (!serverId || serverId === suggestServerId(imageRef)) setServerId(suggestServerId(e.target.value.trim()));
                  }} />
                {resolvableTag(imageRef) && <Button onClick={resolveTag} loading={busy}>Resolve</Button>}
              </Space.Compact>
              {resolvedFrom && <Text type="secondary">Resolved from {resolvedFrom}</Text>}
              {resolvableTag(imageRef) && (
                <Text type="secondary">A tag can move: Resolve pins the digest it names now.</Text>
              )}
              <Text>The program it runs (its seat runs this, not the image's entrypoint)</Text>
              <Input placeholder="/usr/local/bin/server" value={command} onChange={(e) => patchForm({ command: e.target.value })} />
              <SeatRunFields form={form} onChange={patchForm} sizeClasses={offeredClasses} keep={keptClass} />
            </>
          )}
          <Text>Its id: its tools are named <Text code>mcp.{serverId || "<id>"}.&lt;tool&gt;</Text></Text>
          <Input value={serverId} onChange={(e) => setServerId(e.target.value.trim())}
            status={idProblem && serverId ? "error" : ""} />
          {idProblem && serverId && <Text type="danger">{idProblem}</Text>}
          {kind === "image" && imageProblem && (imageRef || command || pkg.name || pkg.version)
            && <Text type="danger">{imageProblem}</Text>}
          {kind === "remote" ? (
            <Button onClick={check} loading={busy} disabled={!url || Boolean(idProblem)}>Check</Button>
          ) : (
            <Text type="secondary">
              {fromPackage
                ? "Listing its tools builds the package (resolved with hashes, install scripts off), audits its "
                  + "dependencies, and runs it once in its own seat."
                : "Listing its tools copies the image into this stack, checks its size, platform and signature, and "
                  + "runs it once in its own seat."}
            </Text>
          )}
          {probe && (
            <Alert type="info" showIcon
              title={signInSentence(probe.auth)}
              description={probe.oauth
                ? `At ${probe.oauth.issuer}, with ${CLIENT_WORDS[probe.oauth.client] ?? probe.oauth.client}.`
                : probe.auth === "none" ? `It lists ${probe.tools.length} tools without signing in.` : undefined} />
          )}
          <Button type="primary" onClick={() => setStep(1)}
            disabled={Boolean(idProblem) || (kind === "remote" ? !probe : Boolean(imageProblem))}>
            Next
          </Button>
        </Space>
      )}

      {step === 1 && (
        <Space orientation="vertical" style={{ width: "100%" }}>
          {kind === "image" && (
            <>
              <Text>The environment variable its key goes in (none when it needs no key)</Text>
              <Input placeholder="SERVER_API_KEY" value={keyEnv} onChange={(e) => patchForm({ keyEnv: e.target.value.trim() })} />
              {keyEnv && (
                <>
                  <Text>{reviewing && server?.key_stored ? "A key is stored. Enter one only to replace it." : "The key"}</Text>
                  <Input.Password value={key} onChange={(e) => setKey(e.target.value)} autoComplete="off" />
                  <Text type="secondary">Stored when you turn it on; its tools are listed without it.</Text>
                </>
              )}
            </>
          )}
          {kind === "remote" && auth === "none" && <Text>This server needs no sign-in.</Text>}
          {kind === "remote" && auth === "key" && (
            <>
              <Text>{reviewing && server?.key_stored ? "A key is stored. Enter one only to replace it." : "The server's key"}</Text>
              <Input.Password value={key} onChange={(e) => setKey(e.target.value)} autoComplete="off" />
              <Text type="secondary">The header it goes in (Authorization, as Bearer, when empty)</Text>
              <Input value={keyHeader} placeholder="Authorization" onChange={(e) => setKeyHeader(e.target.value)} />
            </>
          )}
          {auth === "oauth" && (
            <>
              <Paragraph>
                Each person connects their own account; the server runs one instance per person. You connect
                yours to list its tools for review.
              </Paragraph>
              {!reviewing && !signIn && (
                <>
                  {needsClient && (
                    <Space orientation="vertical" style={{ width: "100%" }}>
                      <Alert type="warning" showIcon title="This provider registers no clients itself"
                        description="Register an OAuth client with the provider, with the redirect URL below, and enter it here." />
                      <Text copyable>{`${window.location.origin}/api/v1/oauth/callback`}</Text>
                      <Input placeholder="Client id" value={client.client_id}
                        onChange={(e) => setClient({ ...client, client_id: e.target.value })} />
                      <Input.Password placeholder="Client secret (when it has one)" value={client.client_secret ?? ""}
                        onChange={(e) => setClient({ ...client, client_secret: e.target.value })} autoComplete="off" />
                    </Space>
                  )}
                  <Button onClick={prepareSignIn} loading={busy} disabled={needsClient && !client.client_id}>
                    Set up sign-in
                  </Button>
                </>
              )}
              {(signIn || reviewing) && (
                <Space orientation="vertical">
                  {signIn && <Text type="secondary">Signs in at {signIn.issuer}</Text>}
                  {connected.data ? (
                    <Alert type="success" showIcon title="Your account is connected" />
                  ) : (
                    <Button type="primary" loading={waitingForConnect}
                      onClick={() => {
                        setWaitingForConnect(true);
                        connectInPopup({ headers: getAuthHeaders() }, signInEntry(serverId), (e) => {
                          setWaitingForConnect(false);
                          setError(errorText(e));
                        });
                      }}>
                      Connect your account
                    </Button>
                  )}
                </Space>
              )}
            </>
          )}
          <Space>
            {!reviewing && <Button onClick={() => setStep(0)}>Back</Button>}
            <Button type="primary" onClick={loadReview} loading={busy} disabled={!signInReady || !keyReady}>
              List its tools
            </Button>
          </Space>
        </Space>
      )}

      {step === 2 && (
        <Space orientation="vertical" style={{ width: "100%" }}>
          {rows.length === 0 ? (
            <Space orientation="vertical">
              <Button type="primary" onClick={loadReview} loading={busy}>List its tools</Button>
              {kind === "image" && busy && (
                <Text type="secondary">
                  {fromPackage
                    ? "Building and auditing the package, then listing it in its own seat. This can take a few minutes."
                    : "Copying, checking and listing the image in its own seat. This can take a minute."}
                </Text>
              )}
            </Space>
          ) : (
            <>
              <Paragraph type="secondary" style={{ marginBottom: 0 }}>
                Descriptions are the server's own text, shown as it sent them. Agents read only the text reviewed
                here. Review limits what agents are offered, not what the server does behind a tool's name;
                approvals and the action record still apply.
              </Paragraph>
              {removed.length > 0 && (
                <Alert type="warning" showIcon title="No longer listed"
                  description={`${removed.join(", ")}: the server stopped listing these; they are not offered.`} />
              )}
              <ReviewToolsTable rows={rows} changeOf={changeOf} onChange={setRow}
                pagination={{ pageSize: 50, hideOnSinglePage: true }} />
              <Space>
                {!reviewing || auth === "oauth" ? <Button onClick={() => setStep(1)}>Back</Button> : null}
                <Button type="primary" onClick={() => setStep(3)}>Next ({offered} on)</Button>
              </Space>
            </>
          )}
        </Space>
      )}

      {step === 3 && (
        <Space orientation="vertical" style={{ width: "100%" }}>
          {auth === "oauth" ? (
            <ReachRow label="People's accounts">
              <Text>{peopleAccountWords({ name: serverId || "Its sign-in" }, { auth })}</Text>
            </ReachRow>
          ) : (
            <>
              <Text>Who shares one instance</Text>
              <Radio.Group value={visibility} onChange={(e) => setVisibility(e.target.value)}>
                <Radio value="tenant">The whole organization</Radio>
                <Radio value="project">Each project its own</Radio>
                <Radio value="user">Each person their own</Radio>
              </Radio.Group>
            </>
          )}
          <Text>How long an instance lives</Text>
          <Radio.Group value={lifetime} onChange={(e) => setLifetime(e.target.value)}>
            <Radio value="idle_timeout">Shared, released when idle</Radio>
            <Radio value="conversation">One per conversation</Radio>
          </Radio.Group>
          {lifetime === "conversation" && (
            <Text type="secondary">
              Each active conversation runs its own instance, released as the conversation goes idle.
              {kind === "image" ? " Each one is a seat of its own." : ""}
            </Text>
          )}
          <TrustChangesSwitch value={trust} onChange={setTrust}
            perPerson={auth === "oauth" || visibility === "user"} />
          <QuestionsSwitch value={questions} onChange={setQuestions} />
          <Text type="secondary">{offered} of {rows.length} tools on.</Text>
          <Space>
            <Button onClick={() => setStep(2)}>Back</Button>
            <Button type="primary" onClick={turnOn} loading={busy} disabled={!keyGiven}>
              {reviewing ? "Turn on this review" : "Turn on"}
            </Button>
          </Space>
        </Space>
      )}
    </Drawer>
  );
}
