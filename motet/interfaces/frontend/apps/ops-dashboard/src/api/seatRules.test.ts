/**
 * Motet - Ops Dashboard - Seat host and snapshot rules tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-11
 *
 * Description:
 *     The host problems Seats' banner names, a host's and the fleet's
 *     utilization, and the size and duration formats.
 *     Run: npx tsx --test src/api/seatRules.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { fleetUtilization, fmtGiB, fmtSeconds, goldensByClass, hostProblemLine, hostProblems, hostUtilization } from "./seatRules";

const host = (host_id: string, state: string, worker?: string) => ({ host_id, state, stamp: worker ? { rootfs: { worker } } : undefined });

test("a lost host and a stamp split are named; a lost host's stamp does not count", () => {
  assert.deepEqual(hostProblems([host("a", "active", "s1"), host("b", "lost", "s2")]), { lost: ["b"], stampsDiffer: false });
  assert.deepEqual(hostProblems([host("a", "active", "s1"), host("b", "draining", "s2")]), { lost: [], stampsDiffer: true });
  assert.deepEqual(hostProblems([host("a", "active"), host("b", "active", "s1")]), { lost: [], stampsDiffer: false });
});

test("the banner says each problem once, or nothing", () => {
  assert.equal(hostProblemLine({ lost: [], stampsDiffer: false }), null);
  assert.equal(hostProblemLine({ lost: ["b"], stampsDiffer: false }), "b is lost");
  assert.equal(hostProblemLine({ lost: ["b", "c"], stampsDiffer: true }), "b, c are lost; hosts are on different bake stamps");
  assert.equal(hostProblemLine({ lost: [], stampsDiffer: true }), "Hosts are on different bake stamps");
});

test("sizes and durations read short", () => {
  assert.equal(fmtGiB(3 * 2 ** 30), "3.0 GiB");
  assert.equal(fmtGiB(undefined), "0.0 GiB");
  assert.equal(fmtSeconds(45), "45s");
  assert.equal(fmtSeconds(600), "10m");
  assert.equal(fmtSeconds(7200), "2.0h");
  assert.equal(fmtSeconds(null), "—");
});

test("goldens group by kind and class across hosts, with the hosts still to recut them", () => {
  const g = (kind: string, size_class: string, stale = false) => ({ snapshot_id: `${kind}.${size_class}`, kind, size_class, stale });
  const rows = goldensByClass([
    { host_id: "h1", observation: { goldens: [g("bundle", "medium"), g("bundle", "large", true)] } },
    { host_id: "h2", observation: { goldens: [g("bundle", "large")] } },
    { host_id: "h3", observation: null },
  ]);
  assert.deepEqual(rows, [
    { kind: "bundle", size_class: "large", hosts: ["h1", "h2"], stale_hosts: ["h1"] },
    { kind: "bundle", size_class: "medium", hosts: ["h1"], stale_hosts: [] },
  ]);
});

const admission = (committed_mib: number, resident_mib: number, extra: Record<string, unknown> = {}) => ({
  seats: 4, by_class: { small: 3, large: 1 }, committed_mib, resident_mib, host_mib: 128_000, caps: { committed_ratio: 2.5, resident_ratio: null }, ...extra,
});

test("a host's utilization is committed memory against its limit and resident memory against its RAM", () => {
  const u = hostUtilization(admission(80_000, 16_000));
  assert.equal(u?.committed_cap_mib, 320_000);
  assert.equal(u?.committed_percent, 25);
  assert.equal(u?.headroom_mib, 240_000);
  assert.equal(u?.resident_percent, 12.5);
  assert.deepEqual(u?.by_class, { small: 3, large: 1 });
});

test("memory held is measured against the resident limit when the host has one", () => {
  const u = hostUtilization(admission(80_000, 16_000, { caps: { committed_ratio: 2.5, resident_ratio: 0.5 } }));
  assert.equal(u?.resident_cap_mib, 64_000);
  assert.equal(u?.resident_percent, 25);
  assert.equal(hostUtilization(admission(80_000, 16_000))?.resident_cap_mib, null);
  const row = (a: Record<string, unknown>) => ({ state: "active", observation: { admission: a } });
  const capped = admission(0, 16_000, { caps: { resident_ratio: 0.5 } });
  assert.equal(fleetUtilization([row(capped), row(capped)])?.resident_percent, 25);
  const mixed = fleetUtilization([row(capped), row(admission(0, 16_000))]);
  assert.equal(mixed?.resident_cap_mib, null);
  assert.equal(mixed?.resident_percent, 12.5);
});

test("a host with no committed limit has no percent or headroom; one that reported no memory has no utilization", () => {
  const u = hostUtilization(admission(80_000, 16_000, { caps: { committed_ratio: null } }));
  assert.equal(u?.committed_cap_mib, null);
  assert.equal(u?.committed_percent, null);
  assert.equal(u?.headroom_mib, null);
  assert.equal(hostUtilization({ seats: 0, committed_mib: 0 }), null);
  assert.equal(hostUtilization(null), null);
});

test("the fleet sums the active hosts that reported, and has a limit only when every one has", () => {
  const row = (state: string, a: Record<string, unknown> | null) => ({ state, observation: a ? { admission: a } : null });
  const fleet = fleetUtilization([row("active", admission(80_000, 16_000)), row("active", admission(240_000, 48_000)), row("lost", admission(999_000, 1)), row("active", null)]);
  assert.equal(fleet?.hosts, 2);
  assert.equal(fleet?.seats, 8);
  assert.equal(fleet?.committed_mib, 320_000);
  assert.equal(fleet?.committed_percent, 50);
  assert.equal(fleet?.headroom_mib, 320_000);
  assert.equal(fleet?.resident_percent, 25);
  assert.deepEqual(fleet?.by_class, { small: 6, large: 2 });
  const mixed = fleetUtilization([row("active", admission(80_000, 16_000)), row("active", admission(1, 1, { caps: {} }))]);
  assert.equal(mixed?.committed_cap_mib, null);
  assert.equal(fleetUtilization([row("draining", admission(1, 1))]), null);
});
