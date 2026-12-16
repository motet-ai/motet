/**
 * Motet - Ops Dashboard - Memory fact tags
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-12
 *
 * Description:
 *     Small pieces Manage › Memory shows on every fact and count: a fact's
 *     kind, source and status as tags, count tags by kind or source, and a
 *     date with its full local time on hover. Sources the agent takes as
 *     true (stated, confirmed, admin) are green or blue; a fact it must not
 *     state as true (inferred, from a tool) is amber.
 *
 * Usage:
 *     <SourceTag source={fact.source} />
 *     <CountTags counts={person.kinds} order={FACT_KINDS} label={kindLabel} />
 *     <When value={person.last_at} />
 */
import { Space, Tag, Tooltip, Typography } from "antd";
import { kindLabel, sourceLabel, sourceShort, countEntries } from "../../api/memoryFacts";

const { Text } = Typography;

const SOURCE_COLORS: Record<string, string> = {
  user_stated: "green",
  user_confirmed: "green",
  admin: "blue",
  tool_result: "gold",
  inferred: "orange",
};

export function KindTag({ kind }: { kind: string }) {
  return <Tag>{kindLabel(kind)}</Tag>;
}

export function SourceTag({ source }: { source: string }) {
  return (
    <Tooltip title={sourceLabel(source)}>
      <Tag color={SOURCE_COLORS[source] ?? "default"}>{sourceShort(source)}</Tag>
    </Tooltip>
  );
}

export function StatusTag({ status }: { status: string }) {
  if (status === "current") return <Tag color="success">Current</Tag>;
  if (status === "held") {
    return (
      <Tooltip title="It contradicts a current fact. Agents do not use it until the person confirms or forgets it.">
        <Tag color="warning">Held</Tag>
      </Tooltip>
    );
  }
  return (
    <Tooltip title="A newer fact replaced it. Agents use it only for questions about the past.">
      <Tag>Replaced</Tag>
    </Tooltip>
  );
}

interface CountTagsProps {
  counts: Record<string, number>;
  order: readonly string[];
  kind: "kind" | "source";
}

/** One tag per kind or source with its count, largest first. */
export function CountTags({ counts, order, kind }: CountTagsProps) {
  const entries = countEntries(counts, order);
  if (!entries.length) return <Text type="secondary">—</Text>;
  return (
    <Space size={[0, 4]} wrap>
      {entries.map(([key, n]) => (
        <Tooltip key={key} title={kind === "source" ? sourceLabel(key) : kindLabel(key)}>
          <Tag color={kind === "source" ? SOURCE_COLORS[key] ?? "default" : undefined}>
            {kind === "source" ? sourceShort(key) : kindLabel(key)} {n}
          </Tag>
        </Tooltip>
      ))}
    </Space>
  );
}

/** A date in the viewer's locale, the full local time on hover; a dash when absent. */
export function When({ value }: { value?: string | null }) {
  if (!value) return <Text type="secondary">—</Text>;
  const at = new Date(value);
  if (Number.isNaN(at.getTime())) return <Text>{value}</Text>;
  return (
    <Tooltip title={at.toLocaleString()}>
      <span>{at.toLocaleDateString()}</span>
    </Tooltip>
  );
}
