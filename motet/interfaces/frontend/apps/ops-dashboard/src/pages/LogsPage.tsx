/**
 * Motet - Ops Dashboard - Logs Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Last Modified: 2026-10-27
 * Notes: Activity › Logs, over the time range Activity's tabs share
 *        (at most its last 7 days; the last hour when none is picked). Seat logs (GET /api/v1/logs), oldest first: a hosted bundle's own
 *        output, MCP server output, workspace command output and the
 *        seats' lifecycle. One tenant at a time (the scope's tenant, or
 *        the caller's own). What a caller sees is decided by the API: a
 *        user their own commands' lines; an admin the metadata lines and
 *        their own commands' output, other people's output only inside a
 *        case or with a reason for one command (the page says how many
 *        lines were held back and, with one command filtered, takes the
 *        reason); a platform admin any tenant's and the operator channel
 *        (Motet's own console lines), whose choice shows to the platform
 *        role only. The audit page links here with commandId, since and
 *        until in the URL. "Live" on the tenant channel asks the seats'
 *        hosts every 2 s (GET /api/v1/logs/live, cursor last_t) and appends
 *        new lines below the window read from the store; on the operator
 *        channel it refetches the store every 10 s. Lines say where they
 *        came from in the organization's words (``api/vocabulary.ts``:
 *        Agents, MCP server, Bundle; error output; blocked network
 *        requests), the seat and host in a tooltip; the seat filter shows
 *        to the platform role only.
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Alert, Button, Card, Input, Select, Space, Switch, Table, Tag, Tooltip, Typography } from "antd";
import { FileTextOutlined } from "@ant-design/icons";
import { useInfiniteQuery } from "@tanstack/react-query";
import { getAuthHeaders } from "../api/http";
import { reasonOffered, reasonProblem, withheldNote } from "../api/logRules";
import { scopedUrl } from "../api/scope";
import { logsBounds } from "../api/activityRange";
import { useActivityRange } from "../hooks/useActivityRange";
import type { Authority } from "@motet/ui-common";
import { LOG_ROLES, LOG_SOURCES, roleWord, sourceWord, streamWord } from "../api/vocabulary";
import type { Scope } from "../hooks/useScope";

const { Title, Text } = Typography;

interface LogsPageProps {
  scope: Scope;
  authority: Authority;
}

interface SeatLogLine {
  t: number;
  time: string;
  seat?: string | null;
  role?: string | null;
  host?: string | null;
  source: string;
  stream: string;
  line: string;
  command_id?: string | null;
  event?: string | null;
}

interface SeatLogPage {
  tenant_id: string;
  channel: string;
  since: string;
  until: string;
  lines: SeatLogLine[];
  count: number;
  next_cursor?: string | null;
  truncated: boolean;
  /** Content lines of other people's commands held back (they need a case, or a reason for one command). */
  withheld?: number;
  withheld_why?: string | null;
}

interface SeatLogLivePage {
  tenant_id: string;
  lines: SeatLogLine[];
  last_t: number;
  skipped: number;
  seats: number;
  unreachable_hosts: string[];
  withheld?: number;
  withheld_why?: string | null;
}

interface Filters {
  seat_id?: string;
  role?: string;
  source?: string;
  command_id?: string;
  channel: string;
  /** An admin's reason to read the one command's content lines (recorded in Audit). */
  reason?: string;
}

const LIVE_POLL_MS = 2000;
const LIVE_OVERLAP_SECONDS = 120;
const LIVE_MAX_LINES = 5000;
const SOURCE_COLORS: Record<string, string> = {
  bundle: "geekblue",
  mcp: "purple",
  workspace: "cyan",
  egress: "volcano",
  runtime: "default",
  host: "gold",
  platform: "green",
};

async function errorDetail(response: Response): Promise<string> {
  let detail = `${response.status} ${response.statusText}`;
  try {
    const body = await response.json();
    if (body?.detail) detail = String(body.detail);
  } catch {
    /* keep the status line */
  }
  return detail;
}

function lineKey(line: SeatLogLine): string {
  return `${line.t}|${line.seat ?? ""}|${line.line}`;
}

async function fetchLive(scope: Scope, filters: Filters, after: number): Promise<SeatLogLivePage> {
  const response = await fetch(
    scopedUrl("/api/v1/logs/live", scope, {
      after,
      seat_id: filters.seat_id,
      role: filters.role,
      source: filters.source,
      command_id: filters.command_id,
      reason: filters.command_id ? filters.reason : undefined,
      limit: 2000,
    }),
    { headers: getAuthHeaders() },
  );
  if (!response.ok) throw new Error(await errorDetail(response));
  return response.json();
}

async function fetchPage(
  scope: Scope,
  filters: Filters,
  bounds: { since: string; until?: string },
  cursor?: string,
): Promise<SeatLogPage> {
  const { since, until } = bounds;
  const response = await fetch(
    scopedUrl("/api/v1/logs", scope, {
      since,
      until,
      seat_id: filters.seat_id,
      role: filters.role,
      source: filters.source,
      command_id: filters.command_id,
      reason: filters.command_id ? filters.reason : undefined,
      channel: filters.channel,
      limit: 500,
      cursor,
    }),
    { headers: getAuthHeaders() },
  );
  if (!response.ok) throw new Error(await errorDetail(response));
  return response.json();
}

export function LogsPage({ scope, authority }: LogsPageProps) {
  const [params] = useSearchParams();
  const { range, rangeId, resolve } = useActivityRange();
  const clamped = logsBounds(range, Date.now()).clamped;
  const initial: Filters = {
    command_id: params.get("commandId") || undefined,
    seat_id: params.get("seatId") || undefined,
    channel: "tenant",
  };
  const [draft, setDraft] = useState<Filters>(initial);
  const [filters, setFilters] = useState<Filters>(initial);
  const [live, setLive] = useState(false);
  const [liveLines, setLiveLines] = useState<SeatLogLine[]>([]);
  const [liveNote, setLiveNote] = useState<string | null>(null);
  const [liveWithheld, setLiveWithheld] = useState<{ count: number; why: string | null }>({ count: 0, why: null });
  const [reasonDraft, setReasonDraft] = useState("");
  const liveTail = live && filters.channel === "tenant";

  const query = useInfiniteQuery({
    queryKey: ["seat-logs", scope.tenantId, filters, rangeId],
    queryFn: ({ pageParam }) => fetchPage(scope, filters, logsBounds(resolve(), Date.now()), pageParam),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    refetchInterval: live && !liveTail ? 10000 : false,
  });
  const storeLines = useMemo(() => query.data?.pages.flatMap((page) => page.lines) ?? [], [query.data]);
  const storeKeys = useRef<Set<string>>(new Set());
  storeKeys.current = useMemo(() => new Set(storeLines.map(lineKey)), [storeLines]);

  const scopeKey = JSON.stringify(scope);

  // The live tail: new lines from the seats' hosts, appended below the store's window.
  useEffect(() => {
    setLiveLines([]);
    setLiveNote(null);
    setLiveWithheld({ count: 0, why: null });
    if (!liveTail) return undefined;
    let stopped = false;
    let after = Date.now() / 1000 - LIVE_OVERLAP_SECONDS;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      try {
        const page = await fetchLive(scope, filters, after);
        if (stopped) return;
        after = page.last_t || after;
        const fresh = page.lines.filter((line) => !storeKeys.current.has(lineKey(line)));
        if (page.withheld)
          setLiveWithheld((prev) => ({ count: prev.count + (page.withheld ?? 0), why: prev.why ?? page.withheld_why ?? null }));
        if (fresh.length) setLiveLines((prev) => [...prev, ...fresh].slice(-LIVE_MAX_LINES));
        const notes = [];
        if (page.skipped) notes.push(`${page.skipped} lines came faster than the tail reads and were left out`);
        if (page.unreachable_hosts.length)
          notes.push(`host ${page.unreachable_hosts.join(", ")} did not answer; its lines reach the store within a minute`);
        setLiveNote(notes.length ? notes.join(". ") : null);
      } catch (error) {
        if (!stopped) setLiveNote((error as Error).message);
      }
      if (!stopped) timer = setTimeout(poll, LIVE_POLL_MS);
    };
    poll();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
    };
  }, [liveTail, scopeKey, filters]);

  const lines = useMemo(() => [...storeLines, ...liveLines], [storeLines, liveLines]);
  const first = query.data?.pages[0];
  const truncated = query.data?.pages.some((page) => page.truncated);
  const withheld = (query.data?.pages.reduce((sum, page) => sum + (page.withheld ?? 0), 0) ?? 0) + liveWithheld.count;
  const withheldWhy = query.data?.pages.find((page) => page.withheld_why)?.withheld_why ?? liveWithheld.why;
  const note = withheldNote(withheld, withheldWhy, Boolean(filters.command_id));
  const reasonError = reasonDraft ? reasonProblem(reasonDraft) : null;

  const columns = [
    {
      title: "Time",
      dataIndex: "time",
      key: "time",
      width: 110,
      render: (value: string) => (
        <Tooltip title={value}>
          <Text code style={{ fontSize: 11 }}>{new Date(value).toLocaleTimeString()}</Text>
        </Tooltip>
      ),
    },
    {
      // What ran, in the organization's words; the seat and host behind it in the tooltip.
      title: "Where",
      key: "seat",
      width: 150,
      ellipsis: true,
      render: (_: unknown, record: SeatLogLine) => (
        <Tooltip title={`seat ${record.seat ?? "-"} on ${record.host ?? "-"}`}>
          <Text style={{ fontSize: 12 }}>{roleWord(record.role)}</Text>
        </Tooltip>
      ),
    },
    {
      title: "Source",
      key: "source",
      width: 150,
      render: (_: unknown, record: SeatLogLine) => (
        <Space size={2}>
          <Tag color={SOURCE_COLORS[record.source] ?? "default"}>{sourceWord(record.source)}</Tag>
          {streamWord(record.stream) ? <Tag color="red">{streamWord(record.stream)}</Tag> : null}
        </Space>
      ),
    },
    {
      title: "Line",
      dataIndex: "line",
      key: "line",
      render: (value: string, record: SeatLogLine) => (
        <Text
          style={{
            fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
            fontSize: 12,
            whiteSpace: "pre-wrap",
            wordBreak: "break-word",
          }}
          type={record.stream === "lifecycle" ? "secondary" : undefined}
        >
          {value}
          {record.command_id ? (
            <Tooltip title={`command ${record.command_id}`}>
              <Text type="secondary" style={{ fontSize: 10, marginLeft: 8 }}>
                {record.command_id.slice(0, 8)}
              </Text>
            </Tooltip>
          ) : null}
        </Text>
      ),
    },
  ];

  return (
    <div>
      <Title level={3}>
        <FileTextOutlined /> Logs
      </Title>
      <Text type="secondary">
        What ran for the organization printed: a hosted bundle's own output, MCP server output, workspace commands, when
        each started and stopped, and blocked network requests. What a bundle, MCP server or workspace printed is the content
        of the person whose command it was: others read it inside a case, or with a reason for one command. Lines reach the store within about a minute and are kept for
        the organization's retention (14 days by default); Live follows new lines a few seconds behind.
      </Text>
      <Card style={{ marginTop: 16 }}>
        <Space wrap>
          {clamped ? (
            <Text type="secondary">Logs read the last 7 days of the range</Text>
          ) : null}
          {authority.platformAdmin ? (
            <Input
              placeholder="Seat"
              allowClear
              style={{ width: 180 }}
              value={draft.seat_id}
              onChange={(e) => setDraft({ ...draft, seat_id: e.target.value || undefined })}
            />
          ) : null}
          <Select
            placeholder="Where"
            allowClear
            style={{ width: 140 }}
            value={draft.role}
            options={LOG_ROLES.map((r) => ({ value: r, label: roleWord(r) }))}
            onChange={(value) => setDraft({ ...draft, role: value || undefined })}
          />
          <Select
            placeholder="Source"
            allowClear
            style={{ width: 130 }}
            value={draft.source}
            options={LOG_SOURCES.map((s) => ({ value: s, label: sourceWord(s) }))}
            onChange={(value) => setDraft({ ...draft, source: value || undefined })}
          />
          <Input
            placeholder="Command id"
            allowClear
            style={{ width: 220 }}
            value={draft.command_id}
            onChange={(e) => setDraft({ ...draft, command_id: e.target.value || undefined, reason: undefined })}
          />
          {authority.platformAdmin ? (
            <Select
              style={{ width: 170 }}
              value={draft.channel}
              options={[
                { value: "tenant", label: "Organization channel" },
                { value: "operator", label: "Operator (consoles)" },
              ]}
              onChange={(value) => setDraft({ ...draft, channel: value })}
            />
          ) : null}
          <Button type="primary" onClick={() => setFilters(draft)}>
            Apply
          </Button>
          <Space size={4}>
            <Switch size="small" checked={live} onChange={setLive} />
            <Tooltip
              title={
                draft.channel === "tenant"
                  ? "Follow new lines a few seconds behind"
                  : "Refetch the store every 10 s (the operator channel has no live tail)"
              }
            >
              <Text type="secondary">Live</Text>
            </Tooltip>
          </Space>
        </Space>
        {first ? (
          <div style={{ marginTop: 8 }}>
            <Text type="secondary">
              {first.tenant_id} · {new Date(first.since).toLocaleString()} to {new Date(first.until).toLocaleString()}
            </Text>
          </div>
        ) : null}
      </Card>
      {query.isError ? (
        <Alert style={{ marginTop: 16 }} type="error" showIcon message={(query.error as Error).message} />
      ) : null}
      {liveTail && liveNote ? (
        <Alert style={{ marginTop: 16 }} type="warning" showIcon message={liveNote} />
      ) : null}
      {note ? (
        <Alert
          style={{ marginTop: 16 }}
          type="info"
          showIcon
          message={note}
          description={
            reasonOffered(withheld, withheldWhy, filters.command_id) ? (
              <Space wrap>
                <Input
                  style={{ width: 360 }}
                  placeholder="Why you need this command's lines (5 to 500 characters)"
                  value={reasonDraft}
                  status={reasonError ? "error" : undefined}
                  onChange={(e) => setReasonDraft(e.target.value)}
                  aria-label="Reason to read this command's lines"
                />
                <Button
                  disabled={!reasonDraft || Boolean(reasonError)}
                  onClick={() => setFilters({ ...filters, reason: reasonDraft.trim() })}
                >
                  Read with this reason
                </Button>
                {reasonError ? <Text type="danger">{reasonError}</Text> : null}
              </Space>
            ) : undefined
          }
        />
      ) : null}
      {truncated ? (
        <Alert
          style={{ marginTop: 16 }}
          type="warning"
          showIcon
          message="This window held more log chunks than one read scans; narrow it by time, or by where it ran, to see them all."
        />
      ) : null}
      <Card style={{ marginTop: 16 }}>
        <Table
          rowKey={(record: SeatLogLine, index?: number) => `${record.t}:${record.seat}:${index}`}
          columns={columns}
          dataSource={lines}
          loading={query.isLoading}
          pagination={false}
          size="small"
          locale={{ emptyText: "No lines in this window" }}
        />
        <div style={{ marginTop: 12, textAlign: "center" }}>
          {query.hasNextPage ? (
            <Button onClick={() => query.fetchNextPage()} loading={query.isFetchingNextPage}>
              Load more
            </Button>
          ) : liveTail ? (
            <Text type="secondary">{lines.length} lines, following</Text>
          ) : lines.length ? (
            <Text type="secondary">{lines.length} lines, end of this window</Text>
          ) : null}
        </div>
      </Card>
    </div>
  );
}
