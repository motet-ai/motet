// Motet TypeScript SDK - strip tests.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.

import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";

import { StripError, rewriteImports, stripSource, stripTree } from "../src/strip.ts";

test("types become whitespace, so lines and columns are the source's, and relative .ts imports become .js", () => {
  const source = 'import { a, type B } from "./a.ts";\nexport const f = (n: number): number => n + 1;\n';
  const out = stripSource(source);
  assert.equal(out.split("\n").length, source.split("\n").length);
  assert.equal(out.indexOf("=> n + 1"), source.indexOf("=> n + 1"));
  assert.match(out, /from "\.\/a\.js"/);
  assert.equal(rewriteImports('import x from "zod";\nimport("../b.mts");\nexport * from "./c.ts";'),
               'import x from "zod";\nimport("../b.mjs");\nexport * from "./c.js";');
});

test("syntax that does not strip fails naming the file", () => {
  assert.throws(() => stripSource("enum Color { Red }", "commands/colors.ts"),
                (e: unknown) => e instanceof StripError && e.file === "commands/colors.ts" && /enum/.test(e.message));
  assert.throws(() => stripSource("class A { constructor(private x: number) {} }", "a.ts"), StripError);
});

test("a tree strips in place: each .ts replaced by its .js, node_modules and .d.ts left alone", () => {
  const dir = mkdtempSync(path.join(tmpdir(), "motet-strip-"));
  try {
    mkdirSync(path.join(dir, "commands"));
    mkdirSync(path.join(dir, "node_modules", "dep"), { recursive: true });
    writeFileSync(path.join(dir, "commands", "a.ts"), 'import { b } from "./b.ts";\nexport const a = (x: string) => b + x;\n');
    writeFileSync(path.join(dir, "commands", "b.ts"), 'export const b: string = "b";\n');
    writeFileSync(path.join(dir, "types.d.ts"), "export type T = string;\n");
    writeFileSync(path.join(dir, "node_modules", "dep", "index.ts"), "export const d: number = 1;\n");
    const written = stripTree(dir, { replace: true });
    assert.deepEqual(written.map((f) => path.relative(dir, f)).sort(), ["commands/a.js", "commands/b.js"]);
    assert.ok(!existsSync(path.join(dir, "commands", "a.ts")) && existsSync(path.join(dir, "types.d.ts")));
    assert.ok(existsSync(path.join(dir, "node_modules", "dep", "index.ts")));
    assert.match(readFileSync(path.join(dir, "commands", "a.js"), "utf8"), /from "\.\/b\.js"/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
