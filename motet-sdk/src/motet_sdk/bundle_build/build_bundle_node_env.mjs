#!/usr/bin/env node
/**
 * Motet SDK - Build a Node bundle's packages from its lockfile
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-08
 *
 * Description:
 *     The build step of bundle-node.Dockerfile (a `runtime: node26` bundle's
 *     image on bundle-base-node). From the bundle's package.json and
 *     package-lock.json (lockfileVersion 3), with no install script running:
 *
 *     1. The bundle's `@motet/sdk` dependency is checked against this
 *        release's SDK (the packed package at --sdk): a version range it
 *        does not satisfy fails the build. A `file:` or `link:` spec (a
 *        checkout's SDK) is not a version and is not checked.
 *     2. `@motet/sdk` leaves both files (with a linked SDK's own entries),
 *        and `npm ci --omit=dev --ignore-scripts` installs exactly the rest
 *        of the lockfile into --prefix, each package checked against its
 *        integrity hash. A package that needs an install script fails the
 *        build: none ever runs, so it would not work.
 *     3. The release's SDK is copied in as node_modules/@motet/sdk, and its
 *        `./host` export must be dist/host.js. Its peer, zod, must be one of
 *        the bundle's own dependencies.
 *     4. `npm sbom` (CycloneDX, read from the lockfile without dev
 *        dependencies) and summary.json: the installed packages
 *        (`name==version`, the SDK included), the SDK's version and the
 *        version the bundle asked for, the sha256 of the bundle's two files
 *        as given, the SBOM's sha256.
 *
 *     The SDK is frozen into the image: a later release never swaps it
 *     under a version already built.
 *
 * Usage:
 *     node build_bundle_node_env.mjs --work /work --prefix /opt/bundle --meta /opt/bundle.meta \
 *         --sdk /opt/motet/sdk-typescript
 *
 * Notes:
 *     - A failure prints `BUNDLE_BUILD_FAILED <reason>` (what the platform
 *       and `motet bundle check` report) and exits 1.
 *     - No dependencies beyond Node and the npm it ships; npm's own semver
 *       reads the version range.
 *     - The platform audits summary.json's packages with OSV (npm) after the
 *       build; nothing is audited here.
 */
import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { dirname, join, posix } from "node:path";

const SDK = "@motet/sdk";
const SDK_PATH = `node_modules/${SDK}`;
const PEER = "zod";
const HOST_EXPORT = "./dist/host.js";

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

function npm(args, cwd) {
  try {
    return execFileSync("npm", args, { cwd, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], maxBuffer: 64 << 20 });
  } catch (e) {
    fail(`npm ${args[0]} failed (${e.status}):\n${String(e.stderr || e.stdout || e.message).slice(-6000)}`);
  }
}

/** npm's own semver, from the npm beside this Node. */
function semver() {
  const npmRoot = join(dirname(dirname(process.execPath)), "lib", "node_modules", "npm");
  return createRequire(join(npmRoot, "package.json"))("semver");
}

/** Whether a dependency spec is a version range (not a path, a link, a URL or a git ref). */
function isRange(spec) {
  return !/^(file:|link:|git\+|git:|github:|https?:|npm:|workspace:)/.test(spec) && !spec.includes("/");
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

/** The installed packages, from the lockfile entries npm ci put on disk. */
function installedPackages(lock, prefix) {
  const out = [];
  for (const [path, entry] of Object.entries(lock.packages || {})) {
    if (!path || entry.link || entry.dev || !existsSync(join(prefix, path))) continue;
    const name = entry.name || path.slice(path.lastIndexOf("node_modules/") + "node_modules/".length);
    if (entry.version) out.push(`${name}==${entry.version}`);
  }
  return [...new Set(out)].sort();
}

function main() {
  const work = option("work");
  const prefix = option("prefix");
  const meta = option("meta");
  const sdkDir = option("sdk");

  const packageBytes = readFileSync(join(work, "package.json"));
  const lockBytes = readFileSync(join(work, "package-lock.json"));
  const manifest = readJson(join(work, "package.json"), "package.json");
  const lock = readJson(join(work, "package-lock.json"), "package-lock.json");
  if (lock.lockfileVersion !== 3) {
    fail(`package-lock.json is lockfileVersion ${lock.lockfileVersion ?? "?"}; run npm install with npm 9 or newer for lockfileVersion 3`);
  }

  const sdk = readJson(join(sdkDir, "package.json"), "the release's @motet/sdk package.json");
  const asked = (manifest.dependencies || {})[SDK];
  if (!asked) fail(`package.json has no dependency on ${SDK}; add "${SDK}": "^${sdk.version}"`);
  if (isRange(asked) && !semver().satisfies(sdk.version, asked, { includePrerelease: true })) {
    fail(`package.json asks for ${SDK}@${asked}; this release's SDK is ${sdk.version}. Ask for "^${sdk.version}"`);
  }
  if (!(manifest.dependencies || {})[PEER] || !(lock.packages || {})[`node_modules/${PEER}`]) {
    fail(`${SDK} needs ${PEER} beside it: add "${PEER}": "^4" to package.json's dependencies and lock it`);
  }

  const scripted = Object.entries(lock.packages || {})
    .filter(([path, entry]) => path && !entry.dev && entry.hasInstallScript && path !== SDK_PATH)
    .map(([path]) => path.slice(path.lastIndexOf("node_modules/") + "node_modules/".length));
  if (scripted.length) {
    fail(`these packages need an install script, which a bundle image never runs: ${[...new Set(scripted)].sort().join(", ")}`);
  }

  const ownManifest = { ...manifest, dependencies: { ...manifest.dependencies } };
  delete ownManifest.dependencies[SDK];
  delete ownManifest.scripts;
  mkdirSync(prefix, { recursive: true });
  mkdirSync(meta, { recursive: true });
  writeFileSync(join(prefix, "package.json"), JSON.stringify(ownManifest, null, 2) + "\n");
  writeFileSync(join(prefix, "package-lock.json"), JSON.stringify(withoutSdk(lock), null, 2) + "\n");
  npm(["ci", "--omit=dev", "--ignore-scripts", "--no-audit", "--no-fund"], prefix);
  const installed = JSON.parse(readFileSync(join(prefix, "package-lock.json"), "utf8"));
  // From the lockfile: the dev dependencies npm ci left out would otherwise be "missing" (ESBOMPROBLEMS).
  const sbom = npm(["sbom", "--sbom-format", "cyclonedx", "--omit", "dev", "--package-lock-only"], prefix);

  cpSync(sdkDir, join(prefix, SDK_PATH), { recursive: true });
  const host = (sdk.exports || {})["./host"];
  const hostEntry = typeof host === "string" ? host : host && host.default;
  if (hostEntry !== HOST_EXPORT || !existsSync(join(prefix, SDK_PATH, posix.normalize(HOST_EXPORT)))) {
    fail(`the release's ${SDK} exports ./host as ${JSON.stringify(hostEntry)}, not ${HOST_EXPORT}; it is not a packed SDK`);
  }

  writeFileSync(join(meta, "sbom.cdx.json"), sbom);
  writeFileSync(join(meta, "package-lock.json"), lockBytes);
  const dependencies = Buffer.concat([
    Buffer.from("package.json\0"), packageBytes, Buffer.from("\0package-lock.json\0"), lockBytes,
  ]);
  const summary = {
    runtime: "node",
    registry: "npm",
    node: process.versions.node,
    sdk: { name: SDK, version: sdk.version, asked },
    packages: [...installedPackages(installed, prefix), `${SDK}==${sdk.version}`].sort(),
    dependencies_sha256: createHash("sha256").update(dependencies).digest("hex"),
    sbom_sha256: createHash("sha256").update(sbom).digest("hex"),
    findings: [],
  };
  writeFileSync(join(meta, "summary.json"), JSON.stringify(summary, null, 2) + "\n");
  process.stdout.write(`BUNDLE_BUILD_SUMMARY ${JSON.stringify({ packages: summary.packages, sdk: summary.sdk })}\n`);
}

main();
