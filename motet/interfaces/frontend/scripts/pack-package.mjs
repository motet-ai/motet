// Motet Frontend - pack a workspace package as it publishes.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
//
// Run from a package's folder (`npm run pack` there): `node ../../scripts/pack-package.mjs [OUT]`
// writes OUT/package (default build/package): dist/*.js and dist/*.d.ts,
// compiled from src by the package's tsconfig.build.json without its tests
// (relative `.ts` imports become `.js`); README.md and LICENSE where the
// package has them; and package.json with each export pointing at dist.
// `npm pack OUT/package` makes the tarball. In this repository a package's
// exports point at src, which Motet's own apps compile with the rest of
// their code.

import { execFileSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";

const root = process.cwd();
const out = path.resolve(process.argv[2] ?? path.join(root, "build"));
const pkg = path.join(out, "package");

rmSync(pkg, { recursive: true, force: true });
mkdirSync(pkg, { recursive: true });
const tsc = createRequire(path.join(root, "package.json")).resolve("typescript/bin/tsc");
execFileSync(process.execPath, [tsc, "-p", path.join(root, "tsconfig.build.json"), "--outDir", path.join(pkg, "dist")], {
  cwd: root, stdio: "inherit",
});
for (const file of ["README.md", "LICENSE"]) {
  if (existsSync(path.join(root, file))) cpSync(path.join(root, file), path.join(pkg, file));
}

const manifest = JSON.parse(readFileSync(path.join(root, "package.json"), "utf8"));
const exports = {};
for (const [name, target] of Object.entries(manifest.exports)) {
  const stem = target.replace(/^\.\/src\//, "").replace(/\.tsx?$/, "");
  exports[name] = { types: `./dist/${stem}.d.ts`, default: `./dist/${stem}.js` };
}
const published = {
  name: manifest.name, version: manifest.version, description: manifest.description, license: manifest.license,
  author: manifest.author, homepage: manifest.homepage, repository: manifest.repository, bugs: manifest.bugs,
  keywords: manifest.keywords, type: manifest.type, sideEffects: manifest.sideEffects, exports,
  files: ["dist", "README.md", "LICENSE"], engines: manifest.engines, dependencies: manifest.dependencies,
  peerDependencies: manifest.peerDependencies, publishConfig: manifest.publishConfig,
};
writeFileSync(path.join(pkg, "package.json"), JSON.stringify(published, null, 2) + "\n");
process.stdout.write(`${pkg}\n`);
