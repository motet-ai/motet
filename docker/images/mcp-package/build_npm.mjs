#!/usr/bin/env node
/**
 * Motet - Build an MCP server's environment from an npm package
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-02
 *
 * Description:
 *     The build step of the `npm` target in this folder's Dockerfile. It turns
 *     `package@version` into /opt/mcp with no install script running:
 *
 *     1. `npm install --package-lock-only` resolves it to a lockfile.
 *     2. `npm ci --omit=dev` installs exactly that lockfile, each package
 *        checked against its integrity hash, install scripts off.
 *     3. The package's `bin` entries, each in node_modules/.bin: the
 *        executables the server's command may name.
 *     4. `npm sbom` (CycloneDX) and summary.json.
 *
 * Usage:
 *     node build_npm.mjs --package @scope/server --version 1.2.3 --prefix /opt/mcp --meta /opt/mcp.meta
 *
 * Notes:
 *     - No dependencies beyond Node and the npm it ships.
 *     - The platform audits summary.json's packages with OSV after the build;
 *       nothing is audited here.
 */
import { createHash } from "node:crypto";
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { join, posix } from "node:path";

const NAME = /^(@[a-z0-9][a-z0-9._~-]*\/)?[a-z0-9][a-z0-9._~-]*$/;
const VERSION = /^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$/;

function fail(message) {
  process.stderr.write(`BUNDLE_BUILD_FAILED ${message}\n`);
  process.exit(1);
}

function run(args, cwd) {
  try {
    return execFileSync("npm", args, { cwd, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], maxBuffer: 64 << 20 });
  } catch (e) {
    fail(`npm ${args[0]} failed (${e.status}):\n${String(e.stderr || e.stdout || e.message).slice(-6000)}`);
  }
}

function option(name) {
  const at = process.argv.indexOf(`--${name}`);
  if (at < 0 || !process.argv[at + 1]) fail(`--${name} is required`);
  return process.argv[at + 1];
}

/** The installed packages, from the lockfile's entries that npm ci put on disk. */
function installedPackages(lock, prefix) {
  const out = [];
  for (const [path, entry] of Object.entries(lock.packages || {})) {
    if (!path || entry.link || !existsSync(join(prefix, path))) continue;
    const name = entry.name || path.slice(path.lastIndexOf("node_modules/") + "node_modules/".length);
    if (entry.version) out.push(`${name}==${entry.version}`);
  }
  return [...new Set(out)].sort();
}

/** The package's executables: its `bin` (one named after the package when it is a string). */
function binNames(manifest, packageName) {
  const bin = manifest.bin;
  if (typeof bin === "string") return [posix.basename(packageName)];
  return bin && typeof bin === "object" ? Object.keys(bin).sort() : [];
}

function main() {
  const packageName = option("package");
  const version = option("version");
  const prefix = option("prefix");
  const meta = option("meta");
  if (!NAME.test(packageName) || !VERSION.test(version)) {
    fail(`${packageName}@${version} is not an npm package name and an exact version`);
  }
  mkdirSync(prefix, { recursive: true });
  mkdirSync(meta, { recursive: true });
  const manifest = { name: "motet-mcp-server", version: "0.0.0", private: true,
                     dependencies: { [packageName]: version } };
  writeFileSync(join(prefix, "package.json"), JSON.stringify(manifest, null, 2));
  run(["install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"], prefix);
  run(["ci", "--omit=dev", "--ignore-scripts", "--no-audit", "--no-fund"], prefix);
  const sbom = run(["sbom", "--sbom-format", "cyclonedx", "--omit", "dev"], prefix);
  writeFileSync(join(meta, "sbom.cdx.json"), sbom);
  const lock = JSON.parse(readFileSync(join(prefix, "package-lock.json"), "utf8"));
  writeFileSync(join(meta, "package-lock.json"), JSON.stringify(lock, null, 2));
  const own = JSON.parse(readFileSync(join(prefix, "node_modules", packageName, "package.json"), "utf8"));
  const binDir = join(prefix, "node_modules", ".bin");
  const summary = {
    registry: "npm", package: packageName, version,
    packages: installedPackages(lock, prefix),
    bins: binNames(own, packageName).filter((b) => existsSync(join(binDir, b))),
    sbom_sha256: createHash("sha256").update(sbom).digest("hex"),
  };
  writeFileSync(join(meta, "summary.json"), JSON.stringify(summary, null, 2));
  process.stdout.write(`MCP_PACKAGE_BUILD_SUMMARY ${JSON.stringify({ packages: summary.packages, bins: summary.bins })}\n`);
}

main();
