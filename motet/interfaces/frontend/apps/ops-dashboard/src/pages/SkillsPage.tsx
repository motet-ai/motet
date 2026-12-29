/**
 * Motet - Ops Dashboard - Skills Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Description:
 *     Top-level operator view for installed Agent Skills discovered from
 *     deployed bundle catalogs. Each row shows the programs a skill needs
 *     (one its bundle's image stack lacks flagged) and the sibling skills it
 *     reads by relative path, which its workspace holds beside it.
 *
 *     **Add skills** (an organization's admin) makes a skills package from
 *     Agent Skills folders in a git repository or a zip archive, previewed
 *     and then published for the organization in the header
 *     (``bundles/AddSkillsModal``), and shows the deploy result. A skill's
 *     Package column names the package it came from, with its version, and
 *     links to that package on the Bundles page's Packages tab, where its
 *     version is changed or it is uninstalled.
 *
 * Last Modified: 2026-12-28
 */
import { useMemo, useState } from "react";
import { Alert, Button, Card, Input, Space, Table, Tag, Tooltip, Typography } from "antd";
import { BookOutlined, PlusOutlined } from "@ant-design/icons";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { getAuthHeaders } from "../api/http";
import { scopedPath, scopedUrl } from "../api/scope";
import { DEPLOY_QUERY_KEY } from "../api/deploy";
import type { Scope } from "../hooks/useScope";
import { useDeployTarget } from "../hooks/useActor";
import { AddSkillsModal } from "./bundles/AddSkillsModal";
import { DeployResultModal, type ActionOutcome } from "./bundles/DeployResultModal";
import { shortVersion } from "./bundles/format";

const { Title, Text } = Typography;

interface SkillsPageProps {
  scope: Scope;
}

interface BundleSkill {
  skill_id?: string;
  name?: string;
  description?: string;
  path?: string;
  dir?: string;
  dir_matches_name?: boolean;
  source?: string;
  bundle_id: string;
  bundle_version?: string;
  base_image_stack?: string;
  runtime_capabilities?: string[];
  requirements_path?: string;
  oci_image_ref?: string;
  execution_available?: boolean;
  links?: string[];
  requires_bins?: string[];
  missing_bins?: string[];
}

interface ListResponse {
  skills: BundleSkill[];
  total: number;
}

interface SkillRow {
  key: string;
  skillId: string;
  name: string;
  description?: string;
  bundleId: string;
  bundleVersion?: string;
  bundleStatus?: string;
  path?: string;
  dir?: string;
  dirMatchesName?: boolean;
  baseImageStack?: string;
  runtimeCapabilities: string[];
  requirementsPath?: string;
  ociImageRef?: string;
  executionAvailable: boolean;
  links: string[];
  requiresBins: string[];
  missingBins: string[];
}

async function fetchSkills(scope: Scope): Promise<ListResponse> {
  const headers = getAuthHeaders();
  const response = await fetch(scopedUrl("/api/v1/skills", scope), { headers });
  if (!response.ok) throw new Error(`HTTP ${response.status}: ${response.statusText}`);
  const data = await response.json();
  return { skills: data.skills ?? [], total: data.total ?? 0 };
}

function skillRowsFromResponse(skills: BundleSkill[]): SkillRow[] {
  return skills.map((skill, index) => {
    const name = skill.name || skill.dir || "skill";
    const skillId = skill.skill_id || `${skill.bundle_id}.${name}`;
    return {
      key: `${skill.bundle_id}:${skillId}:${index}`,
      skillId,
      name,
      description: skill.description,
      bundleId: skill.bundle_id,
      bundleVersion: skill.bundle_version,
      path: skill.path,
      dir: skill.dir,
      dirMatchesName: skill.dir_matches_name,
      baseImageStack: skill.base_image_stack,
      runtimeCapabilities: skill.runtime_capabilities ?? [],
      requirementsPath: skill.requirements_path,
      ociImageRef: skill.oci_image_ref,
      executionAvailable: skill.execution_available ?? true,
      links: skill.links ?? [],
      requiresBins: skill.requires_bins ?? [],
      missingBins: skill.missing_bins ?? [],
    };
  });
}

export function SkillsPage({ scope }: SkillsPageProps) {
  const [search, setSearch] = useState("");
  const queryClient = useQueryClient();
  const { actor, targetTenant } = useDeployTarget(scope);
  const [addSkillsOpen, setAddSkillsOpen] = useState(false);
  const [outcomes, setOutcomes] = useState<ActionOutcome[] | null>(null);

  const { data, isLoading, error } = useQuery({
    queryKey: ["skills", scope.tenantId, scope.projectId],
    queryFn: () => fetchSkills(scope),
    refetchInterval: 5000,
  });

  const rows = useMemo(
    () => skillRowsFromResponse(data?.skills ?? []).sort((a, b) => a.skillId.localeCompare(b.skillId)),
    [data?.skills],
  );
  const bundlesWithSkills = useMemo(
    () => new Set(rows.map((row) => row.bundleId)).size,
    [rows],
  );
  const executableRows = rows.filter((row) => row.baseImageStack || row.runtimeCapabilities.length > 0);
  const normalizedSearch = search.trim().toLowerCase();
  const filteredRows = useMemo(() => {
    if (!normalizedSearch) return rows;
    return rows.filter((row) => {
      const haystack = [
        row.skillId,
        row.name,
        row.description ?? "",
        row.bundleId,
        row.path ?? "",
        row.baseImageStack ?? "",
        row.runtimeCapabilities.join(" "),
        row.requiresBins.join(" "),
        row.links.join(" "),
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(normalizedSearch);
    });
  }, [rows, normalizedSearch]);

  return (
    <div>
      <div className="page-header" style={{ marginBottom: 16 }}>
        <Title level={2}>
          <BookOutlined style={{ marginRight: 12 }} />
          Skills
        </Title>
        <Text type="secondary">
          The Agent Skills your installed packages carry. Add skills from a git repository or a zip archive.
        </Text>
      </div>

      {error && (
        <Alert
          title="Error loading skills"
          description={String(error)}
          type="error"
          style={{ marginBottom: 16 }}
        />
      )}

      <Card size="small" style={{ marginBottom: 16 }}>
        <Space size={24} wrap>
          <div>
            <Text type="secondary">Installed Skills: </Text>
            <Text strong>{rows.length}</Text>
          </div>
          <div>
            <Text type="secondary">Packages With Skills: </Text>
            <Text strong>{bundlesWithSkills}</Text>
          </div>
          <div>
            <Text type="secondary">Runtime Hints: </Text>
            <Text strong>{executableRows.length}</Text>
          </div>
          <div>
            <Text type="secondary">Visible After Filter: </Text>
            <Text strong>{filteredRows.length}</Text>
          </div>
        </Space>
      </Card>

      <Card
        title="Installed skills"
        extra={
          <Tooltip title={actor.isAdmin ? undefined : "Adding skills needs the tenant-admin role or the platform role"}>
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setAddSkillsOpen(true)} disabled={!actor.isAdmin}>
              Add skills
            </Button>
          </Tooltip>
        }
      >
        <Input.Search
          allowClear
          value={search}
          onChange={(e) => setSearch(e.target.value)}
          placeholder="Search by skill, package, description, path, or runtime capability"
          style={{ maxWidth: 620, marginBottom: 12 }}
        />
        <Table
          rowKey="key"
          loading={isLoading}
          dataSource={filteredRows}
          pagination={{ pageSize: 25 }}
          columns={[
            {
              title: "Skill",
              dataIndex: "skillId",
              key: "skillId",
              width: 260,
              render: (skillId: string, row: SkillRow) => (
                <Space orientation="vertical" size={0}>
                  <Text code>{skillId}</Text>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {row.name}
                  </Text>
                </Space>
              ),
            },
            {
              title: "Package",
              dataIndex: "bundleId",
              key: "bundleId",
              width: 190,
              render: (bundleId: string, row: SkillRow) => (
                <Space orientation="vertical" size={0}>
                  <Link
                    to={scopedPath("/tools/bundles", scope, { tab: "packages", package: bundleId })}
                    title="Change its version or uninstall it on Packages"
                  >
                    <Text code>{bundleId}</Text>
                  </Link>
                  {row.bundleVersion ? (
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {shortVersion(row.bundleVersion)}
                    </Text>
                  ) : null}
                  {row.bundleStatus ? <Tag>{row.bundleStatus}</Tag> : null}
                </Space>
              ),
            },
            {
              title: "Runtime",
              key: "runtime",
              width: 260,
              render: (_: unknown, row: SkillRow) => (
                <Space wrap size={[4, 4]}>
                  {row.baseImageStack ? <Tag color="blue">{row.baseImageStack}</Tag> : null}
                  {row.runtimeCapabilities.map((capability) => (
                    <Tag key={capability} color="purple">
                      {capability}
                    </Tag>
                  ))}
                  {!row.baseImageStack && row.runtimeCapabilities.length === 0 ? (
                    <Text type="secondary">platform default</Text>
                  ) : null}
                </Space>
              ),
            },
            {
              title: "Execution",
              key: "execution",
              width: 180,
              render: (_: unknown, row: SkillRow) => (
                <Space orientation="vertical" size={0}>
                  <Tag color={row.executionAvailable ? "green" : "default"}>
                    {row.executionAvailable ? "workspace shell" : "activation only"}
                  </Tag>
                  {row.requirementsPath ? (
                    <Text code style={{ fontSize: 11 }}>
                      {row.requirementsPath}
                    </Text>
                  ) : null}
                </Space>
              ),
            },
            {
              title: "Needs",
              key: "needs",
              width: 220,
              render: (_: unknown, row: SkillRow) => {
                if (row.requiresBins.length === 0 && row.links.length === 0) {
                  return <Text type="secondary">—</Text>;
                }
                return (
                  <Space orientation="vertical" size={2}>
                    {row.requiresBins.length > 0 ? (
                      <Space wrap size={[4, 4]}>
                        {row.requiresBins.map((program) =>
                          row.missingBins.includes(program) ? (
                            <Tag key={program} color="red" title={`Its stack does not carry ${program}`}>
                              {program} (not on its stack)
                            </Tag>
                          ) : (
                            <Tag key={program}>{program}</Tag>
                          ),
                        )}
                      </Space>
                    ) : null}
                    {row.links.length > 0 ? (
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        Reads {row.links.join(", ")}
                      </Text>
                    ) : null}
                  </Space>
                );
              },
            },
            {
              title: "Path",
              dataIndex: "path",
              key: "path",
              width: 220,
              render: (path: string | undefined, row: SkillRow) => (
                <Space orientation="vertical" size={0}>
                  {path ? <Text code>{path}</Text> : <Text type="secondary">—</Text>}
                  {row.dir && row.dirMatchesName === false ? (
                    <Tag color="orange">dir/name mismatch</Tag>
                  ) : null}
                </Space>
              ),
            },
            {
              title: "Description",
              dataIndex: "description",
              key: "description",
              render: (description: string | undefined) => description || <Text type="secondary">—</Text>,
            },
          ]}
          locale={{ emptyText: "No skills installed" }}
        />
      </Card>

      <AddSkillsModal
        open={addSkillsOpen}
        tenantId={targetTenant}
        platformAdmin={actor.isPlatform}
        onClose={() => setAddSkillsOpen(false)}
        onPublished={(result) => {
          setAddSkillsOpen(false);
          setOutcomes([{ action: "Add skills", bundleId: result.bundle_id, tenantId: targetTenant, result }]);
          void queryClient.invalidateQueries({ queryKey: ["skills"] });
          void queryClient.invalidateQueries({ queryKey: DEPLOY_QUERY_KEY });
        }}
      />
      <DeployResultModal outcomes={outcomes} onClose={() => setOutcomes(null)} />
    </div>
  );
}
