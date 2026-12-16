/**
 * Motet - Ops Dashboard - Bundle install screen (Packages tab)
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-12
 *
 * Description:
 *     The Packages tab of the Bundles page: for the organization chosen in
 *     the header, every package version any publisher offers that it may
 *     install, one row per publisher and name (two publishers may each
 *     offer a ``sales``): the bundle's type (tools, skills, mcp or app), its
 *     namespace, and whose it is (the organization's own, the platform's,
 *     or a third party's); versions with manifest and content version, when
 *     and by whom each was published, whether it is hosted, who may install
 *     it; the version the tenant runs with its ``follow`` and the last
 *     deploy's status; and the actions on it. Every action names the row's
 *     publisher. A tenant holds one install per name, so a row whose name
 *     the tenant runs from another publisher says which publisher blocks it
 *     and offers to uninstall that one first. An install whose version its
 *     publisher withdrew is marked withdrawn, with the reason when the
 *     listing carries it, and told to change version or roll back. An
 *     install whose version depends on a package the tenant does not run is
 *     marked "needs" with the names. A
 *     platform admin also sees the versions each publisher withdrew and may
 *     withdraw a version, with a required reason.
 *
 *     The actions:
 *
 *     - Install: the newest version, or a chosen one. A platform admin may
 *       pick several tenants; the API installs for one tenant per call, so
 *       the screen calls it once per tenant and shows every result. When
 *       the version depends on packages the tenant does not run, the
 *       dialog lists them under "Also installs" with what each reaches,
 *       and the install brings them (``with_dependencies``). The dialog
 *       is ``InstallModal``.
 *     - Change version: install another version the tenant may install.
 *     - Roll back: a version the tenant ran before, from its history.
 *     - Uninstall: remove the tenant's install; the packages that depend
 *       on it are named in the confirmation and go with it
 *       (``with_dependents``).
 *     - Schedules (an installed app package): its declared schedules, the
 *       project they run in, a timing of the organization's own, paused.
 *
 *     ``focusBundleId`` (the page's ``package`` query parameter, which the
 *     Skills page's Package links set) shows that package's rows alone,
 *     with **Show all packages** to clear it.
 *
 *     A version shows what it was published with: the version of each
 *     package it depends on that its publisher held then. A hosted
 *     version shows its runtime with the SDK and interface version its
 *     bundle process speaks ("-" where publish recorded none).
 *
 *     A hosted version shows its image: "dependencies unchanged" when it
 *     runs the image the tenant's installed version runs (a code-only
 *     upgrade), and its dependencies' latest scheduled audit (fixable HIGH
 *     or CRITICAL findings in red, others in orange, "audit clean", or
 *     "not re-audited yet"). An mcp version shows its server image: the
 *     image it was copied from with its signature, or the PyPI or npm
 *     package it was built from with its audit. A version whose skill
 *     scripts run in an exec image publish built shows "skill scripts'
 *     packages" with that image's latest audit (a finding names the script
 *     that installs the package).
 *
 *     The install and change-version confirmation shows what the chosen
 *     version's code may reach beyond its own commands and tools (its
 *     manifest's ``permissions`` and ``depends_on``, in the admin's terms,
 *     ``*`` entries flagged; a skills bundle's network, what its skill
 *     scripts may reach, and the workspace size they run in), and for a change of version what it newly
 *     asks for or drops compared with the version the tenant runs; that
 *     is where the tenant admin consents to it. It also asks for the
 *     secrets the chosen version's manifest declares (required ones
 *     marked) and sets them on each tenant after its install; an install
 *     left without a required secret is tagged "needs setup".
 *
 *     Every action confirms first, then shows the deploy result (status,
 *     acked / failed / pending workers, the deployer's note) and refreshes
 *     the queries. What the actor may not do is disabled with the reason
 *     the API would give: a tenant's admin acts on its own tenant only; a
 *     platform admin acts on the tenant in scope, and needs one in scope
 *     for anything but Install. A row's Details opens the bundle drawer
 *     (install, live worker reports, history).
 *
 * Notes:
 *     Reads GET /api/v1/deploy/packages and GET /api/v1/deploy for the
 *     scope tenant, and GET /api/v1/identity/me once for who the actor is.
 *     The project scope is ignored: a registry is per tenant.
 */
import { useMemo, useState } from "react";
import { Alert, Button, Card, Empty, Modal, Popconfirm, Select, Space, Table, Tag, Tooltip, Typography } from "antd";
import {
  ClockCircleOutlined,
  CloudDownloadOutlined,
  DeleteOutlined,
  DownOutlined,
  InfoCircleOutlined,
  ReloadOutlined,
  RightOutlined,
  RollbackOutlined,
  StopOutlined,
  SwapOutlined,
} from "@ant-design/icons";
import { dependentsOf, publishedWith, runtimeDetail, seatsCommitment } from "../../api/bundleRules";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { ColumnsType } from "antd/es/table";
import { TENANTS_CATALOG_QUERY_KEY, fetchTenantCatalog } from "../../api/tenants";
import {
  DEPLOY_QUERY_KEY,
  fetchBundleHistory,
  fetchInstalls,
  fetchPackages,
  historyQueryKey,
  installPackage,
  installsQueryKey,
  packagesQueryKey,
  rollbackBundle,
  uninstallBundle,
  withdrawVersion,
  type AuditFinding,
  type ServerImageView,
  type ExecImageView,
  type VersionImage,
  type DeployResult,
  type HistoryEntry,
  type InstallSummary,
  type PackageRow,
  type PackageVersion,
} from "../../api/deploy";
import type { Scope } from "../../hooks/useScope";
import { useDeployTarget } from "../../hooks/useActor";
import { signatureWord } from "../../api/tenantServerRules";
import { BundleDetailDrawer } from "./BundleDetailDrawer";
import { DeclaredSchedulesDrawer } from "./DeclaredSchedulesDrawer";
import { DeployResultModal, type ActionOutcome } from "./DeployResultModal";
import { bundleStateTag, bundleTypeTag, deployStatusTag, followTag, formatUnix, publisherTag, shortVersion, VersionLabel } from "./format";
import { setBundleSecret } from "../../api/bundleSecrets";
import { WithdrawModal, type WithdrawTarget } from "./WithdrawModal";
import { InstallModal, type InstallDialog } from "./InstallModal";
import { errorText } from "../../api/http";

const { Text } = Typography;

/** Why a principal that is not the tenant's admin may not deploy here. */
const NEEDS_ADMIN = "Deploying needs the tenant-admin role, the platform role, or a service account";

interface PackagesTabProps {
  scope: Scope;
  /** Show this package's rows alone (a link from another page). */
  focusBundleId?: string | null;
  onClearFocus?: () => void;
}

interface ActionStep {
  tenantId: string | null;
  call: () => Promise<DeployResult>;
}

/** The type and namespace of the version the tenant runs, or the newest when it runs none. */
function listedVersion(pkg: PackageRow): { type?: string; namespace?: string; publisher?: string } {
  const runs = pkg.installed ? pkg.versions.find((v) => v.bundle_version === pkg.installed?.bundle_version) : undefined;
  return {
    type: runs?.type ?? pkg.type,
    namespace: runs?.namespace ?? pkg.namespace,
    publisher: pkg.publisher,
  };
}

function findingLine(f: AuditFinding) {
  const by = f.used_by?.length ? `; installed by ${f.used_by.join(", ")}` : "";
  return `${f.package}==${f.version} ${f.id} (${(f.severity || []).join("/")}${f.fix_versions?.length ? `; fixed in ${f.fix_versions.join(", ")}` : ""}${by})`;
}

function findingList(items: AuditFinding[]) {
  return (
    <div>
      {items.map((f) => (
        <div key={`${f.package}-${f.id}`}>{findingLine(f)}</div>
      ))}
    </div>
  );
}

/** A built image's latest audit: fixable HIGH/CRITICAL, other findings, clean, or not re-audited yet. */
function AuditTag({ audit }: { audit: VersionImage["audit"] }) {
  if (audit === null) {
    return (
      <Text type="secondary" style={{ fontSize: 12 }}>
        not re-audited yet
      </Text>
    );
  }
  if (audit.fixable.length) {
    return (
      <Tooltip title={findingList(audit.fixable)}>
        <Tag color="red">{audit.fixable.length} fixable HIGH/CRITICAL</Tag>
      </Tooltip>
    );
  }
  if (audit.findings.length) {
    return (
      <Tooltip title={findingList(audit.findings)}>
        <Tag color="orange">{audit.findings.length} audit findings</Tag>
      </Tooltip>
    );
  }
  return (
    <Tooltip title={audit.at ? `audited ${formatUnix(audit.at, true)}` : undefined}>
      <Tag color="green">audit clean</Tag>
    </Tooltip>
  );
}

/** An mcp version's server image: its source, and its signature (an image) or its build's audit (a package). */
function ServerImageTags({ image }: { image: ServerImageView }) {
  const source = image.source;
  const fromPackage = source.kind === "pypi" || source.kind === "npm";
  const label = fromPackage ? `${source.kind === "pypi" ? "PyPI" : "npm"} ${source.package} ${source.version}` : "image";
  const detail = fromPackage
    ? `${image.exec_image} · ${image.packages.length} packages · runs ${image.bin ?? "?"}${image.reused ? " · build reused at publish" : ""}`
    : `${source.ref ?? ""} → ${image.exec_image}`;
  return (
    <Space size={[4, 4]} wrap>
      <Tooltip title={detail}>
        <Tag color="geekblue">{label}</Tag>
      </Tooltip>
      {fromPackage ? <AuditTag audit={image.audit} /> : null}
      {!fromPackage && image.signature ? <Tag>{signatureWord(image.signature.status)}</Tag> : null}
    </Space>
  );
}

/** The exec image a version's skill scripts run in: its packages, and their latest audit. */
function ExecImageTags({ image }: { image: ExecImageView }) {
  return (
    <Space size={[4, 4]} wrap>
      <Tooltip title={`${image.oci_image_ref} · ${image.packages.length} packages${image.reused ? " · image reused at publish" : ""}`}>
        <Tag color="cyan">skill scripts' packages</Tag>
      </Tooltip>
      <AuditTag audit={image.audit} />
    </Space>
  );
}

/** A hosted version's image: whether its dependencies change, and their latest audit; an mcp version's server image;
 * the exec image its skill scripts run in. */
function ImageTags({ v }: { v: PackageVersion }) {
  if (v.server_image) return <ServerImageTags image={v.server_image} />;
  const image = v.image;
  const exec = v.exec_image ? <ExecImageTags image={v.exec_image} /> : null;
  if (!image) {
    if (exec) return v.hosted ? <Space size={[4, 4]} wrap><Tag color="purple">hosted</Tag>{exec}</Space> : exec;
    return v.hosted ? <Tag color="purple">hosted</Tag> : <Text type="secondary">—</Text>;
  }
  return (
    <Space size={[4, 4]} wrap>
      <Tooltip title={`${image.worker_image_ref} · ${image.packages.length} packages${image.reused ? " · pin reused at publish" : ""}`}>
        <Tag color="purple">hosted</Tag>
      </Tooltip>
      {image.dependencies_unchanged === true ? <Tag color="green">dependencies unchanged</Tag> : null}
      {image.dependencies_unchanged === false ? <Tag>new dependencies</Tag> : null}
      <AuditTag audit={image.audit} />
      {exec}
    </Space>
  );
}

/** Disabled buttons do not show tooltips on their own; wrap them. */
function withReason(reason: string | null, node: React.ReactElement) {
  return reason ? (
    <Tooltip title={reason}>
      <span style={{ display: "inline-block" }}>{node}</span>
    </Tooltip>
  ) : (
    node
  );
}

export function PackagesTab({ scope, focusBundleId, onClearFocus }: PackagesTabProps) {
  const queryClient = useQueryClient();
  const { actor, scopeTenant, targetTenant } = useDeployTarget(scope);
  const allTenantsMode = actor.isPlatform && !targetTenant;
  const foreignScope = actor.loaded && !actor.isPlatform && !!scopeTenant && !!actor.tenantId && scopeTenant !== actor.tenantId;

  const packagesQuery = useQuery({
    queryKey: packagesQueryKey(targetTenant),
    queryFn: () => fetchPackages(targetTenant),
    enabled: actor.loaded,
    refetchInterval: 15000,
    retry: false,
  });
  const installsQuery = useQuery({
    queryKey: installsQueryKey(targetTenant),
    queryFn: () => fetchInstalls(targetTenant),
    enabled: actor.loaded,
    refetchInterval: 5000,
    retry: false,
  });
  const tenantsQuery = useQuery({
    queryKey: [...TENANTS_CATALOG_QUERY_KEY, "in"],
    queryFn: () => fetchTenantCatalog(true),
    enabled: actor.isPlatform,
    staleTime: 5 * 60 * 1000,
    retry: 1,
  });

  const packages = useMemo(
    () =>
      [...(packagesQuery.data?.packages ?? [])].sort(
        (a, b) => a.bundle_id.localeCompare(b.bundle_id) || a.publisher.localeCompare(b.publisher),
      ),
    [packagesQuery.data],
  );
  const shownPackages = useMemo(
    () => (focusBundleId ? packages.filter((pkg) => pkg.bundle_id === focusBundleId) : packages),
    [packages, focusBundleId],
  );
  const installsByBundle = useMemo(() => {
    const map = new Map<string, InstallSummary>();
    for (const b of installsQuery.data?.bundles ?? []) map.set(b.bundle_id, b);
    return map;
  }, [installsQuery.data]);
  const tenantOptions = useMemo(
    () =>
      (tenantsQuery.data?.tenants ?? [])
        .filter((t) => t.status !== "disabled")
        .map((t) => ({ value: t.id, label: t.name && t.name !== t.id ? `${t.name} (${t.id})` : t.id })),
    [tenantsQuery.data],
  );

  // Why the actor may not act, in the API's words; null when it may.
  const actionBlock: string | null = !actor.loaded
    ? "Checking who you are…"
    : !actor.isAdmin
      ? NEEDS_ADMIN
      : foreignScope
        ? `An organization's admin deploys for its own organization ('${actor.tenantId}') only`
        : null;
  const tenantBlock: string | null = actionBlock ?? (allTenantsMode ? "Choose an organization in the header first" : null);

  const [busy, setBusy] = useState<string | null>(null);
  const [outcomes, setOutcomes] = useState<ActionOutcome[] | null>(null);
  const [installDialog, setInstallDialog] = useState<InstallDialog | null>(null);
  const [rollbackPkg, setRollbackPkg] = useState<PackageRow | null>(null);
  const [schedulesPkg, setSchedulesPkg] = useState<string | null>(null);
  const [withdrawTarget, setWithdrawTarget] = useState<WithdrawTarget | null>(null);
  const [detailPkg, setDetailPkg] = useState<PackageRow | null>(null);

  // How many publishers offer each name: a second one is worth pointing out.
  const publishersByName = useMemo(() => {
    const counts = new Map<string, number>();
    for (const pkg of packages) counts.set(pkg.bundle_id, (counts.get(pkg.bundle_id) ?? 0) + 1);
    return counts;
  }, [packages]);

  const runSteps = async (action: string, bundleId: string, steps: ActionStep[]) => {
    const results: ActionOutcome[] = [];
    for (const [index, step] of steps.entries()) {
      const who = step.tenantId ?? actor.tenantId ?? "your organization";
      setBusy(steps.length > 1 ? `${action} for ${who} (${index + 1}/${steps.length})…` : `${action} for ${who}…`);
      try {
        results.push({ action, bundleId, tenantId: step.tenantId, result: await step.call() });
      } catch (e) {
        results.push({ action, bundleId, tenantId: step.tenantId, error: errorText(e) });
      }
    }
    setBusy(null);
    setOutcomes(results);
    await queryClient.invalidateQueries({ queryKey: DEPLOY_QUERY_KEY });
    await queryClient.invalidateQueries({ queryKey: ["bundles"] });
  };

  const openInstall = (pkg: PackageRow, mode: "install" | "change", version = "") => {
    // Changing version offers the newest ("") unless the tenant runs it; then the first other version.
    const current = pkg.installed?.bundle_version;
    const first = mode === "change" && !version && current === pkg.versions[0]?.bundle_version
      ? pkg.versions.find((v) => v.bundle_version !== current)?.bundle_version ?? ""
      : version;
    setInstallDialog({ pkg, mode, version: first, tenants: targetTenant ? [targetTenant] : [], secrets: {} });
  };

  const confirmInstall = async (dialog: InstallDialog, withDependencies: boolean) => {
    const tenants = actor.isPlatform ? dialog.tenants : [targetTenant];
    if (tenants.length === 0) return;
    const { pkg, mode, version } = dialog;
    const chosen = version ? pkg.versions.find((v) => v.bundle_version === version) : pkg.versions[0];
    const declared = new Set((chosen?.secrets ?? []).map((s) => s.name));
    const typed = Object.entries(dialog.secrets).filter(([name, value]) => declared.has(name) && value);
    setInstallDialog(null);
    // Install, then set the secrets typed in the form on the same tenant; a secret that fails is said in the result.
    const installWithSecrets = async (tenantId: string | null): Promise<DeployResult> => {
      const result = await installPackage(pkg.bundle_id, tenantId, version, pkg.publisher, withDependencies);
      const added = (result.dependencies_installed ?? []).map((d) => d.bundle_id);
      if (added.length) result.note = `${result.note ? `${result.note} ` : ""}Also installed ${added.join(", ")}.`;
      const failed: string[] = [];
      for (const [name, value] of typed) {
        try {
          await setBundleSecret(pkg.bundle_id, tenantId, name, value);
        } catch (e) {
          failed.push(`${name} (${errorText(e)})`);
        }
      }
      if (!typed.length) return result;
      const said = failed.length
        ? `Secrets not set: ${failed.join("; ")}. Set them in the bundle's drawer.`
        : `Secrets set: ${typed.map(([name]) => name).join(", ")}.`;
      return { ...result, note: result.note ? `${result.note} ${said}` : said };
    };
    await runSteps(
      mode === "change" ? "Change version" : "Install",
      pkg.bundle_id,
      tenants.map((tenantId) => ({ tenantId, call: () => installWithSecrets(tenantId) })),
    );
  };

  const confirmRollback = async (pkg: PackageRow, version: string) => {
    setRollbackPkg(null);
    await runSteps("Roll back", pkg.bundle_id, [
      { tenantId: targetTenant, call: () => rollbackBundle(pkg.bundle_id, targetTenant, version, pkg.publisher) },
    ]);
  };

  /** The organization's installed packages that depend on ``bundleId``: an uninstall of it takes them too. */
  const dependentsOfInstall = (bundleId: string): string[] =>
    dependentsOf(bundleId, [...installsByBundle.values()].map((b) => ({ bundle_id: b.bundle_id, depends_on: b.catalog?.depends_on })));

  /** Uninstall the tenant's install of the name, with the packages that depend on it; ``publisher`` is the row's,
   * or the one that blocks it. */
  const confirmUninstall = async (pkg: PackageRow, publisher = pkg.publisher) => {
    const withDependents = dependentsOfInstall(pkg.bundle_id).length > 0;
    await runSteps("Uninstall", pkg.bundle_id, [
      {
        tenantId: targetTenant,
        call: async () => {
          const result = await uninstallBundle(pkg.bundle_id, targetTenant, publisher, withDependents);
          const also = (result.removed_with ?? []).map((r) => r.bundle_id);
          return also.length ? { ...result, note: `Also uninstalled ${also.join(", ")}.` } : result;
        },
      },
    ]);
  };

  const confirmWithdraw = async (target: WithdrawTarget, reason: string) => {
    setWithdrawTarget(null);
    await runSteps("Withdraw", target.pkg.bundle_id, [
      {
        tenantId: null,
        call: () => withdrawVersion(target.pkg.bundle_id, { bundle_version: target.version.bundle_version, publisher: target.pkg.publisher, reason }),
      },
    ]);
  };

  /** The publisher's record of withdrawing the version the tenant runs, when the listing carries it. */
  const withdrawalOf = (pkg: PackageRow) =>
    pkg.installed ? pkg.withdrawn?.find((w) => w.bundle_version === pkg.installed?.bundle_version) : undefined;

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: DEPLOY_QUERY_KEY });
  };

  const renderRuns = (pkg: PackageRow) => {
    const newest = pkg.versions[0];
    if (pkg.installed) {
      const install = installsByBundle.get(pkg.bundle_id);
      const seats = install?.seats;
      const behind = newest && pkg.installed.bundle_version !== newest.bundle_version;
      const withdrawn = pkg.installed.status === "withdrawn";
      const record = withdrawalOf(pkg);
      return (
        <Space size={4} orientation="vertical">
          <VersionLabel manifest={pkg.installed.manifest_version} content={pkg.installed.bundle_version} strong />
          <Space size={4} wrap>
            {withdrawn ? (
              <Tooltip
                title={
                  record?.reason
                    ? `${pkg.publisher} withdrew this version: ${record.reason}. The workers keep running it; change version or roll back.`
                    : `${pkg.publisher} withdrew this version. The workers keep running it; change version or roll back. Details has the reason.`
                }
              >
                <Tag color="red">withdrawn</Tag>
              </Tooltip>
            ) : null}
            {seats ? (
              <Tooltip title={`Runs as ${seatsCommitment(seats.size_class ?? "", seats.count)}. Change it in Details.`}>
                <Tag>
                  {seats.size_class}
                  {(seats.count ?? 1) > 1 ? ` × ${seats.count}` : ""}
                </Tag>
              </Tooltip>
            ) : null}
            {install?.needs_setup ? (
              <Tooltip title={`Required secrets not set: ${(install.missing_secrets ?? []).join(", ")}. Set them in Details.`}>
                <Tag color="red">needs setup</Tag>
              </Tooltip>
            ) : null}
            {pkg.installed.missing_dependencies?.length ? (
              <Tooltip title={`It depends on ${pkg.installed.missing_dependencies.join(", ")}, which ${targetTenant ?? "the organization"} does not run. Install ${pkg.installed.missing_dependencies.length > 1 ? "them" : "it"}, or uninstall this package.`}>
                <Tag color="red">needs {pkg.installed.missing_dependencies.join(", ")}</Tag>
              </Tooltip>
            ) : null}
            {followTag(pkg.installed.follow)}
            {behind && !withdrawn ? (
              <Tooltip title={`Newest is ${newest.manifest_version || shortVersion(newest.bundle_version)}`}>
                <Tag color="orange">newer available</Tag>
              </Tooltip>
            ) : null}
          </Space>
          {withdrawn ? (
            <Text type="danger" style={{ fontSize: 12 }}>
              {record?.reason ? `Withdrawn: ${record.reason}. ` : "Withdrawn by its publisher. "}
              Change version or roll back.
            </Text>
          ) : null}
        </Space>
      );
    }
    if (pkg.blocked_by) {
      return (
        <Space size={4} orientation="vertical">
          <Tooltip title={`An organization holds one install per name; ${targetTenant ?? "it"} runs ${pkg.blocked_by}'s ${pkg.bundle_id}`}>
            <Tag color="orange">runs {pkg.blocked_by}&apos;s</Tag>
          </Tooltip>
          <Text type="secondary" style={{ fontSize: 12 }}>
            uninstall that one first
          </Text>
        </Space>
      );
    }
    const shared = installsByBundle.get(pkg.bundle_id);
    if (allTenantsMode && shared) {
      return (
        <Space size={4} orientation="vertical">
          <VersionLabel manifest={shared.manifest_version} content={shared.bundle_version} />
          <Tag color="geekblue">platform's shared install</Tag>
        </Space>
      );
    }
    if (allTenantsMode) {
      return (
        <Text type="secondary" style={{ fontSize: 12 }}>
          pick an organization to see
        </Text>
      );
    }
    return <Text type="secondary">not installed</Text>;
  };

  const renderInstallStatus = (pkg: PackageRow) => {
    const install = installsByBundle.get(pkg.bundle_id);
    if (!install || (!pkg.installed && !allTenantsMode)) return "—";
    if (allTenantsMode && install.publisher && install.publisher !== pkg.publisher) return "—";
    // The workers behind it come for a platform admin only; everyone gets the one state.
    const states = Object.values(install.worker_state ?? {});
    const loaded = states.filter((s) => s.status === "loaded").length;
    const failed = states.filter((s) => s.status === "failed").length;
    return (
      <Space size={4} wrap>
        {deployStatusTag(install.status)}
        {bundleStateTag(install.state, install.state_error)}
        {states.length ? (
          <Text type="secondary" style={{ fontSize: 12, whiteSpace: "nowrap" }}>
            {loaded} loaded
            {failed ? <Text type="danger" style={{ fontSize: 12 }}>{` · ${failed} failed`}</Text> : null}
          </Text>
        ) : null}
      </Space>
    );
  };

  const columns: ColumnsType<PackageRow> = [
    {
      title: "Package",
      key: "package",
      render: (_, pkg) => (
        <Space size={2} orientation="vertical">
          <Space size="small">
            <Text code strong>
              {pkg.bundle_id}
            </Text>
            {pkg.type ? bundleTypeTag(pkg.type) : null}
            {pkg.versions[0]?.hosted ? (
              <Tooltip title="Its commands and tools run on the organization's bundle worker">
                <Tag color="purple">hosted</Tag>
              </Tooltip>
            ) : null}
          </Space>
          <Space size={4} wrap>
            <Text type="secondary" style={{ fontSize: 12 }}>
              namespace{" "}
              {pkg.namespace ? (
                <Text code style={{ fontSize: 11 }}>
                  {pkg.namespace}
                </Text>
              ) : (
                "—"
              )}
            </Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              publisher <Text code style={{ fontSize: 11 }}>{pkg.publisher}</Text>
            </Text>
            {publisherTag(pkg.publisher, targetTenant)}
            {(publishersByName.get(pkg.bundle_id) ?? 1) > 1 ? (
              <Tooltip title={`${publishersByName.get(pkg.bundle_id)} publishers offer a package named ${pkg.bundle_id}; an organization runs one of them`}>
                <Tag color="geekblue" style={{ fontSize: 10 }}>
                  one of {publishersByName.get(pkg.bundle_id)} publishers
                </Tag>
              </Tooltip>
            ) : null}
            {pkg.withdrawn?.length ? (
              <Tooltip title="Versions this publisher withdrew; expand the row to see them">
                <Tag color="volcano" style={{ fontSize: 10 }}>
                  {pkg.withdrawn.length} withdrawn
                </Tag>
              </Tooltip>
            ) : null}
          </Space>
        </Space>
      ),
    },
    {
      title: "Newest",
      key: "newest",
      render: (_, pkg) => {
        const v = pkg.versions[0];
        if (!v) return "—";
        return (
          <Space size={2} orientation="vertical">
            <VersionLabel manifest={v.manifest_version} content={v.bundle_version} />
            <Text type="secondary" style={{ fontSize: 12 }}>
              {formatUnix(v.published_at)}
              {v.published_by ? ` by ${v.published_by}` : ""}
            </Text>
          </Space>
        );
      },
    },
    {
      title: "Versions",
      key: "versions",
      width: 90,
      align: "center",
      render: (_, pkg) => <Tag>{pkg.versions.length}</Tag>,
    },
    {
      title: allTenantsMode ? "Runs" : `${targetTenant ?? "Organization"} runs`,
      key: "runs",
      render: (_, pkg) => renderRuns(pkg),
    },
    {
      title: "Install status",
      key: "status",
      render: (_, pkg) => renderInstallStatus(pkg),
    },
    {
      title: "Actions",
      key: "actions",
      render: (_, pkg) => {
        const installed = !!pkg.installed;
        const canInstall = !actionBlock && !busy;
        const canChange = !tenantBlock && !busy;
        const blockedReason = pkg.blocked_by
          ? `${targetTenant ?? "The organization"} runs ${pkg.blocked_by}'s ${pkg.bundle_id}; an organization holds one install per name. Uninstall it first.`
          : null;
        return (
          <Space size={0} wrap>
            {!installed
              ? withReason(
                  actionBlock ?? blockedReason,
                  <Button
                    type="link"
                    size="small"
                    icon={<CloudDownloadOutlined />}
                    disabled={!canInstall || !!pkg.blocked_by}
                    onClick={() => openInstall(pkg, "install")}
                  >
                    Install
                  </Button>,
                )
              : withReason(
                  tenantBlock,
                  <Button
                    type="link"
                    size="small"
                    icon={<SwapOutlined />}
                    disabled={!canChange || pkg.versions.length < 2}
                    onClick={() => openInstall(pkg, "change")}
                  >
                    Change version
                  </Button>,
                )}
            {installed
              ? withReason(
                  tenantBlock,
                  <Button type="link" size="small" icon={<RollbackOutlined />} disabled={!canChange} onClick={() => setRollbackPkg(pkg)}>
                    Roll back
                  </Button>,
                )
              : null}
            {installed && pkg.type === "app"
              ? withReason(
                  tenantBlock,
                  <Button type="link" size="small" icon={<ClockCircleOutlined />} disabled={!!tenantBlock}
                    onClick={() => setSchedulesPkg(pkg.bundle_id)}>
                    Schedules
                  </Button>,
                )
              : null}
            {!installed && pkg.blocked_by ? (
              <Popconfirm
                title={`Uninstall ${pkg.blocked_by}'s ${pkg.bundle_id} first`}
                description={
                  <span style={{ display: "inline-block", maxWidth: 360 }}>
                    Remove {targetTenant ?? "the organization"}&apos;s install of {pkg.blocked_by}&apos;s {pkg.bundle_id} and unload it from its workers, so
                    that {pkg.publisher}&apos;s can be installed under the name?
                  </span>
                }
                okText="Uninstall"
                okButtonProps={{ danger: true }}
                cancelText="Cancel"
                disabled={!canChange}
                onConfirm={() => confirmUninstall(pkg, pkg.blocked_by ?? "")}
              >
                {withReason(
                  tenantBlock,
                  <Button type="link" size="small" danger icon={<DeleteOutlined />} disabled={!canChange}>
                    Uninstall {pkg.blocked_by}&apos;s first
                  </Button>,
                )}
              </Popconfirm>
            ) : null}
            {installed ? (
              <Popconfirm
                title={dependentsOfInstall(pkg.bundle_id).length ? `Uninstall ${pkg.bundle_id} and what depends on it` : `Uninstall ${pkg.bundle_id}`}
                description={
                  <span style={{ display: "inline-block", maxWidth: 360 }}>
                    {dependentsOfInstall(pkg.bundle_id).length ? (
                      <>
                        {dependentsOfInstall(pkg.bundle_id).join(", ")} {dependentsOfInstall(pkg.bundle_id).length > 1 ? "depend" : "depends"} on it, so{" "}
                        {dependentsOfInstall(pkg.bundle_id).length > 1 ? "they are" : "it is"} uninstalled too.{" "}
                      </>
                    ) : null}
                    Remove {targetTenant ?? "the organization"}&apos;s install and unload it from its workers? If no other organization runs it, the
                    platform withdraws the package too, and it must be published again before anyone can install it.
                  </span>
                }
                okText="Uninstall"
                okButtonProps={{ danger: true }}
                cancelText="Cancel"
                disabled={!canChange}
                onConfirm={() => confirmUninstall(pkg)}
              >
                {withReason(
                  tenantBlock,
                  <Button type="link" size="small" danger icon={<DeleteOutlined />} disabled={!canChange}>
                    Uninstall
                  </Button>,
                )}
              </Popconfirm>
            ) : null}
            <Button type="link" size="small" icon={<InfoCircleOutlined />} onClick={() => setDetailPkg(pkg)}>
              Details
            </Button>
          </Space>
        );
      },
    },
  ];

  const versionColumns = (pkg: PackageRow): ColumnsType<PackageVersion> => [
    {
      title: "Version",
      key: "version",
      render: (_, v) => (
        <Space size="small">
          <VersionLabel manifest={v.manifest_version} content={v.bundle_version} strong={pkg.installed?.bundle_version === v.bundle_version} />
          {pkg.installed?.bundle_version === v.bundle_version ? <Tag color="green">runs</Tag> : null}
          {pkg.versions[0]?.bundle_version === v.bundle_version ? <Tag>newest</Tag> : null}
          {publishedWith(v.depends_on_versions) ? (
            <Tooltip title="What its publisher ran of each package it depends on when this version was published">
              <Text type="secondary" style={{ fontSize: 12 }}>
                published with {publishedWith(v.depends_on_versions)}
              </Text>
            </Tooltip>
          ) : null}
          {v.source ? (
            <Tooltip title={v.source.kind === "git"
              ? `Imported from ${v.source.url}${v.source.path ? ` (${v.source.path})` : ""} at ${v.source.ref || "its default branch"}, commit ${v.source.commit}`
              : `Imported from ${v.source.filename || "an archive"}, sha256 ${v.source.archive_sha256}`}>
              <Tag color="cyan">
                {v.source.kind === "git" ? `from ${(v.source.url || "").replace(/^https?:\/\//, "")} @ ${(v.source.commit || "").slice(0, 8)}`
                  : `from ${v.source.filename || "archive"}`}
              </Tag>
            </Tooltip>
          ) : null}
        </Space>
      ),
    },
    {
      title: "Type",
      key: "type",
      render: (_, v) => (
        <Space size={4}>
          {bundleTypeTag(v.type)}
          {v.namespace ? (
            <Tooltip title="Namespace">
              <Text code style={{ fontSize: 11 }}>
                {v.namespace}
              </Text>
            </Tooltip>
          ) : null}
        </Space>
      ),
    },
    { title: "Published", key: "published_at", render: (_, v) => formatUnix(v.published_at, true) },
    { title: "By", dataIndex: "published_by", key: "published_by", render: (by: string) => by || "—" },
    { title: "Hosted", key: "hosted", render: (_, v) => <ImageTags v={v} /> },
    {
      title: "Runtime",
      key: "runtime",
      render: (_, v) =>
        v.runtime ? (
          <Space orientation="vertical" size={0}>
            <Text code style={{ fontSize: 11 }}>
              {v.runtime}
            </Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {runtimeDetail(v)}
            </Text>
          </Space>
        ) : (
          <Text type="secondary">—</Text>
        ),
    },
    {
      title: "Available to",
      key: "available_to",
      render: (_, v) =>
        v.available_to?.length ? (
          <Space size={[4, 4]} wrap>
            {v.available_to.map((t) => (
              <Tag key={t}>{t}</Tag>
            ))}
          </Space>
        ) : (
          <Text type="secondary">every organization</Text>
        ),
    },
    {
      title: "",
      key: "action",
      width: 240,
      render: (_, v) => {
        const running = pkg.installed?.bundle_version === v.bundle_version;
        const block = running ? null : pkg.blocked_by ? `${targetTenant ?? "The organization"} runs ${pkg.blocked_by}'s ${pkg.bundle_id}; uninstall it first` : pkg.installed ? tenantBlock : actionBlock;
        return (
          <Space size={0}>
            {running
              ? null
              : withReason(
                  block,
                  <Button type="link" size="small" disabled={!!block || !!busy} onClick={() => openInstall(pkg, pkg.installed ? "change" : "install", v.bundle_version)}>
                    {pkg.installed ? "Switch to this" : "Install this"}
                  </Button>,
                )}
            {actor.isPlatform && actor.isAdmin ? (
              <Button type="link" size="small" danger icon={<StopOutlined />} disabled={!!busy} onClick={() => setWithdrawTarget({ pkg, version: v })}>
                Withdraw
              </Button>
            ) : null}
          </Space>
        );
      },
    },
  ];

  const withdrawnColumns: ColumnsType<NonNullable<PackageRow["withdrawn"]>[number]> = [
    { title: "Version", key: "version", render: (_, w) => <VersionLabel manifest={w.manifest_version} content={w.bundle_version} /> },
    { title: "Withdrawn", key: "at", render: (_, w) => formatUnix(w.at, true) },
    { title: "By", key: "by", render: (_, w) => w.by || "—" },
    { title: "Reason", key: "reason", render: (_, w) => (w.reason ? <Text>{w.reason}</Text> : <Text type="secondary">—</Text>) },
  ];

  const scopeBanner = allTenantsMode ? (
    <Alert
      type="info"
      showIcon
      style={{ marginBottom: 12 }}
      title="All organizations is selected in the header"
      description="The table lists every version the platform holds. Choose an organization in the header to see what it runs and to change it. Install still works here: it asks which organizations to install for."
    />
  ) : foreignScope ? (
    <Alert type="warning" showIcon style={{ marginBottom: 12 }} title={`An organization's admin deploys for its own organization ('${actor.tenantId}') only`} />
  ) : null;

  return (
    <>
      {scopeBanner}
      {packagesQuery.error ? (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 12 }}
          title="Could not list packages"
          description={(packagesQuery.error as Error).message}
        />
      ) : null}
      {installsQuery.error ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          title="Could not read the organization's installs"
          description={(installsQuery.error as Error).message}
        />
      ) : null}
      <Card
        title={
          <Space>
            <span>Packages</span>
            {targetTenant ? <Tag>{targetTenant}</Tag> : allTenantsMode ? <Tag>all organizations</Tag> : null}
          </Space>
        }
        extra={
          <Space>
            {busy ? (
              <Text type="secondary" style={{ fontSize: 12 }}>
                {busy}
              </Text>
            ) : null}
            {focusBundleId ? (
              <Tag>{focusBundleId}</Tag>
            ) : null}
            {focusBundleId ? (
              <Button size="small" type="link" onClick={() => onClearFocus?.()}>
                Show all packages
              </Button>
            ) : null}
            <Button size="small" icon={<ReloadOutlined />} onClick={refresh} loading={packagesQuery.isFetching}>
              Refresh
            </Button>
          </Space>
        }
      >
        <Table<PackageRow>
          rowKey={(pkg) => `${pkg.publisher}/${pkg.bundle_id}`}
          columns={columns}
          dataSource={shownPackages}
          loading={packagesQuery.isLoading}
          pagination={false}
          locale={{
            emptyText: (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={
                  packagesQuery.error
                    ? "Nothing to show"
                    : focusBundleId && packages.length > 0
                      ? `No package named ${focusBundleId} here`
                    : allTenantsMode || targetTenant
                      ? "No package versions to install. Publish one from the Deploy (git) or Upload tab."
                      : "No packages"
                }
              />
            ),
          }}
          expandable={{
            expandedRowRender: (pkg) => (
              <div style={{ margin: "4px 0 4px 24px" }}>
                <Table<PackageVersion>
                  rowKey="bundle_version"
                  size="small"
                  columns={versionColumns(pkg)}
                  dataSource={pkg.versions}
                  pagination={false}
                  locale={{ emptyText: "No version is offered any more" }}
                />
                {pkg.withdrawn?.length ? (
                  <div style={{ marginTop: 12 }}>
                    <Text strong style={{ display: "block", marginBottom: 4 }}>
                      Withdrawn by {pkg.publisher}
                    </Text>
                    <Table rowKey="bundle_version" size="small" columns={withdrawnColumns} dataSource={pkg.withdrawn} pagination={false} />
                  </div>
                ) : null}
              </div>
            ),
            expandIcon: ({ expanded, onExpand, record }) =>
              expanded ? (
                <DownOutlined style={{ marginRight: 8 }} onClick={(e) => onExpand(record, e)} />
              ) : (
                <RightOutlined style={{ marginRight: 8 }} onClick={(e) => onExpand(record, e)} />
              ),
          }}
        />
        <div style={{ marginTop: 8 }}>
          <Text type="secondary">
            {focusBundleId ? `Showing ${shownPackages.length} of ${packages.length} package(s)` : `Total: ${packages.length} package(s)`}
          </Text>
        </div>
      </Card>

      <InstallModal
        dialog={installDialog}
        onChange={setInstallDialog}
        onCancel={() => setInstallDialog(null)}
        onConfirm={confirmInstall}
        isPlatform={actor.isPlatform}
        ownTenant={targetTenant ?? actor.tenantId ?? "your organization"}
        targetTenant={targetTenant}
        tenantOptions={tenantOptions}
        tenantsLoading={tenantsQuery.isLoading}
        installsByBundle={installsByBundle}
        packages={packages}
        busy={!!busy}
      />

      <RollbackModal pkg={rollbackPkg} tenantId={targetTenant} busy={!!busy} onCancel={() => setRollbackPkg(null)} onConfirm={confirmRollback} />

      <WithdrawModal target={withdrawTarget} busy={!!busy} onCancel={() => setWithdrawTarget(null)} onConfirm={confirmWithdraw} />

      <DeployResultModal outcomes={outcomes} onClose={() => setOutcomes(null)} />

      <DeclaredSchedulesDrawer open={schedulesPkg !== null} bundleId={schedulesPkg ?? ""} tenantId={targetTenant ?? null}
        onClose={() => setSchedulesPkg(null)} />
      <BundleDetailDrawer
        bundleId={detailPkg?.bundle_id ?? null}
        tenantId={targetTenant}
        listed={detailPkg ? listedVersion(detailPkg) : null}
        onClose={() => setDetailPkg(null)}
      />
    </>
  );
}

interface RollbackModalProps {
  pkg: PackageRow | null;
  tenantId: string | null;
  busy: boolean;
  onCancel: () => void;
  onConfirm: (pkg: PackageRow, version: string) => void;
}

interface RollbackCandidate {
  bundle_version: string;
  manifest_version: string;
  at: number;
  event: string;
  stored: boolean;
}

/** Pick a version the tenant ran before, from the bundle's history in its registry. */
function RollbackModal({ pkg, tenantId, busy, onCancel, onConfirm }: RollbackModalProps) {
  const bundleId = pkg?.bundle_id ?? "";
  const historyQuery = useQuery({
    queryKey: historyQueryKey(bundleId, tenantId),
    queryFn: () => fetchBundleHistory(bundleId, tenantId),
    enabled: !!pkg,
    retry: false,
  });
  const [version, setVersion] = useState<string>("");

  const candidates = useMemo<RollbackCandidate[]>(() => {
    if (!pkg) return [];
    const current = pkg.installed?.bundle_version;
    const stored = new Set(pkg.versions.map((v) => v.bundle_version));
    const byVersion = new Map<string, RollbackCandidate>();
    for (const entry of (historyQuery.data?.history ?? []) as HistoryEntry[]) {
      const v = entry.bundle_version;
      if (!v || v === current || entry.event === "uninstall") continue;
      const known = byVersion.get(v);
      if (!known || entry.at > known.at) {
        byVersion.set(v, { bundle_version: v, manifest_version: entry.manifest_version ?? "", at: entry.at, event: entry.event, stored: stored.has(v) });
      }
    }
    return [...byVersion.values()].sort((a, b) => b.at - a.at);
  }, [pkg, historyQuery.data]);

  const chosen = version || candidates[0]?.bundle_version || "";

  return (
    <Modal
      open={!!pkg}
      title={pkg ? `Roll back ${pkg.bundle_id}` : ""}
      onCancel={() => {
        setVersion("");
        onCancel();
      }}
      onOk={() => {
        if (pkg && chosen) {
          setVersion("");
          onConfirm(pkg, chosen);
        }
      }}
      okText="Roll back"
      okButtonProps={{ disabled: !chosen }}
      confirmLoading={busy}
      width={640}
      destroyOnHidden
    >
      {pkg ? (
        <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
          <Text type="secondary">
            Runs <VersionLabel manifest={pkg.installed?.manifest_version} content={pkg.installed?.bundle_version} /> from{" "}
            <Text code>{pkg.publisher}</Text> now. Roll back installs a version {tenantId ? <Text code>{tenantId}</Text> : "the organization"} ran
            before and pins it.
          </Text>
          {historyQuery.error ? (
            <Alert type="error" showIcon title="Could not read the history" description={(historyQuery.error as Error).message} />
          ) : historyQuery.isLoading ? (
            <Text type="secondary">Loading history…</Text>
          ) : candidates.length === 0 ? (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No earlier version in this organization's history. Use Change version to install another version." />
          ) : (
            <Select
              style={{ width: "100%" }}
              value={chosen}
              onChange={setVersion}
              options={candidates.map((c) => ({
                value: c.bundle_version,
                label: (
                  <Space size="small">
                    <VersionLabel manifest={c.manifest_version} content={c.bundle_version} />
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {c.event} {formatUnix(c.at)}
                    </Text>
                    {!c.stored ? (
                      <Tooltip title="The platform's registry no longer lists this version; the roll back fails if its package was pruned">
                        <Tag color="orange">not in the platform registry</Tag>
                      </Tooltip>
                    ) : null}
                  </Space>
                ),
              }))}
            />
          )}
        </Space>
      ) : null}
    </Modal>
  );
}
