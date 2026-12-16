// Motet Frontend - type-check and test every package, app and example.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
//
// Run from the workspace root after `npm ci`: `npm run check`. CI's frontend
// job and the merge gate run exactly that. For each folder under packages/,
// apps/ and examples/ that has a tsconfig.json it runs `tsc --noEmit` on it,
// and for each with a `test` script it runs the tests (`npm test` in that
// workspace, Node's test runner through the pinned tsx). It fails when a
// folder has test files and no test script, or when a test script names its
// files and leaves one out, since that test would never run. Exit 0 only when
// every step passes; the last lines list what failed.

import { spawnSync } from "node:child_process";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";

const root = process.cwd();
const tsc = createRequire(path.join(root, "package.json")).resolve("typescript/bin/tsc");
// The pinned tsx (the root's devDependencies) is first on PATH, so `npx --yes tsx` never downloads.
const env = { ...process.env, PATH: `${path.join(root, "node_modules", ".bin")}${path.delimiter}${process.env.PATH ?? ""}` };
const TEST_FILE = /\.test\.tsx?$/;

function folders() {
  const found = [];
  for (const group of ["packages", "apps", "examples"]) {
    const dir = path.join(root, group);
    if (!existsSync(dir)) continue;
    for (const name of readdirSync(dir).sort()) {
      const folder = path.join(dir, name);
      if (statSync(folder).isDirectory() && existsSync(path.join(folder, "package.json"))) found.push(`${group}/${name}`);
    }
  }
  return found;
}

function testFiles(dir, prefix = "") {
  const out = [];
  if (!existsSync(dir)) return out;
  for (const name of readdirSync(dir).sort()) {
    if (name === "node_modules" || name === "dist" || name === "build") continue;
    const full = path.join(dir, name);
    const rel = prefix ? `${prefix}/${name}` : name;
    if (statSync(full).isDirectory()) out.push(...testFiles(full, rel));
    else if (TEST_FILE.test(name)) out.push(rel);
  }
  return out;
}

/** Test files a script that names its files leaves out; none for a script that uses a glob. */
export function unlistedTests(script, files) {
  if (/[*?{]/.test(script)) return [];
  const named = new Set(script.split(/\s+/).map((word) => word.replace(/^["']|["']$/g, "")));
  return files.filter((file) => !named.has(file));
}

function run(label, command, args, cwd) {
  const started = Date.now();
  const result = spawnSync(command, args, { cwd, env, encoding: "utf8" });
  const seconds = ((Date.now() - started) / 1000).toFixed(1);
  const output = `${result.stdout ?? ""}${result.stderr ?? ""}`;
  const ok = result.status === 0;
  const counts = output.match(/^ℹ (tests|pass|fail) \d+$/gm)?.map((line) => line.slice(2)).join(", ");
  console.log(`${ok ? "ok  " : "FAIL"} ${label} (${seconds}s)${counts ? `: ${counts}` : ""}`);
  if (!ok) console.log(output.trimEnd().split("\n").slice(-60).join("\n"));
  return ok;
}

function main() {
  const failed = [];
  const workspaces = JSON.parse(readFileSync(path.join(root, "package.json"), "utf8")).workspaces ?? [];
  for (const folder of folders()) {
    const dir = path.join(root, folder);
    const manifest = JSON.parse(readFileSync(path.join(dir, "package.json"), "utf8"));
    if (existsSync(path.join(dir, "tsconfig.json"))) {
      if (!run(`tsc ${folder}`, process.execPath, [tsc, "--noEmit", "-p", path.join(dir, "tsconfig.json")], root)) {
        failed.push(`tsc ${folder}`);
      }
    }
    const files = testFiles(path.join(dir, "src"), "src");
    const script = manifest.scripts?.test;
    if (!script) {
      if (files.length) {
        console.log(`FAIL tests ${folder}: ${files.length} test files and no test script`);
        failed.push(`tests ${folder}`);
      }
      continue;
    }
    const missing = unlistedTests(script, files);
    if (missing.length) {
      console.log(`FAIL tests ${folder}: its test script leaves out ${missing.join(", ")}`);
      failed.push(`test list ${folder}`);
    }
    const inWorkspace = workspaces.some((pattern) => pattern === `${folder.split("/")[0]}/*` || pattern === folder);
    const args = inWorkspace ? ["test", `--workspace=${folder}`] : ["test"];
    if (!run(`tests ${folder}`, "npm", args, inWorkspace ? root : dir)) failed.push(`tests ${folder}`);
  }
  if (failed.length) {
    console.log(`\nfrontend check failed: ${failed.join("; ")}`);
    process.exit(1);
  }
  console.log("\nfrontend check passed");
}

if (import.meta.url === `file://${process.argv[1]}`) main();
