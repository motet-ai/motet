// Motet TypeScript SDK spike - strip types ahead of time.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// `node strip.mjs OUT` writes the spike's src/ and fixture/ to OUT as plain
// .js (node:module's stripTypeScriptTypes, relative ".ts" imports rewritten
// to ".js"), beside a copy of interface_v1.json at the same relative path,
// so a process can run the bundle without loading Node's type stripper.
// Measures what a publish-time strip would save on a seat.
import { cpSync, mkdirSync, readdirSync, readFileSync, statSync, symlinkSync, writeFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

const spike = path.dirname(fileURLToPath(import.meta.url));
const out = path.resolve(process.argv[2]);
const target = path.join(out, "motet-sdk/typescript/spike");

function walk(from, to) {
  mkdirSync(to, { recursive: true });
  for (const name of readdirSync(from)) {
    if (name === "node_modules") continue;
    const src = path.join(from, name);
    if (statSync(src).isDirectory()) walk(src, path.join(to, name));
    else if (name.endsWith(".ts")) {
      const js = stripTypeScriptTypes(readFileSync(src, "utf8")).replace(/(from\s+["']\.{1,2}\/[^"']+)\.ts(["'])/g, "$1.js$2");
      writeFileSync(path.join(to, name.replace(/\.ts$/, ".js")), js);
    } else cpSync(src, path.join(to, name));
  }
}

walk(path.join(spike, "src"), path.join(target, "src"));
walk(path.join(spike, "fixture"), path.join(target, "fixture"));
cpSync(path.join(spike, "package.json"), path.join(target, "package.json"));
writeFileSync(path.join(target, "package.json"),
  readFileSync(path.join(target, "package.json"), "utf8").replace("./src/index.ts", "./src/index.js"));
symlinkSync(path.join(spike, "node_modules"), path.join(target, "node_modules"));
mkdirSync(path.join(target, "fixture/hosted-demo-ts/node_modules/@motet"), { recursive: true });
symlinkSync("../../../..", path.join(target, "fixture/hosted-demo-ts/node_modules/@motet/sdk"));
mkdirSync(path.join(out, "motet-sdk/src/motet_sdk/process"), { recursive: true });
cpSync(path.join(spike, "../../src/motet_sdk/process/interface_v1.json"), path.join(out, "motet-sdk/src/motet_sdk/process/interface_v1.json"));
console.log(target);
