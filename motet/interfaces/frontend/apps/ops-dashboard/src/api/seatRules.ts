/**
 * Motet - Ops Dashboard - Seat host and snapshot rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-24
 *
 * Description:
 *     The shapes of GET /api/v1/seats/hosts and
 *     /api/v1/seats/snapshots/summary, and the pure rules Infrastructure's
 *     Seats, Hosts and Snapshots tabs share: which host problems a banner
 *     names, how full a host and the fleet are from each host's admission
 *     report, and the GiB and duration formats.
 *
 * Usage:
 *     const { lost, stampsDiffer } = hostProblems(hosts);
 *     fmtGiB(3 * 2 ** 30)   // "3.0 GiB"
 *     const fleet = fleetUtilization(hosts);   // fleet.committed_percent
 *
 * Notes:
 *     - Run: npx tsx --test src/api/seatRules.test.ts
 */

export interface HostObservation {
  observed_at?: number;
  running_seat_ids?: string[];
  snapshot_count?: number;
  stale_snapshot_count?: number;
  vault_mode?: string | null;
  admission?: Record<string, unknown> | null;
  pushed_snapshot_ids?: string[];
  links?: { routable?: boolean; address?: string; port_base?: number; port_span?: number } | null;
  shelf_sync?: {
    configured?: boolean; queued?: number; busy?: string; done?: number; errors?: Record<string, string>;
    /** Pushes the host has queued for the bucket and not finished; waiting_for_key ones need the platform to send a key. */
    owed?: { count?: number; waiting_for_key?: number; due?: number; at_start?: number };
  } | null;
  /** The goldens on the host: a snapshot of no organization, by kind and size class. */
  goldens?: { snapshot_id: string; kind: string; size_class: string; stale: boolean }[];
}

export interface HostRow {
  host_id: string;
  agent_url: string;
  state: string;
  capacity: Record<string, unknown>;
  stamp?: { rootfs?: Record<string, string>; runtime?: string; overlay?: string; firecracker_version?: string; kernel?: string; cpu_template?: string };
  updated_at?: number;
  silent_since?: number;
  fence?: boolean;
  intended_running: number;
  observation: HostObservation | null;
  observation_age_seconds: number | null;
  observation_fresh: boolean;
  hardware?: { cpu_model?: string; cpus?: number; cores?: number; sockets?: number; memory_mib?: number; shelf_disk_gib?: number; kernel?: string };
}

export interface SnapshotSummary {
  hosts: { host_id: string; count: number; bytes: number; by_role: Record<string, { count: number; bytes: number }> }[];
  tenants: { tenant_id: string; count: number; bytes: number; hosts: string[] }[];
  bucket: { count: number; tenants: number };
}

/** The hosts that are lost, and whether the hosts still answering are on more than one bake stamp. */
export function hostProblems(hosts: Pick<HostRow, "host_id" | "state" | "stamp">[]): { lost: string[]; stampsDiffer: boolean } {
  const stamps = new Set(hosts.filter((h) => h.state !== "lost" && h.stamp?.rootfs?.worker).map((h) => h.stamp?.rootfs?.worker));
  return { lost: hosts.filter((h) => h.state === "lost").map((h) => h.host_id), stampsDiffer: stamps.size > 1 };
}

/** One line naming the host problems, or null when there are none. */
export function hostProblemLine(problems: { lost: string[]; stampsDiffer: boolean }): string | null {
  const lost = problems.lost.length ? `${problems.lost.join(", ")} ${problems.lost.length === 1 ? "is" : "are"} lost` : "";
  if (!problems.stampsDiffer) return lost || null;
  return lost ? `${lost}; hosts are on different bake stamps` : "Hosts are on different bake stamps";
}

export function fmtGiB(bytes: number | null | undefined): string {
  return `${((bytes ?? 0) / 2 ** 30).toFixed(1)} GiB`;
}

export function fmtSeconds(value: number | null | undefined): string {
  if (value == null) return "—";
  if (value < 90) return `${Math.round(value)}s`;
  if (value < 5400) return `${Math.round(value / 60)}m`;
  return `${(value / 3600).toFixed(1)}h`;
}

export interface GoldenClassRow {
  kind: string;
  size_class: string;
  /** The hosts that hold a golden of this kind and class. */
  hosts: string[];
  /** Of those, the hosts whose golden a re-bake has not recut yet. */
  stale_hosts: string[];
}

/** The goldens across hosts by kind and size class, with the hosts that hold each and those still to recut it. */
export function goldensByClass(hosts: Pick<HostRow, "host_id" | "observation">[]): GoldenClassRow[] {
  const rows = new Map<string, GoldenClassRow>();
  for (const host of hosts) {
    for (const golden of host.observation?.goldens ?? []) {
      const key = `${golden.kind}|${golden.size_class}`;
      const row = rows.get(key) ?? { kind: golden.kind, size_class: golden.size_class, hosts: [], stale_hosts: [] };
      if (!row.hosts.includes(host.host_id)) row.hosts.push(host.host_id);
      if (golden.stale && !row.stale_hosts.includes(host.host_id)) row.stale_hosts.push(host.host_id);
      rows.set(key, row);
    }
  }
  return [...rows.values()].sort((a, b) => a.kind.localeCompare(b.kind) || a.size_class.localeCompare(b.size_class));
}

/** How full a host is: the memory its seats may use and the memory they hold, against its limits. */
export interface HostUtilization {
  seats: number;
  by_class: Record<string, number>;
  /** The seats' class memory: what each guest may use. */
  committed_mib: number;
  /** The most the host admits; null when it has no committed limit. */
  committed_cap_mib: number | null;
  committed_percent: number | null;
  /** Committed memory left under the limit; null without one. */
  headroom_mib: number | null;
  /** The host memory the seats hold now. */
  resident_mib: number;
  /** The most the seats may hold before the host refuses a start; null when it has no resident limit. */
  resident_cap_mib: number | null;
  host_mib: number;
  /** Of the resident limit, or of the host's RAM without one. */
  resident_percent: number;
}

const num = (value: unknown): number => {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : 0;
};

const percent = (part: number, whole: number): number => (whole > 0 ? (part / whole) * 100 : 0);

/** A host's utilization from its admission report; null when it has not reported its memory. */
export function hostUtilization(admission: Record<string, unknown> | null | undefined): HostUtilization | null {
  const host_mib = num(admission?.host_mib);
  if (!admission || !host_mib) return null;
  const committed_mib = num(admission.committed_mib);
  const resident_mib = num(admission.resident_mib);
  const ratio = num((admission.caps as Record<string, unknown> | undefined)?.committed_ratio);
  const committed_cap_mib = ratio ? Math.floor(ratio * host_mib) : null;
  const residentRatio = num((admission.caps as Record<string, unknown> | undefined)?.resident_ratio);
  const resident_cap_mib = residentRatio ? Math.floor(residentRatio * host_mib) : null;
  const by_class: Record<string, number> = {};
  for (const [name, count] of Object.entries((admission.by_class ?? {}) as Record<string, unknown>)) by_class[name] = num(count);
  return {
    seats: num(admission.seats),
    by_class,
    committed_mib,
    committed_cap_mib,
    committed_percent: committed_cap_mib == null ? null : percent(committed_mib, committed_cap_mib),
    headroom_mib: committed_cap_mib == null ? null : Math.max(0, committed_cap_mib - committed_mib),
    resident_mib,
    resident_cap_mib,
    host_mib,
    resident_percent: percent(resident_mib, resident_cap_mib ?? host_mib),
  };
}

/** The hosts that take seats (active, with a memory report), summed; null when there is none. */
export function fleetUtilization(hosts: Pick<HostRow, "state" | "observation">[]): (HostUtilization & { hosts: number }) | null {
  const reports = hosts
    .filter((h) => h.state === "active")
    .map((h) => hostUtilization(h.observation?.admission))
    .filter((u): u is HostUtilization => u != null);
  if (!reports.length) return null;
  const sum = (pick: (u: HostUtilization) => number) => reports.reduce((total, u) => total + pick(u), 0);
  const capped = reports.every((u) => u.committed_cap_mib != null);
  const committed_mib = sum((u) => u.committed_mib);
  const committed_cap_mib = capped ? sum((u) => u.committed_cap_mib ?? 0) : null;
  const resident_mib = sum((u) => u.resident_mib);
  const host_mib = sum((u) => u.host_mib);
  const resident_cap_mib = reports.every((u) => u.resident_cap_mib != null) ? sum((u) => u.resident_cap_mib ?? 0) : null;
  const by_class: Record<string, number> = {};
  for (const u of reports) for (const [name, count] of Object.entries(u.by_class)) by_class[name] = (by_class[name] ?? 0) + count;
  return {
    hosts: reports.length,
    seats: sum((u) => u.seats),
    by_class,
    committed_mib,
    committed_cap_mib,
    committed_percent: committed_cap_mib == null ? null : percent(committed_mib, committed_cap_mib),
    headroom_mib: committed_cap_mib == null ? null : Math.max(0, committed_cap_mib - committed_mib),
    resident_mib,
    resident_cap_mib,
    host_mib,
    resident_percent: percent(resident_mib, resident_cap_mib ?? host_mib),
  };
}
