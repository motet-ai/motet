#!/usr/bin/env node
/**
 * Motet - create-motet-bundle: scaffold a TypeScript bundle
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-08
 *
 * Description:
 *     `npm create motet-bundle my-bundle` writes a `tools` bundle on the
 *     `node26` runtime that a tenant can publish as it stands: the manifest
 *     (with a permissions block), config/exec.yaml (runtime and lockfile),
 *     package.json (type module, @motet/sdk and zod, TypeScript and the Node
 *     types as dev dependencies, test and typecheck scripts), tsconfig.json
 *     (erasable syntax only, so publish can strip it), one command (hello),
 *     one tool (shout), a resumable command with its resume check
 *     (research), and their tests under node --test. Then it runs
 *     `npm install`, which writes the package-lock.json publish installs
 *     from. The bundle passes `motet bundle check`, `run` and `test`
 *     unchanged.
 *
 * Usage:
 *     npm create motet-bundle my-bundle
 *     npx create-motet-bundle my-bundle --namespace shop --description "Shop tools"
 *     node index.mjs my-bundle --sdk ../motet-sdk/typescript --no-install
 *
 * Notes:
 *     - --sdk names a folder holding @motet/sdk (a checkout's
 *       motet-sdk/typescript, or an unpacked pack) for a `file:`
 *       dependency; without it the bundle asks for this package's own
 *       version range of @motet/sdk from npm.
 *     - The name is lower-case letters, digits and hyphens; the namespace
 *       defaults to it.
 *     - No dependencies beyond Node.
 */
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { basename, dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const SELF = JSON.parse(readFileSync(join(HERE, "package.json"), "utf8"));
// What a new bundle depends on; the versions this package was released with.
export const VERSIONS = { sdk: `^${SELF.version}`, zod: "4.6.7", typescript: "5.9.3", typesNode: "26.6.6" };
const NAME = /^[a-z][a-z0-9-]{0,62}$/;

const USAGE = `Usage: npm create motet-bundle <dir> [-- --namespace NS] [--description TEXT] [--sdk PATH] [--no-install]

Writes a TypeScript Motet bundle (runtime node26) in <dir>, then npm install.`;

export function parseArgs(argv) {
  const opts = { dir: "", namespace: "", description: "My bundle", sdk: "", install: true, name: "" };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    const value = () => {
      if (i + 1 >= argv.length) throw new Error(`${arg} needs a value`);
      i += 1;
      return argv[i];
    };
    if (arg === "--help" || arg === "-h") opts.help = true;
    else if (arg === "--namespace") opts.namespace = value();
    else if (arg === "--name") opts.name = value();
    else if (arg === "--description" || arg === "-d") opts.description = value();
    else if (arg === "--sdk") opts.sdk = value();
    else if (arg === "--no-install") opts.install = false;
    else if (arg.startsWith("-")) throw new Error(`unknown option ${arg}`);
    else if (!opts.dir) opts.dir = arg;
    else throw new Error(`one directory only, not ${arg}`);
  }
  return opts;
}

const yamlString = (text) => JSON.stringify(String(text));

/** The bundle's files, by path relative to its folder. */
export function scaffold({ name, namespace, description, sdkSpec }) {
  const pkg = {
    name, version: "0.1.0", private: true, type: "module",
    dependencies: { "@motet/sdk": sdkSpec, zod: VERSIONS.zod },
    devDependencies: { "@types/node": VERSIONS.typesNode, typescript: VERSIONS.typescript },
    scripts: {
      test: 'node --test --disable-warning=ExperimentalWarning "tests/**/*.test.ts"',
      typecheck: "tsc -p .",
    },
  };
  return {
    "manifest.yaml": `format_version: "1"
type: tools
# Every name in the bundle is under its namespace (${namespace}.hello); the first publish claims it.
namespace: ${yamlString(namespace)}
name: ${yamlString(name)}
version: "0.1.0"
description: ${yamlString(description)}
load_order:
  - commands
  - tools
# What the bundle's code may reach through the motet context; what is not named here is refused.
# Its own commands, tools and state need no entry. Areas: tools, commands, agents, workflows,
# credentials (lists of names); memory (none | read | read_write); artifacts and conversations
# (none | own | read | read_write); models (none | infer); events (none | publish);
# schedules (none | manage). For example:
#   models: infer
#   tools: ["core.web_search"]
permissions: {}
`,
    "config/exec.yaml": `# The runtime the bundle process runs on: the platform's Node 26 and the TypeScript SDK.
runtime: node26
# The packages its image installs (npm ci, no install scripts), beside package.json.
worker_lockfile_path: package-lock.json
`,
    "package.json": `${JSON.stringify(pkg, null, 2)}\n`,
    "tsconfig.json": `${JSON.stringify({
      compilerOptions: {
        target: "es2023", module: "nodenext", moduleResolution: "nodenext", strict: true, noEmit: true,
        allowImportingTsExtensions: true, erasableSyntaxOnly: true, verbatimModuleSyntax: true, skipLibCheck: true,
        types: ["node"],
      },
      include: ["commands", "tools", "tests"],
    }, null, 2)}\n`,
    "commands/hello.ts": `// ${name} commands: hello greets someone (an example to replace).
import { command, z } from "@motet/sdk";

export const hello = command(
  {
    name: "hello",
    description: "Greet someone by name.",
    input: z.object({ name: z.string().default("world").describe("The name to greet") }),
    timeout_seconds: 30,
  },
  // It reaches nothing outside the bundle, so it needs no permissions.
  async (data) => ({ greeting: \`Hello, \${data.name}!\` }),
);
`,
    "commands/research.ts": `// ${name} commands: research waits on hello twice, suspending each wait (an example of a resumable command).
import { command, isControlError, z } from "@motet/sdk";

import { hello } from "./hello.ts";

export const research = command(
  {
    name: "research",
    description: "Greet two people, one after the other, releasing the worker while each greeting runs.",
    // Input fields and returned keys are snake_case: workflows and the model use them as written.
    input: z.object({ first_name: z.string().default("Ada"), second_name: z.string().default("Grace") }),
    // The body re-enters from the top after each suspended wait; the runtime replays the waits already done.
    resumable: true,
    timeout_seconds: 300,
  },
  async (data, motet) => {
    const first = await motet.do<{ greeting: string }>(hello, { name: data.first_name }, { suspend: true });
    let second: { greeting: string };
    try {
      second = await motet.do<{ greeting: string }>(hello, { name: data.second_name }, { suspend: true });
    } catch (e) {
      // A suspended wait throws CallSuspended into the body: rethrow it, and handle only real failures.
      if (isControlError(e)) throw e;
      second = { greeting: "(no greeting)" };
    }
    return { greetings: [first.greeting, second.greeting] };
  },
);
`,
    "tools/shout.ts": `// ${name} tools: shout upper-cases text (an example to replace).
import { tool, z } from "@motet/sdk";

export const shout = tool(
  {
    name: "shout",
    description: "Upper-case a piece of text. Use it when the user asks for text in capitals; it does not translate "
      + "or reformat anything else. Returns {text}.",
    input: z.object({ text: z.string().describe("The text to upper-case") }),
  },
  async (params) => ({ text: params.text.toUpperCase() }),
);
`,
    "tests/bundle.test.ts": `// ${name}'s own tests: npm test runs them here; motet bundle test . runs them in the bundle's image.
import assert from "node:assert/strict";
import { test } from "node:test";

import { createMockContext, runRegistered, runResumeCheck } from "@motet/sdk/testing";

import { hello } from "../commands/hello.ts";
import { research } from "../commands/research.ts";
import { shout } from "../tools/shout.ts";

test("hello greets", async () => {
  assert.deepEqual(await runRegistered(hello, { name: "Ada" }), { greeting: "Hello, Ada!" });
});

test("shout checks its input", async () => {
  assert.deepEqual(await runRegistered(shout, { text: "hi" }), { text: "HI" });
  await assert.rejects(runRegistered(shout, {}), /text/);
});

test("research survives a suspend at each wait", async () => {
  const report = await runResumeCheck(research, { first_name: "Ada", second_name: "Grace" });
  assert.equal(report.resume_count, 2);
  assert.deepEqual(report.result, { greetings: ["Hello, Ada!", "Hello, Grace!"] });
});

test("the mock context records every upcall", async () => {
  const motet = createMockContext({ namespace: ${JSON.stringify(namespace)} });
  await motet.state.set("seen", true);
  assert.deepEqual(motet.mock.upcalls.map((u) => u.method), ["state.set"]);
});
`,
    ".gitignore": `node_modules/
# Local run state (motet bundle run); never part of the bundle.
.motet/
`,
    "README.md": `# ${name}

${description}

A Motet bundle in TypeScript (runtime \`node26\`).

The \`motet\` CLI: \`uv tool install "motet-sdk[cli]"\` (uv brings its own Python), or \`pip install "motet-sdk[cli]"\`.

\`\`\`bash
npm test                                  # its tests, on this Node
npm run typecheck                         # tsc over its sources
motet bundle check .                  # everything publish would refuse, in Docker
motet bundle run hello . --data '{"name": "Ada"}'
motet bundle test .                   # its tests in its image
\`\`\`

Methods are camelCase (\`motet.vault.getCredential\`); every key is snake_case: a helper's options (\`{ ttl_seconds: 60 }\`),
a spec's settings (\`timeout_seconds\`), results, and your own input fields and returned keys, which workflows and
the model use as written.

A \`catch\` around a wait in a resumable command starts with \`if (isControlError(e)) throw e;\`.
`,
  };
}

function main(argv) {
  let opts;
  try {
    opts = parseArgs(argv);
  } catch (e) {
    process.stderr.write(`${e.message}\n\n${USAGE}\n`);
    return 2;
  }
  if (opts.help || !opts.dir) {
    process.stdout.write(`${USAGE}\n`);
    return opts.help ? 0 : 2;
  }
  const root = resolve(opts.dir);
  const name = opts.name || basename(root).toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-+|-+$/g, "");
  if (!NAME.test(name)) {
    process.stderr.write(`${JSON.stringify(name)} is not a bundle name (lower-case letters, digits, hyphens); pass --name\n`);
    return 2;
  }
  const namespace = (opts.namespace || name).toLowerCase();
  if (!NAME.test(namespace)) {
    process.stderr.write(`${JSON.stringify(namespace)} is not a namespace (lower-case letters, digits, hyphens)\n`);
    return 2;
  }
  if (existsSync(root) && readdirSync(root).length) {
    process.stderr.write(`${root} is not empty; pass a new or empty directory\n`);
    return 2;
  }
  const sdkSpec = opts.sdk ? `file:${relative(root, resolve(opts.sdk)) || "."}` : VERSIONS.sdk;
  for (const [rel, text] of Object.entries(scaffold({ name, namespace, description: opts.description, sdkSpec }))) {
    mkdirSync(dirname(join(root, rel)), { recursive: true });
    writeFileSync(join(root, rel), text);
  }
  process.stdout.write(`Wrote the ${name} bundle in ${root}\n`);
  if (opts.install) {
    const npm = process.platform === "win32" ? "npm.cmd" : "npm";
    const ran = spawnSync(npm, ["install", "--ignore-scripts", "--no-audit", "--no-fund"], { cwd: root, stdio: "inherit" });
    if (ran.status !== 0) {
      process.stderr.write("npm install failed; run it in the bundle's folder to write package-lock.json\n");
      return 1;
    }
  }
  process.stdout.write(`\nNext:\n  cd ${relative(process.cwd(), root) || "."}\n${opts.install ? "" : "  npm install\n"}  npm test\n  motet bundle check .\n\nThe motet CLI, if you don't have it: uv tool install "motet-sdk[cli]"\n`);
  return 0;
}

// Run as a program (npm create puts a link to this file on the PATH), not when a test imports it.
if (process.argv[1] && realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))) {
  process.exitCode = main(process.argv.slice(2));
}
