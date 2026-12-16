/**
 * Motet - Chat Explorer - Scope Switcher
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-02
 *
 * Description:
 *     Where the person is working, at the left of the header: the
 *     organization and, when it has more than one active project, the
 *     project ("Acme › Default"). Both change everything the app shows
 *     (conversations, memory, files, connected accounts), so they are one
 *     control apart from the agent picker. Its menu lists the
 *     organization's projects, then the person's other organizations.
 *     Choosing a project switches in place; choosing an organization
 *     reloads the tab in it (``switchOrganization``), with no new sign-in.
 *     With one organization and one project it is plain text, not a menu.
 *
 * Dependencies:
 *     - Ant Design: Button, Dropdown, Typography
 *     - @motet/ui-common: switchOrganization, organizationChoiceLabel, OwnOrganization, ProjectOption
 *
 * Usage:
 *     <ScopeSwitcher
 *       organizationId={userTenantId}
 *       organizationName={userOrganizationName}
 *       organizations={useOwnOrganizations(auth.jwt)}
 *       projects={availableProjects}
 *       selectedProjectId={selectedProjectId}
 *       onSelectProject={selectProject}
 *       onOpen={refreshProjects}
 *     />
 *
 * Notes:
 *     - Renders nothing when neither the organization nor a project choice
 *       is known (signed out, an API key without an organization name).
 *     - Opening the menu re-reads the project list (``onOpen``).
 */
import { Button, Dropdown, Typography } from "antd";
import { CheckOutlined, DownOutlined } from "@ant-design/icons";
import {
  organizationChoiceLabel,
  switchOrganization,
  type OwnOrganization,
  type ProjectOption,
} from "@motet/ui-common";

const { Text } = Typography;

export interface ScopeSwitcherProps {
  /** The tab's organization id; null before identity is read. */
  organizationId?: string | null;
  /** The tab's organization name; the id stands in without one. */
  organizationName?: string | null;
  /** The person's organizations; another is offered only with two or more. */
  organizations: OwnOrganization[];
  /** The organization's active projects; a project choice only with two or more. */
  projects: ProjectOption[];
  /** The project the requests work in. */
  selectedProjectId: string;
  onSelectProject: (projectId: string) => void;
  /** Called when the menu opens (re-reads the project list). */
  onOpen?: () => void;
}

const CHECK = <CheckOutlined />;
const NO_ICON = <span className="scope-switcher-no-icon" />;

export function ScopeSwitcher({
  organizationId,
  organizationName,
  organizations,
  projects,
  selectedProjectId,
  onSelectProject,
  onOpen,
}: ScopeSwitcherProps) {
  const orgId = (organizationId || "").trim().toLowerCase();
  const orgLabel = (organizationName || "").trim() || orgId;
  const choosesProject = projects.length > 1;
  const choosesOrganization = organizations.length > 1;
  const project = projects.find((p) => p.id === selectedProjectId);
  const projectLabel = choosesProject ? project?.name || selectedProjectId : "";

  if (!orgLabel && !projectLabel) return null;

  const label = (
    <span className="scope-switcher-label">
      {orgLabel && <span className="scope-switcher-org">{orgLabel}</span>}
      {orgLabel && projectLabel && <span className="scope-switcher-sep" aria-hidden>›</span>}
      {projectLabel && <span className="scope-switcher-project">{projectLabel}</span>}
    </span>
  );
  const name = [orgLabel, projectLabel].filter(Boolean).join(", project ");

  if (!choosesProject && !choosesOrganization) {
    return (
      <Text className="scope-switcher scope-switcher-static" title={`Organization: ${orgLabel}`}>
        {label}
      </Text>
    );
  }

  const items = [
    ...(choosesProject
      ? [
          {
            type: "group" as const,
            key: "projects",
            label: orgLabel ? `Projects in ${orgLabel}` : "Projects",
            children: projects.map((p) => ({
              key: `project:${p.id}`,
              icon: p.id === selectedProjectId ? CHECK : NO_ICON,
              label: p.name || p.id,
              onClick: () => {
                if (p.id !== selectedProjectId) onSelectProject(p.id);
              },
            })),
          },
        ]
      : []),
    ...(choosesProject && choosesOrganization ? [{ type: "divider" as const }] : []),
    ...(choosesOrganization
      ? [
          {
            type: "group" as const,
            key: "organizations",
            label: "Organizations",
            children: organizations.map((org) => ({
              key: `organization:${org.id}`,
              icon: org.id === orgId ? CHECK : NO_ICON,
              label: organizationChoiceLabel(org),
              title: org.id,
              onClick: () => {
                if (org.id !== orgId) switchOrganization(org.id);
              },
            })),
          },
        ]
      : []),
  ];

  return (
    <Dropdown
      menu={{ items }}
      trigger={["click"]}
      placement="bottomLeft"
      onOpenChange={(open) => {
        if (open) onOpen?.();
      }}
    >
      <Button
        type="text"
        size="small"
        className="scope-switcher"
        aria-label={`Working in ${name}. Change organization or project`}
        aria-haspopup="menu"
      >
        {label}
        <DownOutlined className="scope-switcher-caret" />
      </Button>
    </Dropdown>
  );
}
