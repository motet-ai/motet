/**
 * Motet - Ops Dashboard - Install or change a package's version (Packages tab)
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     The confirmation the Packages tab installs a package or changes its
 *     version with: the organizations it installs for (a platform admin
 *     picks one or more), the version (the newest, or a chosen one), the
 *     secrets the chosen version's manifest declares, what that version
 *     reaches in labeled lines (``ReachSections``: Network as host chips,
 *     People's accounts with each service's level pill and the publisher's
 *     reason quoted, Workspace with its size and that it counts in the
 *     seat budget, then the rest under Also) and how it differs
 *     from the version the organization runs, so a version held for a new
 *     or raised credential shows the new lines,
 *     and the packages it depends on that the install also adds, each with
 *     what it reaches.
 *
 * Usage:
 *     <InstallModal dialog={dialog} onChange={setDialog} onCancel={...} onConfirm={(dialog, withDependencies) => ...}
 *       isPlatform={false} ownTenant="acme" targetTenant="acme" tenantOptions={[]} tenantsLoading={false}
 *       installsByBundle={installs} packages={packages} busy={false} />
 *
 * Notes:
 *     - ``onConfirm`` says whether the dialog listed dependencies to add; the install then brings them
 *       (``with_dependencies``). The tab runs the install and sets the typed secrets on each tenant.
 */
import { useMemo } from "react";
import { Alert, Modal, Select, Space, Tag, Typography } from "antd";
import { dependenciesToInstall } from "../../api/bundleRules";
import type { InstallSummary, PackageRow, PackageVersion } from "../../api/deploy";
import { formatUnix, shortVersion, VersionLabel } from "./format";
import { ReachList, ReachSections, describeReach, reachDiff } from "./reach";
import { SecretInputs } from "./SecretsSection";

const { Text } = Typography;

export interface InstallDialog {
  pkg: PackageRow;
  mode: "install" | "change";
  /** Content version; empty means the publisher's newest. */
  version: string;
  tenants: string[];
  /** Values typed for the chosen version's declared secrets, set on each tenant after its install. */
  secrets: Record<string, string>;
}

interface InstallModalProps {
  dialog: InstallDialog | null;
  onChange: (dialog: InstallDialog) => void;
  onCancel: () => void;
  onConfirm: (dialog: InstallDialog, withDependencies: boolean) => void;
  /** A platform admin picks the organizations; anyone else installs for ``ownTenant``. */
  isPlatform: boolean;
  ownTenant: string;
  /** The organization in scope: what it runs decides the dependencies the install adds. */
  targetTenant: string | null;
  tenantOptions: { value: string; label: string }[];
  tenantsLoading: boolean;
  installsByBundle: Map<string, InstallSummary>;
  packages: PackageRow[];
  busy: boolean;
}

function versionOptionLabel(v: PackageVersion, extra?: string) {
  return (
    <Space size="small">
      <VersionLabel manifest={v.manifest_version} content={v.bundle_version} />
      <Text type="secondary" style={{ fontSize: 12 }}>
        {formatUnix(v.published_at)}
        {v.published_by ? ` · ${v.published_by}` : ""}
      </Text>
      {v.hosted ? <Tag color="purple">hosted</Tag> : null}
      {v.image?.dependencies_unchanged ? <Tag color="green">dependencies unchanged</Tag> : null}
      {v.image?.audit?.fixable.length ? <Tag color="red">{v.image.audit.fixable.length} fixable HIGH/CRITICAL</Tag> : null}
      {extra ? <Tag color="green">{extra}</Tag> : null}
    </Space>
  );
}

export function InstallModal({
  dialog, onChange, onCancel, onConfirm, isPlatform, ownTenant, targetTenant, tenantOptions, tenantsLoading,
  installsByBundle, packages, busy,
}: InstallModalProps) {
  const versionOptions = useMemo(() => {
    if (!dialog) return [];
    const { pkg, mode } = dialog;
    const current = pkg.installed?.bundle_version;
    const newest = pkg.versions[0];
    const options: Array<{ value: string; label: React.ReactNode }> = [];
    if (newest && !(mode === "change" && current === newest.bundle_version)) {
      options.push({ value: "", label: versionOptionLabel(newest, "newest") });
    }
    for (const v of pkg.versions) {
      if (mode === "change" && v.bundle_version === current) continue;
      options.push({ value: v.bundle_version, label: versionOptionLabel(v) });
    }
    return options;
  }, [dialog]);

  const installTenants = dialog ? (isPlatform ? dialog.tenants : [ownTenant]) : [];

  // The reach of the version about to be installed, and how it differs from the version the tenant runs.
  const installReach = useMemo(() => {
    if (!dialog) return null;
    const { pkg, version } = dialog;
    const chosen = version ? pkg.versions.find((v) => v.bundle_version === version) : pkg.versions[0];
    if (!chosen) return null;
    const lines = describeReach(chosen.permissions, chosen.depends_on, chosen.network, chosen.workspace);
    const running = pkg.installed ? pkg.versions.find((v) => v.bundle_version === pkg.installed?.bundle_version) : undefined;
    const diff = running && running.bundle_version !== chosen.bundle_version
      ? reachDiff(describeReach(running.permissions, running.depends_on, running.network, running.workspace), lines)
      : null;
    // The packages it depends on that the organization does not run: Install adds them, each with its own reach.
    const adds = targetTenant
      ? dependenciesToInstall(pkg.bundle_id, chosen.depends_on, installsByBundle.keys(), packages, pkg.publisher)
      : [];
    return { chosen, lines, diff, runningKnown: !!running, adds };
  }, [dialog, installsByBundle, packages, targetTenant]);

  return (
    <Modal
      open={!!dialog}
      title={dialog ? `${dialog.mode === "change" ? "Change version of" : "Install"} ${dialog.pkg.bundle_id}` : ""}
      onCancel={onCancel}
      onOk={() => dialog && onConfirm(dialog, (installReach?.adds.length ?? 0) > 0)}
      okText={dialog?.mode === "change" ? "Change version" : "Install"}
      okButtonProps={{ disabled: installTenants.length === 0 || versionOptions.length === 0 }}
      confirmLoading={busy}
      width={640}
      destroyOnHidden
    >
      {dialog ? (
        <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
          <div>
            <Text strong style={{ display: "block", marginBottom: 4 }}>
              {isPlatform ? "Organizations" : "Organization"}
            </Text>
            {isPlatform ? (
              <Select
                mode="multiple"
                style={{ width: "100%" }}
                placeholder="Pick one or more organizations"
                value={dialog.tenants}
                onChange={(tenants: string[]) => onChange({ ...dialog, tenants })}
                options={tenantOptions}
                loading={tenantsLoading}
                notFoundContent={tenantsLoading ? "Loading…" : "No organizations in the catalog"}
              />
            ) : (
              <Tag>{installTenants[0]}</Tag>
            )}
          </div>
          <div>
            <Text strong style={{ display: "block", marginBottom: 4 }}>
              Version
            </Text>
            <Select
              style={{ width: "100%" }}
              value={dialog.version}
              onChange={(version: string) => onChange({ ...dialog, version })}
              options={versionOptions}
            />
            {dialog.mode === "change" && dialog.pkg.installed ? (
              <Text type="secondary" style={{ fontSize: 12, display: "block", marginTop: 4 }}>
                Runs{" "}
                <VersionLabel manifest={dialog.pkg.installed.manifest_version} content={dialog.pkg.installed.bundle_version} /> now.
                Installing a chosen version pins it; a shared publish no longer moves this organization.
              </Text>
            ) : null}
          </div>
          {installReach?.chosen.secrets?.length ? (
            <SecretInputs
              secrets={installReach.chosen.secrets}
              values={dialog.secrets}
              onChange={(secrets) => onChange({ ...dialog, secrets })}
            />
          ) : null}
          {installReach ? (
            <div>
              <Text strong style={{ display: "block", marginBottom: 4 }}>
                What it reaches
              </Text>
              <ReachSections permissions={installReach.chosen.permissions} dependsOn={installReach.chosen.depends_on}
                             network={installReach.chosen.network} workspace={installReach.chosen.workspace} />
              {installReach.diff && (installReach.diff.added.length || installReach.diff.removed.length) ? (
                <div style={{ marginTop: 8 }}>
                  {installReach.diff.added.length ? (
                    <>
                      <Text type="warning" strong style={{ display: "block", marginBottom: 2 }}>
                        Newly asks for, compared with the version it runs
                      </Text>
                      <ReachList lines={installReach.diff.added} compact />
                    </>
                  ) : null}
                  {installReach.diff.removed.length ? (
                    <>
                      <Text type="secondary" strong style={{ display: "block", margin: "6px 0 2px" }}>
                        No longer asks for
                      </Text>
                      <ReachList lines={installReach.diff.removed} compact />
                    </>
                  ) : null}
                </div>
              ) : installReach.diff ? (
                <Text type="secondary" style={{ fontSize: 12, display: "block", marginTop: 4 }}>
                  Same reach as the version it runs.
                </Text>
              ) : dialog.mode === "change" && !installReach.runningKnown ? (
                <Text type="secondary" style={{ fontSize: 12, display: "block", marginTop: 4 }}>
                  The version it runs is no longer listed, so no comparison is shown.
                </Text>
              ) : null}
            </div>
          ) : null}
          {installReach?.adds.length ? (
            <div>
              <Text strong style={{ display: "block", marginBottom: 4 }}>
                Also installs (it depends on {installReach.adds.length > 1 ? "them" : "it"})
              </Text>
              {installReach.adds.map((dep) => (
                <div key={dep.bundle_id} style={{ marginBottom: 6 }}>
                  <Space size={4} wrap>
                    <Text code>{dep.bundle_id}</Text>
                    {dep.version ? <VersionLabel manifest={dep.version.manifest_version} content={dep.version.bundle_version} /> : null}
                    {dep.publisher ? <Text type="secondary">from {dep.publisher}</Text> : null}
                  </Space>
                  {dep.problem ? (
                    <Text type="danger" style={{ display: "block", fontSize: 12 }}>
                      Cannot be added here: {dep.problem}.
                    </Text>
                  ) : dep.version ? (
                    <ReachSections permissions={dep.version.permissions} dependsOn={dep.version.depends_on}
                                   network={dep.version.network} workspace={dep.version.workspace} />
                  ) : null}
                </div>
              ))}
            </div>
          ) : null}
          <Alert
            type="info"
            showIcon
            title={
              <span>
                {dialog.mode === "change" ? "Change" : "Install"} <Text code>{dialog.pkg.bundle_id}</Text> from{" "}
                <Text code>{dialog.pkg.publisher}</Text>{" "}
                {dialog.version ? `at ${shortVersion(dialog.version)}` : "at the newest version"} for{" "}
                {installTenants.length ? installTenants.map((t) => <Tag key={t}>{t}</Tag>) : <Text type="danger">no organization picked</Text>}
              </span>
            }
            description="The deploy waits for the organization's live workers to report (up to the converge timeout), then shows what acked, failed or is still pending."
          />
        </Space>
      ) : null}
    </Modal>
  );
}
