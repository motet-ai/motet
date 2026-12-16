// Motet TypeScript SDK - the package a bundle installs.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// `node scripts/pack.mjs [OUT]` writes OUT/package (default build/package):
// dist/*.js, the sources with their types stripped (src/strip.ts), which is
// what Node runs from under a bundle's node_modules, where it strips no
// types; src/*.ts beside them for an author's type checker; README.md, and
// LICENSE where the tree has it (a bundle base image copies in what it
// runs, not the license); and package.json with each export pointing at dist
// and its types at src.
// `npm pack OUT/package` makes the tarball. In this repository the
// package's exports point at src, which Node runs directly.

import { cpSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { stripTree } from "../src/strip.ts";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.resolve(here, "..");
const out = path.resolve(process.argv[2] ?? path.join(root, "build"));
const pkg = path.join(out, "package");

rmSync(pkg, { recursive: true, force: true });
mkdirSync(path.join(pkg, "dist"), { recursive: true });
cpSync(path.join(root, "src"), path.join(pkg, "src"), { recursive: true });
stripTree(path.join(root, "src"), { outDir: path.join(pkg, "dist") });
cpSync(path.join(root, "README.md"), path.join(pkg, "README.md"));
if (existsSync(path.join(root, "LICENSE"))) cpSync(path.join(root, "LICENSE"), path.join(pkg, "LICENSE"));

const manifest = JSON.parse(readFileSync(path.join(root, "package.json"), "utf8"));
const exports = {};
for (const [name, target] of Object.entries(manifest.exports)) {
  const stem = target.replace(/^\.\/src\//, "").replace(/\.ts$/, "");
  exports[name] = { types: `./src/${stem}.ts`, default: `./dist/${stem}.js` };
}
const published = {
  name: manifest.name, version: manifest.version, description: manifest.description, license: manifest.license,
  author: manifest.author, homepage: manifest.homepage, repository: manifest.repository, bugs: manifest.bugs,
  keywords: manifest.keywords, type: manifest.type, exports, files: ["dist", "src", "README.md", "LICENSE"],
  engines: manifest.engines, peerDependencies: manifest.peerDependencies, publishConfig: manifest.publishConfig,
};
writeFileSync(path.join(pkg, "package.json"), JSON.stringify(published, null, 2) + "\n");
process.stdout.write(`${pkg}\n`);
