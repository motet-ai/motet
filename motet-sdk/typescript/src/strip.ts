// Motet TypeScript SDK - TypeScript to JavaScript by stripping types.
//
// Copyright (c) 2024-2026 Motet Contributors
// Licensed under the Apache License, Version 2.0.
//
// A bundle's .ts files run on the seat as .js: publish strips their types
// with Node's own stripper (module.stripTypeScriptTypes), which replaces
// each annotation with whitespace, so the .js keeps the source's lines and
// columns and a stack trace needs no source map. A relative import of a
// .ts file becomes the .js one. Only erasable syntax strips: an enum, a
// namespace, a parameter property or a decorator fails with Node's error
// and the file (tsconfig's erasableSyntaxOnly flags them as the author
// types). Type checking is not done here.
//
//   node <sdk>/dist/strip.js <dir> [<dir> ...]   # each tree in place: x.ts -> x.js, y.mts -> y.mjs
//
// node_modules and .d.ts files are left alone. The SDK's own package is
// built with the same function (scripts/pack.mjs).

import { readdirSync, readFileSync, realpathSync, statSync, unlinkSync, writeFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import path from "node:path";
import { pathToFileURL } from "node:url";

const SUFFIXES: Record<string, string> = { ".ts": ".js", ".mts": ".mjs" };

/** A file the stripper could not turn into JavaScript, with the file it is in. */
export class StripError extends Error {
  override name = "StripError";
  readonly file: string;

  constructor(file: string, message: string) {
    super(`${file}: ${message}`);
    this.file = file;
  }
}

/** Relative imports of .ts / .mts files rewritten to the .js / .mjs the strip writes. */
export function rewriteImports(code: string): string {
  return code.replace(
    /((?:\bfrom|\bimport)\s*\(?\s*)(["'])(\.{1,2}\/[^"'\n]+?)\.(m?)ts\2/g,
    (_all, head: string, quote: string, stem: string, m: string) => `${head}${quote}${stem}.${m}js${quote}`,
  );
}

/** The JavaScript of one TypeScript source; throws StripError naming file for syntax that does not strip. */
export function stripSource(code: string, file = "<source>"): string {
  try {
    return rewriteImports(stripTypeScriptTypes(code, { mode: "strip" }));
  } catch (err) {
    throw new StripError(file, (err as Error)?.message ?? String(err));
  }
}

function sources(dir: string): string[] {
  const out: string[] = [];
  for (const name of readdirSync(dir).sort()) {
    if (name === "node_modules" || name.startsWith(".")) continue;
    const full = path.join(dir, name);
    const info = statSync(full);
    if (info.isDirectory()) out.push(...sources(full));
    else if (!name.endsWith(".d.ts") && path.extname(name) in SUFFIXES) out.push(full);
  }
  return out;
}

/** Strip every .ts / .mts under dir into the .js / .mjs beside it; with replace, remove the source. The files written. */
export function stripTree(dir: string, opts: { replace?: boolean; outDir?: string } = {}): string[] {
  const root = path.resolve(dir);
  const written: string[] = [];
  for (const file of sources(root)) {
    const relative = path.relative(root, file);
    const target = path.join(opts.outDir ? path.resolve(opts.outDir) : root,
                             relative.slice(0, -path.extname(relative).length) + SUFFIXES[path.extname(relative)]);
    const code = stripSource(readFileSync(file, "utf8"), relative);
    writeFileSync(target, code);
    written.push(target);
    if (opts.replace && !opts.outDir) unlinkSync(file);
  }
  return written;
}

/** `strip.js <dir>...`: each tree in place, the sources removed; exit 1 naming the file that does not strip. */
export function main(argv: string[]): number {
  if (!argv.length) {
    process.stderr.write("usage: strip.js <dir> [<dir> ...]\n");
    return 2;
  }
  try {
    for (const dir of argv) {
      const written = stripTree(dir, { replace: true });
      process.stdout.write(JSON.stringify({ dir, stripped: written.length }) + "\n");
    }
    return 0;
  } catch (err) {
    process.stderr.write(`${(err as Error)?.message ?? err}\n`);
    return 1;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) {
  process.exit(main(process.argv.slice(2)));
}
