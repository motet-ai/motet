/**
 * Motet - Ops Dashboard - Add skills (Skills page)
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     Makes a skills package from Agent Skills folders that live elsewhere:
 *     a git repository (a folder of it, or every skill in it, pinned to the
 *     commit) or a zip archive. The admin names the package and what its
 *     scripts may reach (no network by default), previews what would be
 *     published (POST /api/v1/deploy/skills-import/preview: the skills,
 *     the folders skipped and why, each skill's license, its scripts'
 *     packages, the programs it needs, the skills it links to, the lint
 *     findings), then publishes exactly that (POST
 *     /api/v1/deploy/skills-import with the preview's source_digest; a
 *     branch that moved since is refused).
 */
import { useState } from "react";
import { Alert, Button, Descriptions, Input, Modal, Radio, Select, Space, Table, Tag, Typography, Upload } from "antd";
import { UploadOutlined } from "@ant-design/icons";
import { publishFor, publishTargeting } from "../../api/bundleRules";
import { previewSkillsImport, publishSkillsImport, type DeployResult, type SkillsImportPreview, type SkillsImportSkill } from "../../api/deploy";
import { errorText } from "../../api/http";

const { Text } = Typography;

interface AddSkillsModalProps {
  open: boolean;
  /** The organization the package is published into and installed for; null publishes into the platform's registry, for every one. */
  tenantId: string | null;
  platformAdmin: boolean;
  onClose: () => void;
  onPublished: (result: DeployResult) => void;
}

type SourceKind = "git" | "zip";
type NetworkKind = "none" | "open" | "hosts";

export function AddSkillsModal({ open, tenantId, platformAdmin, onClose, onPublished }: AddSkillsModalProps) {
  const [kind, setKind] = useState<SourceKind>("git");
  const [gitUrl, setGitUrl] = useState("");
  const [ref, setRef] = useState("main");
  const [path, setPath] = useState("");
  const [creds, setCreds] = useState("");
  const [archive, setArchive] = useState<File | null>(null);
  const [name, setName] = useState("");
  const [namespace, setNamespace] = useState("");
  const [version, setVersion] = useState("1.0.0");
  const [network, setNetwork] = useState<NetworkKind>("none");
  const [hosts, setHosts] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [answer, setAnswer] = useState<SkillsImportPreview | null>(null);

  const networkValue = network === "hosts" ? `hosts:${hosts}` : network;
  const ready = kind === "git" ? !!gitUrl.trim() && !!ref.trim() : !!archive;

  const form = (digest?: string): FormData => {
    const data = new FormData();
    if (kind === "git") {
      data.append("git_url", gitUrl.trim());
      data.append("ref", ref.trim());
      if (creds.trim()) data.append("repo_creds_path", creds.trim());
    } else if (archive) {
      data.append("archive", archive, archive.name);
    }
    data.append("path", path.trim());
    data.append("name", name.trim());
    data.append("namespace", namespace.trim());
    data.append("version", version.trim() || "1.0.0");
    data.append("network", networkValue);
    if (digest) {
      data.append("source_digest", digest);
      if (tenantId) data.append("publisher", tenantId);
      const targeting = publishTargeting(tenantId, platformAdmin);
      if (targeting) data.append("targeting", JSON.stringify(targeting));
    }
    return data;
  };

  const reset = () => {
    setAnswer(null);
    setError(null);
  };

  const preview = async () => {
    setBusy(true);
    reset();
    try {
      setAnswer(await previewSkillsImport(form()));
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  const publish = async () => {
    if (!answer) return;
    setBusy(true);
    setError(null);
    try {
      const out = await publishSkillsImport(form(answer.source_digest));
      onPublished({ ...out, bundle_id: out.bundle_id || answer.bundle_id });
      reset();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  };

  const errors = (answer?.lint ?? []).filter((f) => f.severity === "error");
  const warnings = (answer?.lint ?? []).filter((f) => f.severity !== "error");

  return (
    <Modal
      open={open}
      title="Add skills"
      width={880}
      onCancel={() => {
        reset();
        onClose();
      }}
      footer={
        <Space>
          <Button onClick={preview} loading={busy && !answer} disabled={!ready}>
            {answer ? "Preview again" : "Preview"}
          </Button>
          <Button type="primary" onClick={publish} loading={busy && !!answer} disabled={!answer || !answer.passed}>
            Publish{publishFor(tenantId, platformAdmin)}
          </Button>
        </Space>
      }
    >
      <Space orientation="vertical" size={12} style={{ width: "100%" }}>
        <Text type="secondary">
          Skill folders (a SKILL.md and its files) are imported unchanged. A folder with a SKILL.md is one skill;
          otherwise every skill below it is imported.
        </Text>
        <Radio.Group value={kind} onChange={(e) => { setKind(e.target.value as SourceKind); reset(); }}>
          <Radio.Button value="git">Git repository</Radio.Button>
          <Radio.Button value="zip">Zip archive</Radio.Button>
        </Radio.Group>
        {kind === "git" ? (
          <Space wrap>
            <Input style={{ width: 380 }} placeholder="https://github.com/org/skills" value={gitUrl}
              onChange={(e) => { setGitUrl(e.target.value); reset(); }} />
            <Input style={{ width: 120 }} placeholder="branch or tag" value={ref}
              onChange={(e) => { setRef(e.target.value); reset(); }} />
            <Input style={{ width: 200 }} placeholder="vault credential (private repo)" value={creds}
              onChange={(e) => { setCreds(e.target.value); reset(); }} />
          </Space>
        ) : (
          <Upload accept=".zip" maxCount={1} beforeUpload={(file) => { setArchive(file); reset(); return false; }}
            onRemove={() => { setArchive(null); reset(); }}>
            <Button icon={<UploadOutlined />}>Choose a .zip</Button>
          </Upload>
        )}
        <Space wrap>
          <Input style={{ width: 240 }} placeholder="folder in it (optional)" value={path}
            onChange={(e) => { setPath(e.target.value); reset(); }} />
          <Input style={{ width: 160 }} placeholder="package name" value={name}
            onChange={(e) => { setName(e.target.value); reset(); }} />
          <Input style={{ width: 160 }} placeholder="namespace" value={namespace}
            onChange={(e) => { setNamespace(e.target.value); reset(); }} />
          <Input style={{ width: 90 }} placeholder="version" value={version}
            onChange={(e) => { setVersion(e.target.value); reset(); }} />
        </Space>
        <Space wrap>
          <Text>Scripts may reach</Text>
          <Select<NetworkKind> style={{ width: 170 }} value={network} onChange={(v) => { setNetwork(v); reset(); }}
            options={[
              { value: "none", label: "no network" },
              { value: "hosts", label: "only these hosts" },
              { value: "open", label: "the internet" },
            ]} />
          {network === "hosts" ? (
            <Input style={{ width: 320 }} placeholder="api.example.com, *.example.org" value={hosts}
              onChange={(e) => { setHosts(e.target.value); reset(); }} />
          ) : null}
        </Space>

        {error ? <Alert type="error" showIcon title="Not imported" description={error} /> : null}

        {answer ? (
          <Space orientation="vertical" size={8} style={{ width: "100%" }}>
            <Descriptions size="small" column={2} bordered>
              <Descriptions.Item label="Package">
                {answer.preview.bundle.name} <Text type="secondary">({answer.preview.bundle.namespace}, {answer.preview.bundle.version})</Text>
              </Descriptions.Item>
              <Descriptions.Item label="Source">
                {answer.preview.source.kind === "git"
                  ? `${answer.preview.source.url} @ ${(answer.preview.source.commit || "").slice(0, 12)}${answer.preview.source.path ? ` (${answer.preview.source.path})` : ""}`
                  : `${answer.preview.source.filename} (${(answer.preview.source.archive_sha256 || "").slice(0, 12)})`}
              </Descriptions.Item>
            </Descriptions>
            <Table<SkillsImportSkill>
              size="small"
              rowKey="name"
              pagination={false}
              dataSource={answer.preview.skills}
              columns={[
                {
                  title: "Skill",
                  key: "name",
                  render: (_: unknown, s) => (
                    <Space orientation="vertical" size={0}>
                      <Text code>{s.name}</Text>
                      {s.renamed ? <Text type="secondary" style={{ fontSize: 12 }}>from {s.folder}</Text> : null}
                    </Space>
                  ),
                },
                {
                  title: "License",
                  key: "license",
                  render: (_: unknown, s) =>
                    s.license || s.license_files.length ? (
                      <Text style={{ fontSize: 12 }}>{[s.license, ...s.license_files].filter(Boolean).join(" · ")}</Text>
                    ) : <Text type="secondary">none stated</Text>,
                },
                {
                  title: "Scripts' packages",
                  key: "scripts",
                  render: (_: unknown, s) =>
                    s.scripts.length ? (
                      <Space orientation="vertical" size={0}>
                        {s.scripts.map((sc) => (
                          <Text key={sc.path} style={{ fontSize: 12 }}>
                            {sc.path}: {sc.dependencies.join(", ") || "none"}
                            {sc.requires_python ? ` (Python ${sc.requires_python})` : ""}
                          </Text>
                        ))}
                      </Space>
                    ) : <Text type="secondary">—</Text>,
                },
                {
                  title: "Needs",
                  key: "needs",
                  render: (_: unknown, s) => (
                    <Space wrap size={[4, 4]}>
                      {s.requires_bins.map((p) => <Tag key={p}>{p}</Tag>)}
                      {s.links.length ? <Text type="secondary" style={{ fontSize: 12 }}>reads {s.links.join(", ")}</Text> : null}
                      {s.broken_links.length ? <Tag color="orange">{s.broken_links.length} broken link(s)</Tag> : null}
                    </Space>
                  ),
                },
              ]}
            />
            {answer.preview.skipped.length ? (
              <Alert type="warning" showIcon title={`${answer.preview.skipped.length} folder(s) skipped`}
                description={answer.preview.skipped.map((s) => `${s.folder}: ${s.reason}`).join("\n")} />
            ) : null}
            {errors.length ? (
              <Alert type="error" showIcon title="Publish would refuse it"
                description={errors.map((f) => `${f.file}: ${f.message}`).join("\n")} />
            ) : null}
            {warnings.length ? (
              <Alert type="info" showIcon title={`${warnings.length} lint warning(s)`}
                description={warnings.slice(0, 10).map((f) => `${f.file}: ${f.message}`).join("\n")} />
            ) : null}
          </Space>
        ) : null}
      </Space>
    </Modal>
  );
}
