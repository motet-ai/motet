/**
 * Motet - Ops Dashboard - Bundles (Deploy) Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     Bundles page. Tabs:
 *     - Deployed bundles: the scope tenant's installs with their catalogs
 *       and the workers that loaded them (GET /api/v1/deploy), undeploy
 *       with confirm (DELETE /api/v1/deploy/{bundle}). With every
 *       organization in scope a platform admin sees each one's installs,
 *       with an Organization column, and Undeploy acts on the row's.
 *     - Packages: the install screen (``bundles/PackagesTab``): the package
 *       versions the tenant may install, what it runs, and Install /
 *       Change version / Roll back / Uninstall with the deploy result and
 *       a per-bundle detail drawer (worker reports, history). Each bundle
 *       shows its type, namespace and whose it is (own, platform, third
 *       party). ``?tab=packages`` opens the page on this tab and
 *       ``&package=<id>`` shows that package alone (the Skills page's
 *       Package links).
 *     - Namespaces (``bundles/NamespacesTab``): the organization's
 *       namespaces and the installed bundles in each.
 *     - Deploy (git) and Upload: publish a bundle, with Validate
 *       (lint-only SSE) beside Deploy. Both say who may publish what
 *       (``HOSTING_RULE``). A refused publish (a
 *       namespace another publisher owns, parts of two types, a lint
 *       error) opens the deploy result with the API's reason.
 *     - Image stacks and Hot Load: read-only reference, for the platform
 *       role only (``platformOnly``); an organization's admin sees the
 *       first four, and Undeploy says it removes the bundle from their
 *       organization only.
 */
import { useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";

// Who may publish what, as the deployer decides it.
const HOSTING_RULE =
  "An organization may publish any package type. A bundle with commands or tools runs in its own bundle process on its " +
  "own seat; an app or skills package has no code. Only the platform names an MCP server's image directly.";
import {
  Typography,
  Card,
  Table,
  Tag,
  Button,
  Space,
  Alert,
  Form,
  Input,
  Switch,
  Popconfirm,
  Modal,
  Tabs,
  Descriptions,
  Collapse,
} from "antd";
import { message } from "../antdApp";
import {
  CloudUploadOutlined,
  DeleteOutlined,
  ExperimentOutlined,
  DownOutlined,
  RightOutlined,
  UploadOutlined,
} from "@ant-design/icons";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { getAuthHeaders } from "../api/http";
import { scopedUrl } from "../api/scope";
import type { Scope } from "../hooks/useScope";
import type { Authority } from "@motet/ui-common";
import { forReader } from "../components/controlRules";
import { PackagesTab } from "./bundles/PackagesTab";
import { NamespacesTab } from "./bundles/NamespacesTab";
import { DeployResultModal, type ActionOutcome } from "./bundles/DeployResultModal";
import { installedIn, publishFor, publishTargeting, undeployOf, type ListedInstall } from "../api/bundleRules";
import { request, uninstallBundle } from "../api/deploy";
import { ALL_TENANTS } from "../api/tenants";
import { bundleStateTag, bundleTypeTag, deployStatusTag, formatUnix, shortVersion } from "./bundles/format";

/** Load JSZip at runtime from ESM CDN so we don't depend on node_modules resolution (works in Docker/workspaces). */
async function loadJSZip(): Promise<new () => { file: (path: string, content: Blob | string) => void; generateAsync: (opts: { type: "blob" }) => Promise<Blob> }> {
  const mod = await import(/* @vite-ignore */ "https://esm.sh/jszip@3.10.1" as string);
  return mod.default as typeof import("jszip");
}

const { Title, Text } = Typography;

interface BundlesPageProps {
  scope: Scope;
  authority: Authority;
}

interface BundleCatalog {
  /** The bundle's type (tools, skills, mcp, app), when the listing carries it. */
  type?: string;
  /** The prefix of every name the bundle registers, when the listing carries it. */
  namespace?: string;
  commands: string[];
  tools: string[];
  workflows: string[];
  agents: string[];
  mcp_servers: string[];
  model_ids: string[];
  skills?: Array<{
    id?: string;
    name?: string;
    description?: string;
    path?: string;
  }>;
  // Bundle execution artifact pipeline: pinned image / digest / tier
  // / requirements hash that this bundle@version will pull at run time.
  // Empty object (not undefined) when the bundle did not declare config/exec.yaml.
  exec?: {
    oci_image_ref?: string;
    exec_artifact_digest?: string;
    base_image_stack?: string;
    requirements_path?: string;
    requirements_sha256?: string;
  };
  bundle_version: string;
}

interface BundleTargeting {
  worker_ids?: string[];
  project_ids?: string[];
  tenant_ids?: string[];
}

interface DeployedBundle extends ListedInstall {
  bundle_version?: string;
  bundle_ref?: string;
  status?: string;
  deployed_at?: string | number;
  deploy_job_id?: string;
  manifest_version?: string;
  targeting?: BundleTargeting;
  catalog?: BundleCatalog;
  /** The workers that hold it: filled for a platform admin only. */
  worker_state?: Record<string, unknown>;
  state?: string;
  state_error?: string;
}

interface ListResponse {
  bundles: DeployedBundle[];
  total: number;
}


// Platform-managed image stacks: single registry entry as
// returned by GET /api/v1/exec/image-stacks. Mirrors the Pydantic
// ImageStackResponse on the server.
interface ImageStack {
  name: string;
  oci_image_ref: string;
  description: string;
  builtin: boolean;
  is_pinned: boolean;
}

interface ImageStacksResponse {
  stacks: ImageStack[];
}

async function fetchImageStacks(): Promise<ImageStacksResponse> {
  const headers = getAuthHeaders();
  const response = await fetch("/api/v1/exec/image-stacks", { headers });
  if (!response.ok) throw new Error(`HTTP ${response.status}: ${response.statusText}`);
  const data = await response.json();
  return { stacks: data.stacks ?? [] };
}

/** The scope's installs; ``everyOrganization`` lists each organization's, a row naming whose it is. */
async function fetchBundles(scope: Scope, everyOrganization: boolean): Promise<ListResponse> {
  const headers = getAuthHeaders();
  const url = scopedUrl("/api/v1/deploy", everyOrganization ? { ...scope, tenantId: ALL_TENANTS } : scope);
  const response = await fetch(url, { headers });
  if (!response.ok) throw new Error(`HTTP ${response.status}: ${response.statusText}`);
  const data = await response.json();
  return { bundles: data.bundles ?? [], total: data.total ?? 0 };
}

async function deployBundle(body: {
  repo_url: string;
  branch: string;
  path: string;
  repo_creds_path?: string;
  interactive?: boolean;
  targeting?: Record<string, unknown>;
}): Promise<{ deploy_job_id: string; bundle_id: string; status_url: string; status?: string }> {
  // ``request`` throws the API's ``detail`` as written: a refusal says why (namespace, type, lint).
  return request("/api/v1/deploy", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function BundlesPage({ scope, authority }: BundlesPageProps) {
  const [deployForm] = Form.useForm();
  const [searchParams, setSearchParams] = useSearchParams();
  const focusPackage = searchParams.get("package");
  const clearFocusPackage = () => {
    const next = new URLSearchParams(searchParams);
    next.delete("package");
    setSearchParams(next, { replace: true });
  };
  const [validateModalOpen, setValidateModalOpen] = useState(false);
  const [validateLog, setValidateLog] = useState<string[]>([]);
  const [validateLoading, setValidateLoading] = useState(false);
  const [deployLoading, setDeployLoading] = useState(false);
  const [uploadFile, setUploadFile] = useState<File | null>(null);
  const [uploadFolderFiles, setUploadFolderFiles] = useState<File[]>([]);
  const [uploadLoading, setUploadLoading] = useState(false);
  // A refused or failed publish, shown in the deploy result with the API's reason.
  const [publishOutcome, setPublishOutcome] = useState<ActionOutcome[] | null>(null);
  const folderInputRef = useRef<HTMLInputElement>(null);
  const zipInputRef = useRef<HTMLInputElement>(null);
  const queryClient = useQueryClient();

  // A platform admin with every organization in scope sees each one's bundles, a row for each.
  const everyOrganization = authority.platformAdmin && !scope.tenantId;
  const { data, isLoading, isPlaceholderData, error, dataUpdatedAt } = useQuery({
    queryKey: ["bundles", scope.tenantId, scope.projectId, everyOrganization],
    queryFn: () => fetchBundles(scope, everyOrganization),
    refetchInterval: 5000,
  });

  // While a new scope loads, ``data`` is still the last one's: its rows are not shown, since Undeploy beside
  // them would act for the new scope.
  const bundles = isPlaceholderData ? [] : data?.bundles ?? [];
  const total = isPlaceholderData ? 0 : data?.total ?? 0;

  // Image stacks are platform-scope (not tenant-scope) so we do NOT key the
  // query on scope. Refresh slowly — operators don't change env vars at runtime.
  const { data: stacksData, isLoading: stacksLoading, error: stacksError } = useQuery({
    queryKey: ["image-stacks"],
    queryFn: fetchImageStacks,
    refetchInterval: 60000,
    enabled: authority.platformAdmin,
  });
  const imageStacks = stacksData?.stacks ?? [];

  // Deploy (git) and Upload publish for the organization in scope.
  const targeting = publishTargeting(scope.tenantId, authority.platformAdmin);
  const deployLabel = `Deploy${publishFor(scope.tenantId, authority.platformAdmin)}`;

  const handleDeploy = async () => {
    const values = await deployForm.validateFields().catch(() => null);
    if (!values) return;
    setDeployLoading(true);
    try {
      const result = await deployBundle({
        repo_url: values.repo_url,
        branch: values.branch,
        path: values.path,
        repo_creds_path: values.repo_creds_path || undefined,
        interactive: !!values.interactive,
        targeting,
      });
      message.success(`Deploy started. Bundle: ${result.bundle_id || "(resolving…)"}. Poll status: ${result.status_url}`);
      deployForm.resetFields();
      await queryClient.invalidateQueries({ queryKey: ["bundles"] });
    } catch (e) {
      setPublishOutcome([{ action: "Deploy", bundleId: values.path, tenantId: null, error: e instanceof Error ? e.message : String(e) }]);
    } finally {
      setDeployLoading(false);
    }
  };

  const handleValidateOnly = async () => {
    const values = await deployForm.validateFields().catch(() => null);
    if (!values) return;
    setValidateModalOpen(true);
    setValidateLog([]);
    setValidateLoading(true);
    const headers = { ...getAuthHeaders(), "Content-Type": "application/json" };
    try {
      const response = await fetch("/api/v1/deploy/validate", {
        method: "POST",
        headers,
        body: JSON.stringify({
          repo_url: values.repo_url,
          branch: values.branch,
          path: values.path,
          repo_creds_path: values.repo_creds_path || undefined,
        }),
      });
      if (!response.ok || !response.body) {
        setValidateLog((prev) => [...prev, `Error: HTTP ${response.status}`]);
        return;
      }
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      const logLines: string[] = [];
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split(/\r?\n/);
        buffer = lines.pop() ?? "";
        let eventType = "";
        for (const line of lines) {
          if (line.startsWith("event: ")) eventType = line.slice(7).trim();
          if (line.startsWith("data: ")) {
            const data = line.slice(6).trim();
            try {
              const obj = JSON.parse(data);
              logLines.push(`[${eventType}] ${JSON.stringify(obj)}`);
            } catch {
              logLines.push(`[${eventType}] ${data}`);
            }
          }
        }
      }
      if (buffer.trim()) logLines.push(buffer);
      if (logLines.length === 0) {
        logLines.push("No events received.");
      }
      setValidateLog(logLines);
    } catch (e) {
      setValidateLog((prev) => [...prev, `Error: ${e instanceof Error ? e.message : String(e)}`]);
    } finally {
      setValidateLoading(false);
    }
  };

  const handleUndeploy = async (row: DeployedBundle) => {
    const from = undeployOf(row, scope.tenantId, authority.platformAdmin);
    if (!from) return;
    try {
      await uninstallBundle(row.bundle_id, from.tenantId, from.publisher);
      message.success(`Undeployed ${row.bundle_id}`);
      await queryClient.invalidateQueries({ queryKey: ["bundles"] });
    } catch (e) {
      message.error(e instanceof Error ? e.message : "Undeploy failed");
    }
  };

  const buildZipFromFolder = async (files: File[]): Promise<Blob> => {
    const JSZipClass = await loadJSZip();
    const zip = new JSZipClass();
    if (files.length === 0) throw new Error("No files selected");
    const paths = files.map((f) => (f as File & { webkitRelativePath?: string }).webkitRelativePath || f.name);
    const hasRelative = paths.every((p) => p.includes("/"));
    const prefix = hasRelative ? paths[0].split("/")[0] + "/" : "";
    for (const file of files) {
      const rel = (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name;
      const zipPath = prefix ? rel.replace(prefix, "") : rel;
      if (zipPath && !zipPath.endsWith("/")) zip.file(zipPath, file);
    }
    return zip.generateAsync({ type: "blob" });
  };

  const handleUpload = async () => {
    let blob: Blob;
    if (uploadFolderFiles.length > 0) {
      try {
        blob = await buildZipFromFolder(uploadFolderFiles);
      } catch (e) {
        message.error(e instanceof Error ? e.message : "Failed to build zip from folder");
        return;
      }
    } else if (uploadFile) {
      blob = uploadFile;
    } else {
      message.warning("Select a bundle folder or a .zip file first");
      return;
    }
    const hundredMB = 100 * 1024 * 1024;
    if (blob.size > hundredMB) {
      message.error(`Upload exceeds 100MB limit (${(blob.size / (1024 * 1024)).toFixed(1)} MB)`);
      return;
    }
    setUploadLoading(true);
    try {
      const formData = new FormData();
      formData.append("bundle", blob, "bundle.zip");
      if (targeting) formData.append("targeting", JSON.stringify(targeting));
      const data = await request<{ bundle_id?: string; status_url?: string }>("/api/v1/deploy/upload", {
        method: "POST",
        body: formData,
      });
      message.success(`Deploy started: ${data.bundle_id || "bundle"}. Poll status: ${data.status_url}`);
      setUploadFile(null);
      setUploadFolderFiles([]);
      await queryClient.invalidateQueries({ queryKey: ["bundles"] });
    } catch (e) {
      const folder = uploadFolderFiles[0] as (File & { webkitRelativePath?: string }) | undefined;
      const name = folder?.webkitRelativePath?.split("/")[0] || uploadFile?.name || "bundle";
      setPublishOutcome([{ action: "Upload", bundleId: name, tenantId: null, error: e instanceof Error ? e.message : String(e) }]);
    } finally {
      setUploadLoading(false);
    }
  };

  const handleValidateUpload = async () => {
    let blob: Blob;
    if (uploadFolderFiles.length > 0) {
      try {
        blob = await buildZipFromFolder(uploadFolderFiles);
      } catch (e) {
        message.error(e instanceof Error ? e.message : "Failed to build zip from folder");
        return;
      }
    } else if (uploadFile) {
      blob = uploadFile;
    } else {
      message.warning("Select a bundle folder or a .zip file first");
      return;
    }
    const hundredMB = 100 * 1024 * 1024;
    if (blob.size > hundredMB) {
      message.error(`Upload exceeds 100MB limit (${(blob.size / (1024 * 1024)).toFixed(1)} MB)`);
      return;
    }
    setValidateModalOpen(true);
    setValidateLog([]);
    setValidateLoading(true);
    const headers = getAuthHeaders();
    try {
      const formData = new FormData();
      formData.append("bundle", blob, "bundle.zip");
      const response = await fetch("/api/v1/deploy/validate-upload", {
        method: "POST",
        headers,
        body: formData,
      });
      if (!response.ok || !response.body) {
        setValidateLog((prev) => [...prev, `Error: HTTP ${response.status}`]);
        return;
      }
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      const logLines: string[] = [];
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split(/\r?\n/);
        buffer = lines.pop() ?? "";
        let eventType = "";
        for (const line of lines) {
          if (line.startsWith("event: ")) eventType = line.slice(7).trim();
          if (line.startsWith("data: ")) {
            const data = line.slice(6).trim();
            try {
              const obj = JSON.parse(data);
              logLines.push(`[${eventType}] ${JSON.stringify(obj)}`);
            } catch {
              logLines.push(`[${eventType}] ${data}`);
            }
          }
        }
      }
      if (buffer.trim()) logLines.push(buffer);
      if (logLines.length === 0) {
        logLines.push("No events received. The server may have closed the stream (e.g. validation failed).");
      }
      setValidateLog(logLines);
    } catch (e) {
      setValidateLog((prev) => [...prev, `Error: ${e instanceof Error ? e.message : String(e)}`]);
    } finally {
      setValidateLoading(false);
    }
  };

  const formatLastUpdated = (timestamp: number) => {
    if (!timestamp) return "";
    return new Date(timestamp).toLocaleString(undefined, {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  };

  const targetingSummary = (t: BundleTargeting | undefined) => {
    if (!t) return "Global";
    const parts: string[] = [];
    if (t.worker_ids?.length) parts.push(`${t.worker_ids.length} worker(s)`);
    if (t.project_ids?.length) parts.push(`${t.project_ids.length} project(s)`);
    if (t.tenant_ids?.length) parts.push(`${t.tenant_ids.length} organization(s)`);
    return parts.length ? parts.join(" · ") : "Global";
  };

  /**
   * Compact image-ref display: keep the short repo tail + a 12-char digest prefix.
   * Pin by digest: the catalog SHOULD carry @sha256:... refs; the
   * full 64-char digest is too long for a table cell so we truncate but keep
   * enough to be unambiguous and round-trippable via copy.
   */
  const formatImageRef = (ref: string | undefined): string => {
    if (!ref) return "—";
    const at = ref.lastIndexOf("@");
    if (at === -1) return ref;
    const left = ref.slice(0, at);
    const digest = ref.slice(at + 1);
    const repoTail = left.split("/").slice(-2).join("/") || left;
    const shortDigest = digest.length > 19 ? `${digest.slice(0, 19)}…` : digest;
    return `${repoTail}@${shortDigest}`;
  };

  /**
   * Surface for "is this bundle pinned by digest?" — mutable tags (no @sha256:)
   * are a deploy-time convenience but MUST NOT be the prod runtime ref for
   * pinned production bundles.
   */
  const isPinnedByDigest = (ref: string | undefined): boolean =>
    !!ref && ref.includes("@sha256:");

  const renderBundleDetails = (r: DeployedBundle) => (
    <div style={{ padding: "8px 16px", background: "rgba(0,0,0,0.02)", borderRadius: 4 }}>
      <Descriptions size="small" column={1} bordered>
        <Descriptions.Item label="Name">{r.bundle_id}</Descriptions.Item>
        {r.catalog?.type ? <Descriptions.Item label="Type">{bundleTypeTag(r.catalog.type)}</Descriptions.Item> : null}
        {r.catalog?.namespace ? (
          <Descriptions.Item label="Namespace">
            <Text code>{r.catalog.namespace}</Text>
          </Descriptions.Item>
        ) : null}
        <Descriptions.Item label="Version">
          {r.manifest_version || "—"}{" "}
          <Text type="secondary" style={{ fontSize: 11 }}>({shortVersion(r.catalog?.bundle_version ?? r.bundle_version)})</Text>
        </Descriptions.Item>
        <Descriptions.Item label="Last deploy">{deployStatusTag(r.status)}</Descriptions.Item>
        <Descriptions.Item label="Deployed">{formatUnix(r.deployed_at)}</Descriptions.Item>
        <Descriptions.Item label="State">{bundleStateTag(r.state, r.state_error)}</Descriptions.Item>
        <Descriptions.Item label="Installed for">{targetingSummary(r.targeting)}</Descriptions.Item>
        <Descriptions.Item label="Commands">
          {r.catalog?.commands?.length ? (
            <Space wrap size={[4, 4]}>
              {r.catalog.commands.map((c) => (
                <Tag key={c} style={{ fontSize: 10 }}>{c}</Tag>
              ))}
            </Space>
          ) : (
            "—"
          )}
        </Descriptions.Item>
        <Descriptions.Item label="Tools">
          {r.catalog?.tools?.length ? (
            <Space wrap size={[4, 4]}>
              {r.catalog.tools.map((t) => (
                <Tag key={t} style={{ fontSize: 10 }} color="green">{t}</Tag>
              ))}
            </Space>
          ) : (
            "—"
          )}
        </Descriptions.Item>
        <Descriptions.Item label="Workflows">
          {r.catalog?.workflows?.length ? (
            <Space wrap size={[4, 4]}>
              {r.catalog.workflows.map((w) => (
                <Tag key={w} style={{ fontSize: 10 }} color="purple">{w}</Tag>
              ))}
            </Space>
          ) : (
            "—"
          )}
        </Descriptions.Item>
        <Descriptions.Item label="Agents">
          {r.catalog?.agents?.length ? (
            <Space wrap size={[4, 4]}>
              {r.catalog.agents.map((a) => (
                <Tag key={a} style={{ fontSize: 10 }} color="geekblue">{a}</Tag>
              ))}
            </Space>
          ) : (
            "—"
          )}
        </Descriptions.Item>
        <Descriptions.Item label="MCP servers">
          {r.catalog?.mcp_servers?.length ? (
            <Space wrap size={[4, 4]}>
              {r.catalog.mcp_servers.map((s) => (
                <Tag key={s} style={{ fontSize: 10 }} color="cyan">{s}</Tag>
              ))}
            </Space>
          ) : (
            "—"
          )}
        </Descriptions.Item>
        <Descriptions.Item label="Models">
          {r.catalog?.model_ids?.length ? (
            <Space wrap size={[4, 4]}>
              {r.catalog.model_ids.map((m) => (
                <Tag key={m} style={{ fontSize: 10 }}>{m}</Tag>
              ))}
            </Space>
          ) : (
            "—"
          )}
        </Descriptions.Item>
        <Descriptions.Item label="Skills">
          {r.catalog?.skills?.length ? (
            <Space wrap size={[4, 4]}>
              {r.catalog.skills.map((s, idx) => (
                <Tag
                  key={s.id ?? s.name ?? `skill-${idx}`}
                  style={{ fontSize: 10 }}
                  color="magenta"
                  title={s.description ?? undefined}
                >
                  {s.id ?? s.name ?? "skill"}
                </Tag>
              ))}
            </Space>
          ) : (
            "—"
          )}
        </Descriptions.Item>
      </Descriptions>
      {/* The raw fields, for whoever needs them: the content version, commit, job, targeting and image. */}
      <Collapse
        ghost
        size="small"
        style={{ marginTop: 8 }}
        items={[{
          key: "details",
          label: "Details",
          children: (
            <Descriptions size="small" column={1} bordered>
              <Descriptions.Item label="bundle_version (tree SHA)">
                <Text code style={{ fontSize: 11 }}>{r.catalog?.bundle_version ?? r.bundle_version ?? "—"}</Text>
              </Descriptions.Item>
              <Descriptions.Item label="bundle_ref (commit)">{r.bundle_ref ? <Text code>{String(r.bundle_ref).slice(0, 12)}</Text> : "—"}</Descriptions.Item>
              <Descriptions.Item label="deploy_job_id">{r.deploy_job_id ? <Text code style={{ fontSize: 11 }}>{r.deploy_job_id}</Text> : "—"}</Descriptions.Item>
              <Descriptions.Item label="targeting">
                {r.targeting ? (
                  <pre style={{ margin: 0, fontSize: 11, whiteSpace: "pre-wrap" }}>
                    {JSON.stringify(r.targeting, null, 2)}
                  </pre>
                ) : (
                  "—"
                )}
              </Descriptions.Item>
              <Descriptions.Item label="Execution image">
                {r.catalog?.exec && Object.keys(r.catalog.exec).length > 0 ? (
                  <Descriptions size="small" column={1} bordered={false} colon style={{ marginBottom: 0 }}>
                    <Descriptions.Item label="oci_image_ref">
                      {r.catalog.exec.oci_image_ref ? (
                        <Space size={6} wrap>
                          <Text code copyable style={{ fontSize: 11 }}>
                            {r.catalog.exec.oci_image_ref}
                          </Text>
                          {isPinnedByDigest(r.catalog.exec.oci_image_ref) ? (
                            <Tag color="green" style={{ fontSize: 10 }}>pinned by digest</Tag>
                          ) : (
                            <Tag
                              color="orange"
                              style={{ fontSize: 10 }}
                              title="Production image refs should be pinned by digest (image@sha256:...) so the same bytes are pulled every time."
                            >
                              mutable tag
                            </Tag>
                          )}
                        </Space>
                      ) : (
                        "—"
                      )}
                    </Descriptions.Item>
                    <Descriptions.Item label="base_image_stack">
                      {r.catalog.exec.base_image_stack ? (
                        <Tag color="blue" style={{ fontSize: 10 }}>{r.catalog.exec.base_image_stack}</Tag>
                      ) : (
                        "—"
                      )}
                    </Descriptions.Item>
                    <Descriptions.Item label="requirements_path">
                      {r.catalog.exec.requirements_path ? (
                        <Text code style={{ fontSize: 11 }}>{r.catalog.exec.requirements_path}</Text>
                      ) : (
                        "—"
                      )}
                    </Descriptions.Item>
                    <Descriptions.Item label="requirements_sha256">
                      {r.catalog.exec.requirements_sha256 ? (
                        <Text code copyable={{ text: r.catalog.exec.requirements_sha256 }} style={{ fontSize: 11 }}>
                          {`${r.catalog.exec.requirements_sha256.slice(0, 12)}…`}
                        </Text>
                      ) : (
                        "—"
                      )}
                    </Descriptions.Item>
                    <Descriptions.Item label="exec_artifact_digest">
                      {r.catalog.exec.exec_artifact_digest ? (
                        <Text code copyable={{ text: r.catalog.exec.exec_artifact_digest }} style={{ fontSize: 11 }}>
                          {`${r.catalog.exec.exec_artifact_digest.slice(0, 19)}…`}
                        </Text>
                      ) : (
                        "—"
                      )}
                    </Descriptions.Item>
                  </Descriptions>
                ) : (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    No config/exec.yaml — bundle has no pinned execution image.
                  </Text>
                )}
              </Descriptions.Item>
              {r.worker_state && typeof r.worker_state === "object" && Object.keys(r.worker_state).length > 0 ? (
                <Descriptions.Item label="Loaded on">
                  <Space wrap size={[4, 4]}>
                    {Object.keys(r.worker_state).map((wid) => (
                      <Tag key={wid}>{wid}</Tag>
                    ))}
                  </Space>
                </Descriptions.Item>
              ) : null}
            </Descriptions>
          ),
        }]}
      />
    </div>
  );

  const columns = [
    {
      title: "Bundle ID",
      dataIndex: "bundle_id",
      key: "bundle_id",
      render: (id: string) => <Text code strong>{id}</Text>,
    },
    ...(everyOrganization
      ? [{ title: "Organization", key: "tenant_id", render: (_: unknown, r: DeployedBundle) => installedIn(r) }]
      : []),
    {
      title: "Version",
      key: "bundle_version",
      render: (_: unknown, r: DeployedBundle) => (
        <span title={r.catalog?.bundle_version ?? r.bundle_version ?? undefined}>
          {(r.catalog?.bundle_version ?? r.bundle_version ?? "—").slice(0, 12)}
          {((r.catalog?.bundle_version ?? r.bundle_version)?.length ?? 0) > 12 ? "…" : ""}
        </span>
      ),
    },
    {
      title: "Ref",
      key: "bundle_ref",
      platformOnly: true,
      render: (_: unknown, r: DeployedBundle) =>
        r.bundle_ref ? (
          <Text type="secondary" style={{ fontSize: 11 }} copyable>
            {String(r.bundle_ref).slice(0, 7)}
          </Text>
        ) : (
          "—"
        ),
    },
    {
      title: "Status",
      key: "status",
      render: (_: unknown, r: DeployedBundle) => deployStatusTag(r.status),
    },
    {
      title: "Commands",
      key: "commands",
      render: (_: unknown, r: DeployedBundle) => {
        const n = r.catalog?.commands?.length ?? 0;
        return n ? <Tag color="blue">{n}</Tag> : "—";
      },
    },
    {
      title: "Tools",
      key: "tools",
      render: (_: unknown, r: DeployedBundle) => {
        const n = r.catalog?.tools?.length ?? 0;
        return n ? <Tag color="green">{n}</Tag> : "—";
      },
    },
    {
      title: "Workflows",
      key: "workflows",
      render: (_: unknown, r: DeployedBundle) => {
        const n = r.catalog?.workflows?.length ?? 0;
        return n ? <Tag color="purple">{n}</Tag> : "—";
      },
    },
    {
      title: "Agents",
      key: "agents",
      render: (_: unknown, r: DeployedBundle) => {
        const n = r.catalog?.agents?.length ?? 0;
        return n ? <Tag color="geekblue">{n}</Tag> : "—";
      },
    },
    {
      title: "MCP",
      key: "mcp",
      render: (_: unknown, r: DeployedBundle) => {
        const n = r.catalog?.mcp_servers?.length ?? 0;
        return n ? <Tag color="cyan">{n}</Tag> : "—";
      },
    },
    {
      title: "Skills",
      key: "skills",
      render: (_: unknown, r: DeployedBundle) => {
        const n = r.catalog?.skills?.length ?? 0;
        return n ? <Tag color="magenta">{n}</Tag> : "—";
      },
    },
    {
      title: "Execution image",
      key: "exec_image",
      platformOnly: true,
      render: (_: unknown, r: DeployedBundle) => {
        const ref = r.catalog?.exec?.oci_image_ref;
        const stack = r.catalog?.exec?.base_image_stack;
        if (!ref && !stack) {
          return <Text type="secondary" style={{ fontSize: 11 }}>—</Text>;
        }
        return (
          <Space size={4} orientation="vertical">
            {ref ? (
              <Text
                style={{ fontSize: 11 }}
                title={ref}
                type={isPinnedByDigest(ref) ? undefined : "warning"}
              >
                {formatImageRef(ref)}
              </Text>
            ) : null}
            {stack ? (
              <Tag color="blue" style={{ fontSize: 10 }}>{stack}</Tag>
            ) : null}
          </Space>
        );
      },
    },
    // Beside the Organization column this would only say "1 organization(s)".
    ...(everyOrganization ? [] : [{
      title: "Installed for",
      key: "targeting",
      ellipsis: true,
      render: (_: unknown, r: DeployedBundle) => (
        <Text type="secondary" style={{ fontSize: 12 }} title={targetingSummary(r.targeting)}>
          {targetingSummary(r.targeting)}
        </Text>
      ),
    }]),
    {
      title: "State",
      key: "state",
      render: (_: unknown, r: DeployedBundle) => bundleStateTag(r.state, r.state_error),
    },
    {
      title: "Deployed",
      key: "deployed_at",
      render: (_: unknown, r: DeployedBundle) => formatUnix(r.deployed_at),
    },
    {
      title: "Actions",
      key: "actions",
      width: 160,
      fixed: "right" as const,
      render: (_: unknown, r: DeployedBundle) => (
        <Space size="small">
          <Popconfirm
            title="Undeploy bundle"
            description={undeployOf(r, scope.tenantId, authority.platformAdmin)?.question}
            disabled={!undeployOf(r, scope.tenantId, authority.platformAdmin)}
            onConfirm={() => handleUndeploy(r)}
            okText="Undeploy"
            okButtonProps={{ danger: true }}
            cancelText="Cancel"
          >
            <Button type="link" danger size="small" icon={<DeleteOutlined />}
              disabled={!undeployOf(r, scope.tenantId, authority.platformAdmin)}>
              Undeploy
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const commonFormItems = (
    <>
      <Form.Item name="repo_url" label="Repo URL" rules={[{ required: true }]}>
        <Input placeholder="https://github.com/org/repo" />
      </Form.Item>
      <Form.Item name="branch" label="Branch / ref" rules={[{ required: true }]} initialValue="main">
        <Input placeholder="main" />
      </Form.Item>
      <Form.Item name="path" label="Path in repo" rules={[{ required: true }]}>
        <Input placeholder="extensions/my-bundle" />
      </Form.Item>
      <Form.Item name="repo_creds_path" label="Vault path (optional)">
        <Input placeholder="vault://deploy/github-token" />
      </Form.Item>
    </>
  );

  return (
    <div>
      <div className="page-header" style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start" }}>
        <div>
          <Title level={2}>
            <CloudUploadOutlined style={{ marginRight: 12 }} />
            Bundles
          </Title>
          <Text type="secondary">
            Publish bundles (commands, tools, workflows, agents, MCP servers, skills), and install the versions an organization runs.
          </Text>
        </div>
        {dataUpdatedAt && (
          <Text type="secondary" style={{ fontSize: 12, marginTop: 8 }}>
            Updated: {formatLastUpdated(dataUpdatedAt)}
          </Text>
        )}
      </div>

      <Tabs
        style={{ marginTop: 16 }}
        defaultActiveKey={searchParams.get("tab") === "packages" ? "packages" : undefined}
        items={forReader([
          {
            key: "list",
            label: "Deployed bundles",
            children: (
              <>
                {error && (
                  <Alert
                    type="error"
                    title="Failed to load bundles"
                    description={error instanceof Error ? error.message : String(error)}
                    style={{ marginBottom: 16 }}
                  />
                )}
                <Card>
                  <Table
                    rowKey={(r) => `${r.tenant_id ?? ""}/${r.bundle_id}`}
                    columns={forReader(columns, authority)}
                    dataSource={bundles}
                    loading={isLoading || isPlaceholderData}
                    pagination={false}
                    scroll={{ x: "max-content" }}
                    locale={{ emptyText: "No bundles deployed" }}
                    expandable={{
                      expandedRowRender: (record) => renderBundleDetails(record),
                      expandIcon: ({ expanded, onExpand, record }) =>
                        expanded ? (
                          <DownOutlined style={{ marginRight: 8 }} onClick={(e) => onExpand(record, e)} />
                        ) : (
                          <RightOutlined style={{ marginRight: 8 }} onClick={(e) => onExpand(record, e)} />
                        ),
                    }}
                  />
                  <div style={{ marginTop: 8 }}>
                    <Text type="secondary">Total: {total} bundle(s)</Text>
                  </div>
                </Card>
              </>
            ),
          },
          {
            key: "packages",
            label: "Packages",
            children: <PackagesTab scope={scope} focusBundleId={focusPackage} onClearFocus={clearFocusPackage} />,
          },
          {
            key: "namespaces",
            label: "Namespaces",
            children: <NamespacesTab scope={scope} />,
          },
          {
            key: "deploy",
            label: "Deploy (git)",
            children: (
              <Card title="Deploy a bundle from git" extra={<CloudUploadOutlined />}>
                <Alert type="info" showIcon title="Who may publish what" description={HOSTING_RULE} style={{ marginBottom: 16 }} />
                <Form form={deployForm} layout="vertical" onFinish={handleDeploy}>
                  {commonFormItems}
                  <Form.Item name="interactive" label="Interactive (deployer persona)" valuePropName="checked" initialValue={false}>
                    <Switch />
                  </Form.Item>
                  <Form.Item>
                    <Space>
                      <Button type="primary" htmlType="submit" loading={deployLoading} icon={<CloudUploadOutlined />}>
                        {deployLabel}
                      </Button>
                      <Button
                        type="default"
                        onClick={handleValidateOnly}
                        loading={validateLoading}
                        icon={<ExperimentOutlined />}
                      >
                        Validate
                      </Button>
                      <Text type="secondary">Validate runs lint only (no deploy).</Text>
                    </Space>
                  </Form.Item>
                </Form>
              </Card>
            ),
          },
          {
            key: "upload",
            label: "Upload",
            children: (
              <Card title="Upload bundle" extra={<UploadOutlined />}>
                <Space orientation="vertical" style={{ width: "100%" }} size="middle">
                  <Text type="secondary">
                    Select the bundle root directory (containing manifest.yaml, commands/, tools/, etc.) and the UI will zip and upload it.
                    Or upload an existing .zip. No git required.
                  </Text>
                  <Alert type="info" showIcon title="Who may publish what" description={HOSTING_RULE} />
                  <Space wrap align="end" size="middle">
                    <div>
                      <Text strong style={{ display: "block", marginBottom: 4 }}>Bundle folder</Text>
                      <input
                        ref={folderInputRef}
                        type="file"
                        multiple
                        onChange={(e) => {
                          const list = e.target.files;
                          if (list) setUploadFolderFiles(Array.from(list));
                          setUploadFile(null);
                        }}
                        style={{ display: "none" }}
                        {...({
                          webkitdirectory: "",
                          directory: "true",
                        } as unknown as React.InputHTMLAttributes<HTMLInputElement>)}
                      />
                      <Button type="default" onClick={() => folderInputRef.current?.click()}>
                        Choose folder
                      </Button>
                    </div>
                    <div>
                      <Text strong style={{ display: "block", marginBottom: 4 }}>Or .zip file</Text>
                      <input
                        ref={zipInputRef}
                        type="file"
                        accept=".zip"
                        onChange={(e) => {
                          setUploadFile(e.target.files?.[0] ?? null);
                          setUploadFolderFiles([]);
                        }}
                        style={{ display: "none" }}
                      />
                      <Button type="default" onClick={() => zipInputRef.current?.click()}>
                        Choose .zip file
                      </Button>
                    </div>
                    <div>
                      <Text strong style={{ display: "block", marginBottom: 4 }}>
                        {uploadFolderFiles.length > 0
                          ? `Folder: ${(uploadFolderFiles[0] as File & { webkitRelativePath?: string }).webkitRelativePath?.split("/")[0] ?? "—"} (${uploadFolderFiles.length} files)`
                          : uploadFile
                            ? `Selected: ${uploadFile.name} (${(uploadFile.size / 1024).toFixed(1)} KB)`
                            : "\u00A0"}
                      </Text>
                      <Space>
                        <Button
                          type="primary"
                          onClick={handleUpload}
                          loading={uploadLoading}
                          disabled={!uploadFile && uploadFolderFiles.length === 0}
                          icon={<UploadOutlined />}
                        >
                          {deployLabel}
                        </Button>
                        <Button
                          type="default"
                          onClick={handleValidateUpload}
                          loading={validateLoading}
                          disabled={!uploadFile && uploadFolderFiles.length === 0}
                          icon={<ExperimentOutlined />}
                        >
                          Validate
                        </Button>
                      </Space>
                    </div>
                  </Space>
                  <Text type="secondary">Validate runs lint only (no deploy).</Text>
                </Space>
              </Card>
            ),
          },
          {
            key: "image-stacks",
            platformOnly: true,
            label: "Image stacks",
            children: (
              <>
                {stacksError && (
                  <Alert
                    type="error"
                    title="Failed to load image stacks"
                    description={stacksError instanceof Error ? stacksError.message : String(stacksError)}
                    style={{ marginBottom: 16 }}
                  />
                )}
                <Card
                  title="Platform image stacks"
                  extra={<Text type="secondary" style={{ fontSize: 12 }}>Read-only — set via MOTET_IMAGE_STACK_*</Text>}
                >
                  <Alert
                    type="info"
                    showIcon
                    title="What is an image stack?"
                    description={
                      <span>
                        Motet&apos;s term for the curated base image layer a bundle&apos;s exec image is built on top of
                        (analogous to a Cloud Native Buildpacks &quot;stack&quot;). A bundle picks one via{" "}
                        <Text code>config/exec.yaml</Text> <Text code>base_image_stack</Text>. Operators register new
                        stacks (or override builtins) by setting{" "}
                        <Text code>MOTET_IMAGE_STACK_&lt;NAME&gt;=image@sha256:...</Text> on the API and deployer
                        workers. Stacks shown here as <Tag color="orange">unpinned</Tag> are recognized names but have
                        no resolvable image yet — bundles targeting them will fall back to the in-repo Dockerfile
                        default.
                      </span>
                    }
                    style={{ marginBottom: 12 }}
                  />
                  <Table
                    rowKey="name"
                    loading={stacksLoading}
                    dataSource={imageStacks}
                    pagination={false}
                    locale={{ emptyText: "No image stacks registered" }}
                    columns={[
                      {
                        title: "Name",
                        dataIndex: "name",
                        key: "name",
                        render: (n: string) => <Text code>{n}</Text>,
                      },
                      {
                        title: "Source",
                        key: "source",
                        render: (_: unknown, r: ImageStack) =>
                          r.builtin ? (
                            <Tag color="blue">builtin</Tag>
                          ) : (
                            <Tag color="purple">env</Tag>
                          ),
                      },
                      {
                        title: "Status",
                        key: "status",
                        render: (_: unknown, r: ImageStack) =>
                          r.is_pinned ? (
                            <Tag color="green">pinned</Tag>
                          ) : (
                            <Tag color="orange">unpinned</Tag>
                          ),
                      },
                      {
                        title: "Image",
                        dataIndex: "oci_image_ref",
                        key: "oci_image_ref",
                        render: (ref: string) =>
                          ref ? (
                            <Text
                              code
                              copyable={{ text: ref }}
                              style={{ fontSize: 11 }}
                              type={ref.includes("@sha256:") ? undefined : "warning"}
                              title={ref.includes("@sha256:") ? "digest-pinned" : "mutable tag — recommend digest pin"}
                            >
                              {ref}
                            </Text>
                          ) : (
                            <Text type="secondary" style={{ fontSize: 11 }}>—</Text>
                          ),
                      },
                      {
                        title: "Description",
                        dataIndex: "description",
                        key: "description",
                        render: (d: string) =>
                          d ? <Text style={{ fontSize: 12 }}>{d}</Text> : <Text type="secondary">—</Text>,
                      },
                    ]}
                  />
                  <div style={{ marginTop: 8 }}>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      Total: {imageStacks.length} stack(s)
                    </Text>
                  </div>
                </Card>
              </>
            ),
          },
          {
            key: "hot",
            platformOnly: true,
            label: "Hot Load",
            children: (
              <Card title="Hot deploy (local development)">
                <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
                  <Alert
                    type="info"
                    showIcon
                    title="Use hot deploy for fast local iteration"
                    description="Hot deploy is dev-only and optimized for quick command/tool/workflow edits. Use Deploy/Upload tabs for artifact-backed, production-like deployment."
                  />

                  <div>
                    <Text strong>Recommended stack commands</Text>
                    <pre
                      style={{
                        marginTop: 8,
                        padding: 12,
                        background: "rgba(0,0,0,0.03)",
                        borderRadius: 6,
                        fontSize: 12,
                        overflowX: "auto",
                      }}
                    >
{`motet local up
motet local status
motet local doctor
motet local manage`}
                    </pre>
                  </div>

                  <div>
                    <Text strong>Hot deploy (Mutagen sync)</Text>
                    <pre
                      style={{
                        marginTop: 8,
                        padding: 12,
                        background: "rgba(0,0,0,0.03)",
                        borderRadius: 6,
                        fontSize: 12,
                        overflowX: "auto",
                      }}
                    >
{`# Hot deploy (Mutagen sync)
motet bundle hot-deploy .

# Force fresh worker discovery when needed
motet bundle hot-deploy . --disable-discovered-container-caching`}
                    </pre>
                  </div>

                  <div>
                    <Text strong>Common troubleshooting</Text>
                    <pre
                      style={{
                        marginTop: 8,
                        padding: 12,
                        background: "rgba(0,0,0,0.03)",
                        borderRadius: 6,
                        fontSize: 12,
                        overflowX: "auto",
                      }}
                    >
{`No workers passed filtering (ComponentFilter):
  - Restart stack and recheck readiness:
    motet local restart
    motet workers readiness

Hot deploy bundle path does not exist:
  - Retry with:
    motet bundle hot-deploy . --disable-discovered-container-caching

Mutagen not found:
  - Install mutagen and run:
    motet bundle hot-deploy .`}
                    </pre>
                  </div>
                </Space>
              </Card>
            ),
          },
        ], authority)}
      />

      <Modal
        title="Validate Bundle"
        open={validateModalOpen}
        onCancel={() => setValidateModalOpen(false)}
        footer={[
          <Button key="close" onClick={() => setValidateModalOpen(false)}>
            Close
          </Button>,
        ]}
        width={880}
        destroyOnHidden
      >
        <div
          style={{
            maxHeight: 560,
            overflow: "auto",
            fontFamily: "monospace",
            fontSize: 12,
            background: "#fafafa",
            color: "rgba(0, 0, 0, 0.88)",
            padding: 12,
            borderRadius: 4,
          }}
        >
          {validateLoading && <div>Validating…</div>}
          {validateLog.map((line, i) => (
            <div key={i} style={{ marginBottom: 4 }}>
              {line}
            </div>
          ))}
          {!validateLoading && validateLog.length === 0 && (
            <Text type="secondary">No events yet. Click Validate on the Deploy (git) or Upload tab to run lint.</Text>
          )}
        </div>
      </Modal>

      <DeployResultModal outcomes={publishOutcome} onClose={() => setPublishOutcome(null)} />
    </div>
  );
}
