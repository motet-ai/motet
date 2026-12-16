/**
 * Motet - Ops Dashboard - Services Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-23
 *
 * Description:
 *     Credentials › Services, for the organization's admin: every service
 *     the organization's people can connect in their Lockbox
 *     (GET /api/v1/services). One line says what the page is; the rest is
 *     behind the info icon beside it. One row per service, in six columns:
 *     Service (its name, then "Platform" or "From acme" and a short
 *     description; the whole description on hover), Connect with
 *     (sign-in, token, or either; the host people sign in at on hover, and
 *     a tag when a sign-in's client secret is missing), Sent to (the first
 *     host and "+N"; every host and what the agent's code reaches with it
 *     on hover), Used by (Tools and Skills, as Manage's "Tools and skills"
 *     menu groups what is installed), People (how many connected it and
 *     how many need to reconnect) and Limits ("No limits" or the
 *     organization's narrowing tags, and Change). Change opens a dialog of
 *     four switches (not offered here, not for the agent's own code, not
 *     for skills, read only), saved with PUT
 *     /api/v1/services/{service}/narrowing. Add a service opens
 *     ``ServiceDefinitionDialog`` for a token service or a sign-in of the
 *     organization's own; such a row's Edit opens it to change or remove
 *     the service. Each Change button is named for its service
 *     ("Change GitHub").
 *
 * Dependencies:
 *     - ../api/services: fetchServices, saveNarrowing and the row rules
 *     - ./ServiceDefinitionDialog: adding, changing and removing the organization's own services
 *
 * Notes:
 *     - Nothing here reads a person's entry: never a value, an account name
 *       or a token's last characters. The counts link to People, which says
 *       who connected what.
 *     - A switch only narrows, and an installed MCP server or tools bundle is
 *       never narrowed here; the dialog says both before saving.
 *     - The table keeps fixed column widths (``SERVICES_COLUMN_WIDTHS``) and
 *       scrolls sideways below their sum rather than break a word: the
 *       description sits under the service's name and a host wraps only
 *       after a dot.
 */
import { Fragment, useState, type CSSProperties } from "react";
import { Link } from "react-router-dom";
import { Alert, Button, Card, Checkbox, Modal, Space, Table, Tag, Tooltip, Typography } from "antd";
import { ApiOutlined, InfoCircleOutlined, PlusOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { Authority } from "@motet/ui-common";
import { message } from "../antdApp";
import { HttpError, errorText } from "../api/http";
import {
  NARROWING_SWITCHES, NO_LIMITS, SERVICES_COLUMN_WIDTHS as WIDTHS, SERVICES_INTRO, SERVICES_MORE,
  SERVICES_TABLE_MIN_WIDTH, changeLabel, fetchServices, hostParts, impliedByNotOffered, narrowingChanged, narrowingTags,
  narrowingWords, ownService, peopleText, saveNarrowing, sentToSummary, serviceSubline, servicesKeys, takesText,
  usedByGroups, type ServiceNarrowing, type ServiceRow,
} from "../api/services";
import { scopedPath } from "../api/scope";
import { ServiceDefinitionDialog } from "./ServiceDefinitionDialog";
import type { Scope } from "../hooks/useScope";

const { Title, Text, Paragraph } = Typography;

/** A cell's words wrap between words, never inside one. */
const WORDS: CSSProperties = { overflowWrap: "normal", wordBreak: "normal" };

/** A host as a tag that wraps only after a dot, one host per line. */
function HostTag({ host }: { host: string }) {
  return (
    <Tag style={{ fontFamily: "monospace", whiteSpace: "normal", marginInlineEnd: 0, ...WORDS }}>
      {hostParts(host).map((part, i) => <Fragment key={i}>{part}<wbr /></Fragment>)}
    </Tag>
  );
}

interface ServicesPageProps {
  scope: Scope;
  authority: Authority;
  ownTenantId?: string | null;
}

interface NarrowingDialogProps {
  row: ServiceRow;
  scope: Scope;
  onClose: () => void;
}

function NarrowingDialog({ row, scope, onClose }: NarrowingDialogProps) {
  const queryClient = useQueryClient();
  const [wanted, setWanted] = useState<ServiceNarrowing>(row.narrowed);
  const save = useMutation({
    mutationFn: () => saveNarrowing(scope, row.service, wanted),
    onSuccess: () => {
      message.success(`Saved what this organization allows with ${row.title}.`);
      void queryClient.invalidateQueries({ queryKey: ["services"] });
      onClose();
    },
    onError: (err: unknown) => message.error(errorText(err)),
  });
  const changed = narrowingChanged(wanted, row.narrowed);
  return (
    <Modal
      open
      title={`What this organization allows with ${row.title}`}
      okText="Save"
      okButtonProps={{ disabled: !changed, loading: save.isPending }}
      onOk={() => save.mutate()}
      onCancel={onClose}
      width={560}
    >
      <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
        <Text type="secondary">
          These only narrow what {ownService(row) ? "your organization's definition" : "the platform"} allows. Each
          person still connects their own account and decides what may use it.
        </Text>
        {NARROWING_SWITCHES.map((s) => {
          const implied = impliedByNotOffered(s.key, wanted);
          return (
            <div key={s.key}>
              <Checkbox
                checked={wanted[s.key] || implied}
                disabled={implied}
                onChange={(e) => setWanted({ ...wanted, [s.key]: e.target.checked })}
              >
                <Text strong>{s.label}</Text>
              </Checkbox>
              <div style={{ marginLeft: 24 }}>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {implied ? "Already the case: it isn't offered here." : s.help}
                </Text>
              </div>
            </div>
          );
        })}
        <Alert type={changed ? "warning" : "info"} showIcon title={narrowingWords(wanted, row.title, ownService(row))}
               description="A change applies to everyone's next use and is recorded in the Audit log." />
      </Space>
    </Modal>
  );
}

export function ServicesPage({ scope, authority, ownTenantId }: ServicesPageProps) {
  const tenantId = authority.platformAdmin ? scope.tenantId : ownTenantId || scope.tenantId;
  const orgScope: Scope = { tenantId, projectId: null };
  const [editing, setEditing] = useState<ServiceRow | null>(null);
  // The organization's own token service being added (null) or changed (its row); undefined when no dialog is open.
  const [defining, setDefining] = useState<ServiceRow | null | undefined>(undefined);
  const services = useQuery({
    queryKey: servicesKeys.list(tenantId),
    queryFn: () => fetchServices(orgScope),
    enabled: Boolean(tenantId),
    refetchInterval: 60_000,
  });
  const data = services.data;

  const organization = data?.tenant_id ?? tenantId ?? "";
  const columns = [
    {
      title: "Service",
      key: "service",
      width: WIDTHS.service,
      render: (_: unknown, row: ServiceRow) => (
        <Space orientation="vertical" size={2} style={WORDS}>
          <Text strong>{row.title}</Text>
          <Tooltip title={row.description || undefined}>
            <Text type="secondary" style={{ fontSize: 12 }}>{serviceSubline(row, organization)}</Text>
          </Tooltip>
          {row.editable ? (
            <Button size="small" type="link" style={{ padding: 0, height: "auto", alignSelf: "flex-start" }}
                    aria-label={`Edit ${row.title}`} onClick={() => setDefining(row)}>
              Edit
            </Button>
          ) : null}
        </Space>
      ),
    },
    {
      title: "Connect with",
      key: "connect",
      width: WIDTHS.connect,
      render: (_: unknown, row: ServiceRow) => (
        <Space orientation="vertical" size={2} style={WORDS}>
          {row.signs_in_at ? (
            <Tooltip title={`People sign in at ${row.signs_in_at}`}><Text>{takesText(row.kinds)}</Text></Tooltip>
          ) : <Text>{takesText(row.kinds)}</Text>}
          {row.sign_in_form && row.client_secret_set === false ? <Tag color="red">Client secret missing</Tag> : null}
        </Space>
      ),
    },
    {
      title: (
        <Space size={4}>
          <span>Sent to</span>
          <Tooltip title="Where a workspace's network sends a person's credential for it. The agent's code never sees the credential itself.">
            <InfoCircleOutlined aria-label="About Sent to" />
          </Tooltip>
        </Space>
      ),
      key: "hosts",
      width: WIDTHS.hosts,
      render: (_: unknown, row: ServiceRow) => {
        if (!row.hosts.length) return <Text type="secondary" style={WORDS}>Not from workspaces</Text>;
        const { first, more } = sentToSummary(row.hosts);
        // Every host and what the agent's code reaches with it are a hover away.
        const all = (
          <div>
            {row.hosts.map((h) => <div key={h} style={{ fontFamily: "monospace" }}>{h}</div>)}
            {row.reaches ? <div style={{ marginTop: 6 }}>{row.reaches}</div> : null}
          </div>
        );
        return (
          <Tooltip title={all}>
            <Space size={4} wrap align="start">
              <HostTag host={first} />
              {more ? <Tag style={{ marginInlineEnd: 0 }}>+{more}</Tag> : null}
            </Space>
          </Tooltip>
        );
      },
    },
    {
      title: "Used by",
      key: "used_by",
      width: WIDTHS.used_by,
      render: (_: unknown, row: ServiceRow) => {
        if (!data?.askers_known) return <Text type="secondary">—</Text>;
        const groups = usedByGroups(row.asked_by);
        if (!groups.length) return <Text type="secondary" style={WORDS}>Nothing installed</Text>;
        return (
          <Space orientation="vertical" size={2} style={WORDS}>
            {groups.map((g) => (
              <div key={g.label} style={{ fontSize: 13 }}>
                <Text type="secondary" style={{ fontSize: 12 }}>{g.label}: </Text>
                <Text>{g.names.join(", ")}</Text>
              </div>
            ))}
          </Space>
        );
      },
    },
    {
      title: "People",
      key: "people",
      width: WIDTHS.people,
      render: (_: unknown, row: ServiceRow) => {
        if (!data?.people_known) return <Text type="secondary">—</Text>;
        const text = peopleText(row);
        return row.connected ? (
          <Link to={scopedPath("/organization/people", orgScope)}>
            <Text type={row.needs_reconnect ? "warning" : undefined}>{text}</Text>
          </Link>
        ) : (
          <Text type="secondary">{text}</Text>
        );
      },
    },
    {
      title: "Limits",
      key: "limits",
      width: WIDTHS.limits,
      render: (_: unknown, row: ServiceRow) => {
        const tags = narrowingTags(row.narrowed);
        const shown = tags.length ? (
          <Space size={[4, 4]} wrap>{tags.map((t) => <Tag key={t.text} color={t.color}>{t.text}</Tag>)}</Space>
        ) : (
          <Text type="secondary">{!row.narrowable ? "—" : NO_LIMITS}</Text>
        );
        if (!row.narrowable) {
          return <Tooltip title="A remote MCP server's sign-in is limited by turning the server off.">{shown}</Tooltip>;
        }
        return (
          <Space size={4} wrap>
            {shown}
            <Button size="small" type="link" aria-label={changeLabel(row)} onClick={() => setEditing(row)}>
              Change
            </Button>
          </Space>
        );
      },
    },
  ];

  return (
    <div>
      <div className="page-header">
        <Title level={2}>
          <ApiOutlined style={{ marginRight: 12 }} />
          Services
        </Title>
        <Paragraph type="secondary" style={{ maxWidth: 820 }}>
          {SERVICES_INTRO}{" "}
          <Tooltip title={SERVICES_MORE}>
            <InfoCircleOutlined aria-label="About Services" />
          </Tooltip>
        </Paragraph>
        {tenantId ? (
          <Button type="primary" icon={<PlusOutlined />} onClick={() => setDefining(null)}>Add a service</Button>
        ) : null}
      </div>
      {defining !== undefined ? (
        <ServiceDefinitionDialog key={defining?.service ?? "new"} scope={orgScope} row={defining}
                                 tenantId={data?.tenant_id ?? tenantId ?? ""} onClose={() => setDefining(undefined)} />
      ) : null}
      {editing ? <NarrowingDialog key={editing.service} row={editing} scope={orgScope} onClose={() => setEditing(null)} /> : null}
      {!tenantId ? (
        <Alert type="info" showIcon title="Choose an organization in the header to see its services." />
      ) : services.isError ? (
        <Alert type="error" showIcon title="Could not load the organization's services"
               description={services.error instanceof HttpError ? services.error.message : String(services.error)} />
      ) : (
        <Card size="small">
          {data && !data.askers_known ? (
            <Alert type="warning" showIcon style={{ marginBottom: 12 }}
                   title="What is installed could not be read just now, so no row says what asks for it." />
          ) : null}
          {data && !data.people_known ? (
            <Alert type="warning" showIcon style={{ marginBottom: 12 }}
                   title="People's connections could not be read just now, so no row counts them." />
          ) : data && !data.reconnect_known ? (
            <Alert type="warning" showIcon style={{ marginBottom: 12 }}
                   title="Which connections need reconnecting could not be read just now." />
          ) : null}
          <Table
            dataSource={data?.services ?? []}
            columns={columns}
            rowKey="service"
            loading={services.isPending}
            pagination={false}
            size="small"
            tableLayout="fixed"
            scroll={{ x: SERVICES_TABLE_MIN_WIDTH }}
            locale={{ emptyText: "No service can be connected in this organization yet." }}
          />
        </Card>
      )}
    </div>
  );
}
