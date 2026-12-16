/**
 * Motet - Ops Dashboard - Install a Gallery MCP Server
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     The drawer a tenant admin installs a publisher's MCP server with, or
 *     reviews its update: for a server that acts as each person, a
 *     People's accounts line laid out as a package's "What it reaches"
 *     ("People's accounts: GitHub, each person's own", the rest behind an
 *     info icon), the publisher's newest version's tools, each on
 *     or off with its rule (what changed since the install's review marked,
 *     a tool new since then off), and who shares an instance and how long
 *     it lives, from the scopes the package allows, whether the
 *     organization trusts it to change its tools while it runs
 *     (``TrustChangesSwitch``), whether it may ask people questions
 *     during a call (``QuestionsSwitch``), and the organization's
 *     key for a server that signs in with one. Install runs the
 *     publisher's version as it is with that review
 *     (``PUT /api/v1/mcp/gallery/{id}``).
 *
 * Usage:
 *     <GalleryDrawer open tenantId="acme" server={playwright} onClose={...} onDone={...} />
 *
 * Notes:
 *     - The review starts from the install's (``tenantServerRules.galleryRows``).
 *     - A package with one allowed scope shows it as text: Playwright is one
 *       per person per conversation everywhere. One per conversation says
 *       what each conversation's seat holds of the seat budget.
 */
import { mcpInstanceCommitment, publisherName } from "../../api/bundleRules";
import { useEffect, useMemo, useState } from "react";
import { Alert, Button, Drawer, Input, Select, Space, Tooltip, Typography } from "antd";
import { InfoCircleOutlined } from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import { installGalleryServer, type GalleryServer, type InstanceScope } from "../../api/gallery";
import { fetchServices, servicesKeys } from "../../api/services";
import { ReachRow } from "../bundles/reach";
import type { ChangeKind, ReviewedTool } from "../../api/tenantServers";
import { errorText } from "../../api/http";
import { ReviewToolsTable } from "./ReviewToolsTable";
import { QuestionsSwitch } from "./QuestionsSwitch";
import { TrustChangesSwitch } from "./TrustChangesSwitch";
import { galleryRows, galleryScope, instanceWords, patchTool, peopleAccountWords } from "../../api/tenantServerRules";

const { Text } = Typography;

interface Props {
  open: boolean;
  tenantId: string | null;
  server: GalleryServer | null;
  onClose: () => void;
  onDone: (server: GalleryServer) => void;
}

const scopeKey = (s: InstanceScope) => `${s.visibility}/${s.lifecycle_duration}`;

export function GalleryDrawer({ open, tenantId, server, onClose, onDone }: Props) {
  const [rows, setRows] = useState<ReviewedTool[]>([]);
  const [scope, setScope] = useState<string>("");
  const [key, setKey] = useState("");
  const [trust, setTrust] = useState(false);
  const [questions, setQuestions] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The organization's services, only to name the Lockbox entry each person connects by its title.
  const serviceTitles = useQuery({
    queryKey: servicesKeys.list(tenantId),
    queryFn: () => fetchServices({ tenantId, projectId: null }),
    enabled: open && Boolean(server?.newest.person_entry),
    select: (list) => Object.fromEntries(list.services.map((s) => [s.service, s.title])),
  });

  useEffect(() => {
    if (!open || !server) return;
    setRows(galleryRows(server));
    setScope(scopeKey(galleryScope(server)));
    setKey("");
    setTrust(Boolean(server.installed?.trust_changes));
    setQuestions(server.installed?.questions !== false);
    setError(null);
  }, [open, server]);

  const changeOf = useMemo(() => {
    const out: Record<string, ChangeKind> = {};
    for (const [kind, names] of Object.entries(server?.installed?.update?.changes ?? {})) {
      for (const name of names ?? []) out[name] = kind as ChangeKind;
    }
    return out;
  }, [server]);

  const setRow = (name: string, patch: Partial<ReviewedTool>) => setRows((current) => patchTool(current, name, patch));

  const install = async () => {
    if (!server) return;
    const chosen = server.newest.choices.find((c) => scopeKey(c) === scope) ?? server.newest.floor;
    setBusy(true);
    setError(null);
    try {
      onDone(await installGalleryServer(tenantId, server.server_id, {
        version: server.newest.version, tools: rows,
        visibility: chosen.visibility, lifecycle_duration: chosen.lifecycle_duration,
        trust_changes: trust,
        questions,
        ...(key ? { key } : {}),
      }));
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };


  const choices = server?.newest.choices ?? [];
  const offered = rows.filter((r) => r.state === "offered").length;
  const removed = server?.installed?.update?.changes.removed ?? [];
  const updating = Boolean(server?.installed?.update);
  const keyStored = Boolean(server?.installed?.key_stored);
  const needsKey = Boolean(server?.newest.org_key) && !keyStored && !key;

  return (
    <Drawer open={open} onClose={onClose} size="large"
      title={server ? `${updating ? "Review update" : server.installed ? "Review" : "Install"} ${server.name}` : ""}>
      {server && (
        <Space orientation="vertical" style={{ width: "100%" }}>
          <Text type="secondary">
            Published by {publisherName(server.publisher)}
            {" · "}tools are mcp.{server.server_id}.&lt;tool&gt;
          </Text>
          {server.newest.auth === "oauth" || server.newest.person_entry ? (
            <ReachRow label="People's accounts">
              <Text>{peopleAccountWords(server, server.newest, serviceTitles.data)}</Text>
              <Tooltip title={server.newest.person_entry
                ? "Each person connects their own account in their Lockbox. Installing it asks your organization for no key."
                : "Each person signs in with their own account the first time they use it."}>
                <InfoCircleOutlined aria-label="About people's accounts" style={{ marginLeft: 6 }} />
              </Tooltip>
            </ReachRow>
          ) : null}
          {removed.length > 0 && (
            <Alert type="info" showIcon title={`No longer in this version: ${removed.join(", ")}`} />
          )}
          <ReviewToolsTable rows={rows} changeOf={changeOf} onChange={setRow} />
          <Text type="secondary">{offered} of {rows.length} tools on.</Text>
          <Text>Who shares an instance, and how long it lives</Text>
          {choices.length > 1 ? (
            <Select style={{ width: "100%" }} value={scope} onChange={setScope}
              options={choices.map((c) => ({ value: scopeKey(c), label: instanceWords(c) }))} />
          ) : (
            <Text>{instanceWords(server.newest.floor)} (the publisher's choice)</Text>
          )}
          {scope.endsWith("/conversation") && (
            <Text type="secondary">Each active conversation runs its own instance, in a seat of its own: {mcpInstanceCommitment(server.newest.size_class || "small", "conversation")}.</Text>
          )}
          <TrustChangesSwitch value={trust} onChange={setTrust} perPerson={scope.startsWith("user/")} />
          <QuestionsSwitch value={questions} onChange={setQuestions} />
          {server.newest.org_key && (
            <>
              <Text>{keyStored ? "Your organization's key is stored. Enter one only to replace it."
                : "Your organization's key: every call of its tools signs in with it"}</Text>
              <Input.Password value={key} onChange={(e) => setKey(e.target.value)} autoComplete="off" />
            </>
          )}
          {error && <Alert type="error" showIcon title={error} />}
          <Button type="primary" onClick={install} loading={busy} disabled={needsKey}>
            {updating ? "Install this update" : server.installed ? "Save this review" : "Install"}
          </Button>
        </Space>
      )}
    </Drawer>
  );
}
