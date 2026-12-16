// create-motet-bundle tests: the files it writes and its arguments.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.

import assert from "node:assert/strict";
import { test } from "node:test";

import { parseArgs, scaffold, VERSIONS } from "../index.mjs";

test("a tools bundle on node26 with its lockfile, tests and a resumable command", () => {
  const files = scaffold({ name: "shop", namespace: "shop", description: "Shop tools", sdkSpec: VERSIONS.sdk });
  assert.deepEqual(Object.keys(files).sort(), [".gitignore", "README.md", "commands/hello.ts", "commands/research.ts",
    "config/exec.yaml", "manifest.yaml", "package.json", "tests/bundle.test.ts", "tools/shout.ts", "tsconfig.json"]);
  assert.match(files["config/exec.yaml"], /^runtime: node26$/m);
  assert.match(files["config/exec.yaml"], /^worker_lockfile_path: package-lock.json$/m);
  assert.match(files["manifest.yaml"], /^namespace: "shop"$/m);
  const pkg = JSON.parse(files["package.json"]);
  assert.equal(pkg.type, "module");
  assert.equal(pkg.dependencies["@motet/sdk"], VERSIONS.sdk);
  assert.ok(pkg.dependencies.zod && pkg.devDependencies.typescript && pkg.scripts.test);
  assert.equal(JSON.parse(files["tsconfig.json"]).compilerOptions.erasableSyntaxOnly, true);
  assert.match(files["commands/research.ts"], /resumable: true/);
  assert.match(files["commands/research.ts"], /if \(isControlError\(e\)\) throw e;/);
});

test("arguments", () => {
  assert.deepEqual(parseArgs(["shop", "--namespace", "s", "--sdk", "../sdk", "--no-install"]),
    { dir: "shop", namespace: "s", description: "My bundle", sdk: "../sdk", install: false, name: "" });
  assert.throws(() => parseArgs(["a", "b"]), /one directory/);
  assert.throws(() => parseArgs(["--namespace"]), /needs a value/);
});
