/**
 * Motet - Ops Dashboard - Bundle display helpers
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-30
 *
 * Description:
 *     Formatting shared by the Bundles page and its install screen: short
 *     content versions, Unix timestamps, and the tags for a deploy's status,
 *     a worker's load status, an install's ``follow``, a bundle's type and
 *     whose a bundle is (own, platform or third party).
 */
import { Tag, Tooltip, Typography } from "antd";
import type { ReactNode } from "react";

import { bundleTypeColor, publisherSource } from "../../api/bundleRules";
import { bundleStateWord } from "../../api/vocabulary";
const { Text } = Typography;

/** The first 12 characters of a content version (a git tree SHA or an upload's SHA-256). */
export function shortVersion(version: string | undefined | null): string {
  const value = String(version ?? "");
  if (!value) return "—";
  return value.length > 12 ? value.slice(0, 12) : value;
}

/** A time as a local date and time: Unix seconds (number or numeric string), or an ISO 8601 string. */
export function formatUnix(raw: string | number | undefined | null, withSeconds = false): string {
  if (raw == null || raw === "") return "—";
  const numeric = typeof raw === "number" ? raw : /^\d+(\.\d+)?$/.test(raw.trim()) ? parseFloat(raw) : NaN;
  const millis = Number.isNaN(numeric) ? Date.parse(String(raw)) : numeric * 1000;
  if (Number.isNaN(millis) || millis <= 0) return "—";
  return new Date(millis).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    ...(withSeconds ? { second: "2-digit" } : {}),
  });
}

const DEPLOY_STATUS_COLORS: Record<string, string> = {
  complete: "green",
  no_change: "default",
  degraded: "orange",
  failed: "red",
  publishing: "blue",
  propagating: "blue",
  undeployed: "default",
  partial: "orange",
};

/** A deploy's overall status: complete, no_change, degraded, failed, publishing, propagating. */
export function deployStatusTag(status: string | undefined | null): ReactNode {
  if (!status) return "—";
  return <Tag color={DEPLOY_STATUS_COLORS[status] ?? "default"}>{status}</Tag>;
}

const LOAD_STATUS_COLORS: Record<string, string> = {
  loaded: "green",
  failed: "red",
};

/** What a worker reported for a bundle: loaded or failed. */
export function loadStatusTag(status: string | undefined | null): ReactNode {
  if (!status) return "—";
  return <Tag color={LOAD_STATUS_COLORS[status] ?? "default"}>{status}</Tag>;
}

const BUNDLE_STATE_COLORS: Record<string, string> = { installed: "green", starting: "blue", failed: "red" };

/** An install's one state (installed, starting, failed to start), the reason on hover when it failed. */
export function bundleStateTag(state: string | undefined | null, error?: string | null): ReactNode {
  if (!state) return "—";
  const tag = <Tag color={BUNDLE_STATE_COLORS[state] ?? "default"}>{bundleStateWord(state)}</Tag>;
  return error ? <Tooltip title={error}>{tag}</Tooltip> : tag;
}

/** An install's ``follow``: ``latest`` takes the publisher's newest; ``pin`` keeps the version. */
export function followTag(follow: string | undefined | null): ReactNode {
  if (!follow) return null;
  return follow === "latest" ? (
    <Tooltip title="Takes the publisher's newest version at each shared publish">
      <Tag color="blue">follows latest</Tag>
    </Tooltip>
  ) : (
    <Tooltip title="Keeps this version until an operator changes it">
      <Tag>pinned</Tag>
    </Tooltip>
  );
}

/** ``1.2.0 · a1b2c3d4e5f6`` with the full content version on hover and copy. */
export function VersionLabel({
  manifest,
  content,
  strong = false,
}: {
  manifest: string | undefined | null;
  content: string | undefined | null;
  strong?: boolean;
}) {
  if (!manifest && !content) return <Text type="secondary">—</Text>;
  return (
    <span style={{ whiteSpace: "nowrap" }}>
      <Text strong={strong}>{manifest || "—"}</Text>
      {content ? (
        <>
          <Text type="secondary"> · </Text>
          <Text code copyable={{ text: content, tooltips: ["Copy content version", "Copied"] }} style={{ fontSize: 11 }} title={content}>
            {shortVersion(content)}
          </Text>
        </>
      ) : null}
    </span>
  );
}

/** A bundle's type (tools, skills, mcp, app); "—" when it declared none. */
export function bundleTypeTag(type: string | undefined | null): ReactNode {
  if (!type) return <Text type="secondary">—</Text>;
  return <Tag color={bundleTypeColor(type)}>{type}</Tag>;
}

/** Whose a bundle is, from the organization in view: own, platform, or third party. */
export function publisherTag(publisher: string | undefined | null, tenantId: string | undefined | null): ReactNode {
  if (!publisher) return null;
  const source = publisherSource(publisher, tenantId);
  return (
    <Tooltip title={source.hint}>
      <Tag color={source.color} style={{ fontSize: 10 }}>
        {source.label}
      </Tag>
    </Tooltip>
  );
}
