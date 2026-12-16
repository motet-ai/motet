/**
 * Motet - Ops Dashboard - Entry Tabs
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-27
 *
 * Description:
 *     The shell's pieces for an entry with several pages (./navModel.ts):
 *
 *     - ``EntryTabs``: the tab bar above the page, one tab per page the
 *       reader may open; a tab click keeps the scope. Activity's bar holds
 *       the time range its tabs share, and a tab click keeps it too.
 *     - ``EntryLanding``: an entry's own route (``/activity``) opens its
 *       first tab the reader has; Oversight opens on Approvals when a
 *       request waits, else on Tool policy.
 *     - ``MovedOrMissing``: a route from before the tabs (``/tasks``)
 *       redirects to its tab with its query; any other unknown route says
 *       the page does not exist.
 *
 * Dependencies:
 *     - antd: Tabs, Result
 *     - react-router-dom: location, navigation
 *     - ../api/oversight: the waiting approvals (Oversight's landing)
 *
 * Usage:
 *     <EntryTabs reader={reader} scope={scope} />
 *     <Route path="/activity" element={<EntryLanding entryKey="activity" reader={reader} />} />
 *     <Route path="*" element={<MovedOrMissing />} />
 */
import { Navigate, useLocation, useNavigate } from "react-router-dom";
import { Result, Select, Spin, Tabs } from "antd";
import { ClockCircleOutlined } from "@ant-design/icons";
import { RANGES, rangeParams, type RangeKey } from "../api/activityRange";
import { useActivityRange } from "../hooks/useActivityRange";
import { useQuery } from "@tanstack/react-query";
import { fetchApprovals } from "../api/oversight";
import { withScopeParams } from "../components/scopeRules";
import type { Scope } from "../hooks/useScope";
import { entryKeyOf, movedRoute, tabPathOf, visibleEntry, type ManageReader } from "./navModel";

interface EntryTabsProps {
  reader: ManageReader;
  scope: Scope;
}

/** Activity's shared time range, in its tab bar. */
function RangePicker() {
  const { range, setRange } = useActivityRange();
  return (
    <Select
      aria-label="Time range"
      style={{ width: 170 }}
      suffixIcon={<ClockCircleOutlined />}
      value={range.key}
      options={[
        ...RANGES.map((r) => ({ value: r.key, label: r.label })),
        ...(range.key === "link" ? [{ value: "link", label: "From the link" }] : []),
      ]}
      onChange={(value: RangeKey | "link") => {
        if (value !== "link") setRange(value);
      }}
    />
  );
}

export function EntryTabs({ reader, scope }: EntryTabsProps) {
  const { pathname, search } = useLocation();
  const navigate = useNavigate();
  const key = entryKeyOf(pathname);
  const entry = key ? visibleEntry(reader, key) : undefined;
  const active = tabPathOf(pathname);
  if (!entry || !active || (entry.pages.length < 2 && key !== "activity")) return null;
  const activity = key === "activity";
  return (
    <Tabs
      className="entry-tabs"
      activeKey={active}
      onChange={(path) => {
        const query = withScopeParams(activity ? rangeParams(search) : "", scope);
        navigate({ pathname: path, search: query ? `?${query}` : "" });
      }}
      items={entry.pages.map((page) => ({ key: page.path, label: page.label }))}
      tabBarExtraContent={activity ? <RangePicker /> : undefined}
      style={{ marginBottom: 4 }}
    />
  );
}

interface EntryLandingProps {
  entryKey: string;
  reader: ManageReader;
}

function KeepQuery({ to }: { to: string }) {
  const { search } = useLocation();
  return <Navigate to={{ pathname: to, search }} replace />;
}

export function EntryLanding({ entryKey, reader }: EntryLandingProps) {
  const entry = visibleEntry(reader, entryKey);
  if (!entry) return <Result status="404" title="Not part of your access" />;
  return <KeepQuery to={entry.pages[0].path} />;
}

/** Oversight opens on Approvals when a request waits, else on Tool policy (when the reader has it). */
export function OversightLanding({ reader }: { reader: ManageReader }) {
  const entry = visibleEntry(reader, "oversight");
  const paths = entry?.pages.map((page) => page.path) ?? [];
  const waiting = useQuery({
    queryKey: ["approvals", "list", "pending"],
    queryFn: () => fetchApprovals("pending"),
    enabled: paths.length > 1,
  });
  if (!entry) return <Result status="404" title="Not part of your access" />;
  if (paths.length > 1 && waiting.isLoading) return <Spin style={{ display: "block", padding: 80 }} />;
  const anyWaiting = (waiting.data?.approvals.length ?? 0) > 0;
  const to = anyWaiting || !paths.includes("/oversight/tool-policy") ? paths[0] : "/oversight/tool-policy";
  return <KeepQuery to={to} />;
}

export function MovedOrMissing() {
  const { pathname, search } = useLocation();
  const moved = movedRoute(pathname, search);
  if (moved) return <Navigate to={moved} replace />;
  return <Result status="404" title="No such page" subTitle={`Manage has no page at ${pathname}.`} />;
}
