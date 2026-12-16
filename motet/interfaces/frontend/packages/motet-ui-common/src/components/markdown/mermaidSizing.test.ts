/**
 * Motet UI Common - Mermaid diagram sizing tests
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     A diagram's real size from its viewBox, and how far it shrinks in a
 *     column: never stretched, and Expand offered below 70%. In dark mode a
 *     plain diagram takes the dark theme and one with its own colours keeps a
 *     white panel.
 *     Run: npx tsx --test src/components/markdown/mermaidSizing.test.ts
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MERMAID_EXPAND_BELOW,
  diagramScale,
  diagramSetsOwnColors,
  pageDiagramTheme,
  svgNaturalSize,
  themedDiagram,
} from "./mermaidSizing";

test("the real size comes from the viewBox, or nothing", () => {
  assert.deepEqual(svgNaturalSize("0 0 3066 118"), { width: 3066, height: 118 });
  assert.deepEqual(svgNaturalSize("-8 -8 200,100"), { width: 200, height: 100 });
  assert.equal(svgNaturalSize(null), null);
  assert.equal(svgNaturalSize("0 0 0 10"), null);
  assert.equal(svgNaturalSize("0 0 wide 10"), null);
});

test("a diagram is never stretched, and a wide one shrinks to the column", () => {
  assert.equal(diagramScale({ width: 300 }, 545), 1);
  assert.equal(diagramScale({ width: 1090 }, 545), 0.5);
  assert.equal(diagramScale(null, 545), null);
  assert.equal(diagramScale({ width: 300 }, 0), null);
});

test("Expand is offered below 70% of the real width", () => {
  const offers = (width: number) => (diagramScale({ width }, 545) ?? 1) < MERMAID_EXPAND_BELOW;
  assert.equal(offers(700), false); // drawn at 78%
  assert.equal(offers(3066), true); // drawn at 18%
});

test("a page's diagrams follow light and dark mode", () => {
  assert.equal(pageDiagramTheme(false), "default");
  assert.equal(pageDiagramTheme(true), "dark");
});

test("a diagram that sets colours of its own is told apart from a plain one", () => {
  assert.equal(diagramSetsOwnColors("graph LR\n  A --> B"), false);
  assert.equal(diagramSetsOwnColors("sequenceDiagram\n  A->>B: restyle the page"), false);
  assert.equal(diagramSetsOwnColors("graph LR\n  A --> B\n  style A fill:#f9f"), true);
  assert.equal(diagramSetsOwnColors("graph LR\n  classDef hot fill:#f96\n  A:::hot --> B"), true);
  assert.equal(diagramSetsOwnColors("graph LR\n  A --> B\n  linkStyle 0 stroke:#f00"), true);
  assert.equal(diagramSetsOwnColors("sequenceDiagram\n  rect rgb(200, 220, 255)\n  A->>B: hi\n  end"), true);
  assert.equal(diagramSetsOwnColors('%%{init: {"theme": "forest"}}%%\ngraph LR\n  A --> B'), true);
  assert.equal(diagramSetsOwnColors("---\ntitle: Flow\n---\ngraph LR\n  A --> B"), true);
});

test("in dark mode a plain diagram is drawn as written, in the page's theme", () => {
  const plain = "graph LR\n  A --> B";
  assert.deepEqual(themedDiagram(plain, true), { source: plain, whitePanel: false });
  assert.deepEqual(themedDiagram(`  ${plain}\n`, false), { source: plain, whitePanel: false });
});

test("in dark mode a diagram with its own colours keeps the light theme on a white panel", () => {
  const styled = "graph LR\n  A --> B\n  style A fill:#f9f";
  assert.deepEqual(themedDiagram(styled, false), { source: styled, whitePanel: false });
  assert.deepEqual(themedDiagram(styled, true), {
    source: `%%{init: {"theme": "default"}}%%\n${styled}`,
    whitePanel: true,
  });
  // The light theme goes after front matter, which has to stay first.
  const titled = "---\ntitle: Flow\n---\ngraph LR\n  A --> B";
  assert.equal(
    themedDiagram(titled, true).source,
    '---\ntitle: Flow\n---\n%%{init: {"theme": "default"}}%%\ngraph LR\n  A --> B',
  );
  // A diagram that names its theme keeps it.
  const forest = '%%{init: {"theme": "forest"}}%%\ngraph LR\n  A --> B';
  assert.deepEqual(themedDiagram(forest, true), { source: forest, whitePanel: true });
});
