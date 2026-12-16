#!/usr/bin/env node
/**
 * Motet SDK - Install a Node bundle's packages with its dev dependencies, for its tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-08
 *
 * Description:
 *     The build step of test-node.Dockerfile, which `motet bundle test`
 *     and `motet bundle check` (its tsc step) run a `runtime: node26`
 *     bundle's tests and type check in. From the bundle's package.json and
 *     package-lock.json: `@motet/sdk` leaves both files (with a linked SDK's
 *     own entries), `npm ci --include=dev --ignore-scripts` installs the
 *     rest of the lockfile, dev dependencies included, into --prefix, and
 *     the release's SDK frozen into the bundle's image is copied in as
 *     node_modules/@motet/sdk. So the tests import the SDK the bundle runs
 *     on, and the bundle's test runner and TypeScript come from its own
 *     lockfile.
 *
 * Usage:
 *     node install_bundle_node_dev.mjs --work /work --prefix /bundle --sdk /opt/motet/sdk-typescript
 *
 * Notes:
 *     - --prefix is the folder above the bundle's (/bundle for files at
 *       /bundle/<id>), so Node finds the packages by walking up from the
 *       bundle's files, and npm puts their bin folder on the PATH.
 *     - No install script runs, dev dependencies' included; a dev tool that
 *       needs one (a native build) does not work here.
 *     - A failure prints `BUNDLE_BUILD_FAILED <reason>` and exits 1.
 */
import { execFileSync } from "node:child_process";
import { cpSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

const SDK = "@motet/sdk";
const SDK_PATH = `node_modules/${SDK}`;

function fail(message) {
  process.stderr.write(`BUNDLE_BUILD_FAILED ${message}\n`);
  process.exit(1);
}

function option(name) {
  const at = process.argv.indexOf(`--${name}`);
  if (at < 0 || !process.argv[at + 1]) fail(`--${name} is required`);
  return process.argv[at + 1];
}

function readJson(path, what) {
  try {
    return JSON.parse(readFileSync(path, "utf8"));
  } catch (e) {
    fail(`${what} is not JSON: ${e.message}`);
  }
}

/** The lockfile without the SDK: its entry, and every linked SDK's own entries (a `file:` SDK's folder, by
 * the link's target or by the name an entry outside node_modules carries, with what lies under it). */
function withoutSdk(lock) {
  const packages = { ...(lock.packages || {}) };
  const entry = packages[SDK_PATH];
  delete packages[SDK_PATH];
  const targets = Object.keys(packages).filter((key) => key && !key.startsWith("node_modules/")
    && ((entry && entry.link && key === entry.resolved) || packages[key].name === SDK));
  for (const target of targets) {
    for (const key of Object.keys(packages)) {
      if (key === target || key.startsWith(`${target}/`)) delete packages[key];
    }
  }
  const root = { ...(packages[""] || {}) };
  for (const field of ["dependencies", "devDependencies", "optionalDependencies", "peerDependencies"]) {
    if (root[field] && SDK in root[field]) {
      root[field] = { ...root[field] };
      delete root[field][SDK];
    }
  }
  packages[""] = root;
  return { ...lock, packages };
}

function main() {
  const work = option("work");
  const prefix = option("prefix");
  const sdkDir = option("sdk");
  const manifest = readJson(join(work, "package.json"), "package.json");
  const lock = readJson(join(work, "package-lock.json"), "package-lock.json");
  const own = { ...manifest };
  for (const field of ["dependencies", "devDependencies"]) {
    if (own[field] && SDK in own[field]) {
      own[field] = { ...own[field] };
      delete own[field][SDK];
    }
  }
  delete own.scripts;
  mkdirSync(prefix, { recursive: true });
  writeFileSync(join(prefix, "package.json"), JSON.stringify(own, null, 2) + "\n");
  writeFileSync(join(prefix, "package-lock.json"), JSON.stringify(withoutSdk(lock), null, 2) + "\n");
  try {
    execFileSync("npm", ["ci", "--include=dev", "--ignore-scripts", "--no-audit", "--no-fund"],
      { cwd: prefix, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], maxBuffer: 64 << 20 });
  } catch (e) {
    fail(`npm ci failed (${e.status}):\n${String(e.stderr || e.stdout || e.message).slice(-6000)}`);
  }
  cpSync(sdkDir, join(prefix, SDK_PATH), { recursive: true });
}

main();
