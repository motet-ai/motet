/**
 * Motet - Ops Dashboard - Scope Selector
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Description:
 *     The header's organization and project controls, shaped by role:
 *
 *     - Platform admin: an organization selector ("All organizations" or
 *       one organization, its tenant id beside the name) and a project
 *       selector for the chosen organization, behind a "Viewing:" chip
 *       naming what the pages act on.
 *     - Tenant admin: no organization control; the header names the
 *       organization. The project selector appears only when the
 *       organization has more than one active project.
 *     - Anyone else: nothing (App shows the not-an-administrator page).
 *
 *     "All organizations" and "All projects" are explicit options rather
 *     than an empty value; scope state maps them to null. The platform
 *     tenant is an ordinary catalog row, not a synonym for "All
 *     organizations".
 *
 * Last Modified: 2026-10-10
 *
 * Notes:
 *     Options come from GET /api/v1/tenants?include_projects=true, fetched
 *     only after login (``enabled``) and only for an administrator.
 *     Disabled organizations and projects are left out. With "All
 *     organizations" the project selector is off: a project id names a
 *     project only inside one organization.
 */
import { Alert, Button, Select, Space, Tag, Tooltip, Typography } from "antd";
import { ApartmentOutlined, BankOutlined, EyeOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { organizationLabel, type Authority } from "@motet/ui-common";
import type { Scope } from "../hooks/useScope";
import {
  TENANTS_CATALOG_QUERY_KEY,
  ensureTenantDefaults,
  fetchTenantCatalog,
  type ProjectInfo,
} from "../api/tenants";
import {
  activeProjects,
  manageRole,
  organizationOptionLabel,
  showsProjectPicker,
  viewingLabel,
} from "./scopeRules";

const { Text } = Typography;

// Widget-level values for the explicit "all" options. Scope state keeps using
// null, so nothing downstream needs to know about these.
const ALL_ORGANIZATIONS_OPTION = "__all_organizations__";
const ALL_PROJECTS_OPTION = "__all_projects__";

interface ScopeSelectorProps {
  scope: Scope;
  onChange: (scope: Partial<Scope>) => void;
  authority: Authority;
  /** Signed-in user's organization display name and tenant id (identity). */
  organizationName?: string | null;
  organizationId?: string | null;
  enabled?: boolean;
}

function ProjectSelect({
  scope,
  onChange,
  projects,
  loading,
  disabled,
}: {
  scope: Scope;
  onChange: (scope: Partial<Scope>) => void;
  projects: ProjectInfo[];
  loading: boolean;
  disabled?: boolean;
}) {
  return (
    <Select
      aria-label="Project"
      value={scope.projectId ?? ALL_PROJECTS_OPTION}
      onChange={(value) => onChange({ projectId: value === ALL_PROJECTS_OPTION ? null : value })}
      style={{ minWidth: 150 }}
      loading={loading}
      disabled={disabled}
      suffixIcon={<ApartmentOutlined />}
      options={[
        { value: ALL_PROJECTS_OPTION, label: "All projects" },
        ...projects.map((p) => ({ value: p.id, label: p.name || p.id })),
      ]}
    />
  );
}

export function ScopeSelector({
  scope,
  onChange,
  authority,
  organizationName,
  organizationId,
  enabled = true,
}: ScopeSelectorProps) {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const role = manageRole(authority);
  const isAdmin = role !== "none";

  const { data, isLoading, isError, error } = useQuery({
    queryKey: [...TENANTS_CATALOG_QUERY_KEY, enabled ? "in" : "out"],
    queryFn: () => fetchTenantCatalog(true),
    enabled: enabled && isAdmin,
    staleTime: 5 * 60 * 1000,
    retry: 1,
  });

  const seedMutation = useMutation({
    mutationFn: ensureTenantDefaults,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: TENANTS_CATALOG_QUERY_KEY });
    },
  });

  if (!isAdmin) {
    return null;
  }

  const tenants = (data?.tenants ?? []).filter((t) => t.status !== "disabled");
  const errorText = isError ? (
    <Text type="danger" style={{ fontSize: 11 }}>
      Organizations unavailable{error instanceof Error ? `: ${error.message}` : ""}
    </Text>
  ) : null;

  if (role === "tenant") {
    const ownId = scope.tenantId || organizationId || null;
    const own = tenants.find((t) => t.id === ownId) ?? tenants[0];
    const projects = activeProjects(own);
    const label = organizationLabel(organizationName, null) || own?.name || ownId || "";
    return (
      <Space size="small" className="scope-selector" align="center">
        <Space size={6} align="center" className="organization-name">
          <BankOutlined />
          <Text strong>{label}</Text>
        </Space>
        {showsProjectPicker(role, projects) ? (
          <ProjectSelect scope={scope} onChange={onChange} projects={projects} loading={isLoading} />
        ) : null}
        {errorText}
      </Space>
    );
  }

  const selected = scope.tenantId ? tenants.find((t) => t.id === scope.tenantId) : undefined;
  const projects = activeProjects(selected);
  const catalogEmpty = !isLoading && !isError && tenants.length === 0;
  const viewing = viewingLabel(scope, tenants);

  return (
    <Space size="small" className="scope-selector" align="center">
      <Tooltip title={scope.tenantId ? `Tenant id: ${scope.tenantId}` : "Pages show every organization"}>
        <Tag
          className="viewing-chip"
          color={scope.tenantId ? "processing" : "warning"}
          icon={<EyeOutlined />}
          style={{ fontSize: 13, padding: "2px 10px", marginInlineEnd: 0 }}
        >
          Viewing: <strong>{viewing}</strong>
        </Tag>
      </Tooltip>

      <Select
        aria-label="Organization"
        value={scope.tenantId ?? ALL_ORGANIZATIONS_OPTION}
        onChange={(value) =>
          onChange({
            tenantId: value === ALL_ORGANIZATIONS_OPTION ? null : value,
            projectId: null,
          })
        }
        style={{ minWidth: 180 }}
        loading={isLoading}
        showSearch
        optionFilterProp="label"
        suffixIcon={<BankOutlined />}
        notFoundContent={catalogEmpty ? "No organizations in the catalog" : undefined}
        options={[
          { value: ALL_ORGANIZATIONS_OPTION, label: "All organizations" },
          ...tenants.map((t) => ({ value: t.id, label: organizationOptionLabel(t) })),
        ]}
      />

      <ProjectSelect
        scope={scope}
        onChange={onChange}
        projects={projects}
        loading={isLoading}
        disabled={!scope.tenantId}
      />

      {catalogEmpty && (
        <Alert
          type="info"
          showIcon
          banner
          style={{ padding: "2px 8px", maxWidth: 420 }}
          title={
            <Space size="small">
              <Text style={{ fontSize: 12 }}>Catalog empty</Text>
              <Button
                size="small"
                type="link"
                loading={seedMutation.isPending}
                onClick={() => seedMutation.mutate()}
              >
                Seed Defaults
              </Button>
              <Button size="small" type="link" onClick={() => navigate("/organizations")}>
                Organizations
              </Button>
            </Space>
          }
        />
      )}

      {errorText}
    </Space>
  );
}
