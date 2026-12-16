/**
 * Motet UI Common - Mermaid Diagram Sizing
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     How big a Mermaid diagram really is and how far it shrank to fit:
 *     svgNaturalSize reads the SVG's viewBox, diagramScale is the share of
 *     its real width it is drawn at, and MermaidBlock offers Expand below
 *     MERMAID_EXPAND_BELOW. themedDiagram chooses how a diagram is drawn in
 *     dark mode: in Mermaid's dark theme on the page's own background, or,
 *     when its source sets colours of its own, as written on a white panel.
 *     Pure, so mermaidSizing.test.ts checks them.
 *
 * Usage:
 *     const scale = diagramScale(svgNaturalSize(svg.getAttribute("viewBox")), container.clientWidth);
 *     const shrunk = scale !== null && scale < MERMAID_EXPAND_BELOW;
 *     const { source, whitePanel } = themedDiagram(code, darkMode);
 */

/** Below this share of its real width a diagram is hard to read in place, so it offers Expand. */
export const MERMAID_EXPAND_BELOW = 0.7;

/** A diagram's real size from its SVG viewBox ("x y width height"); null without a usable one. */
export function svgNaturalSize(viewBox: string | null | undefined): { width: number; height: number } | null {
  const parts = String(viewBox || "").trim().split(/[\s,]+/).map(Number);
  if (parts.length !== 4 || parts.some((n) => !Number.isFinite(n)) || parts[2] <= 0 || parts[3] <= 0) return null;
  return { width: parts[2], height: parts[3] };
}

/** The share of its real width a diagram is drawn at in ``available`` pixels: 1 when it fits. */
export function diagramScale(natural: { width: number } | null, available: number): number | null {
  if (!natural || available <= 0) return null;
  return Math.min(1, available / natural.width);
}

/** The Mermaid theme every diagram on a page is drawn in, unless its own source says otherwise. */
export function pageDiagramTheme(darkMode: boolean): "dark" | "default" {
  return darkMode ? "dark" : "default";
}

// Colours a diagram's source sets itself: node and link styles, coloured sequence bands,
// a theme of its own (an init directive or front matter).
const OWN_COLORS_RE = /(^|\n)\s*(classDef|style|linkStyle)\s|\brect\s+rgba?\(|%%\{\s*init|^---\s*\n/i;
const OWN_THEME_RE = /["']?\btheme["']?\s*:/;
const FRONT_MATTER_RE = /^---\s*\n[\s\S]*?\n---\s*\n/;
const LIGHT_THEME_DIRECTIVE = '%%{init: {"theme": "default"}}%%\n';

/** True when a diagram's source picks colours of its own, which were chosen for a light background. */
export function diagramSetsOwnColors(code: string): boolean {
  return OWN_COLORS_RE.test(code || "");
}

/**
 * How to draw ``code`` in light or dark mode. A plain diagram takes the page's theme. In dark
 * mode one that sets its own colours is drawn in the light theme on a white panel instead, since
 * its fills were chosen for a light background; ``source`` then carries that theme for this one
 * diagram, unless the diagram names a theme itself.
 */
export function themedDiagram(code: string, darkMode: boolean): { source: string; whitePanel: boolean } {
  const trimmed = (code || "").trim();
  if (!darkMode || !diagramSetsOwnColors(trimmed)) return { source: trimmed, whitePanel: false };
  if (OWN_THEME_RE.test(trimmed)) return { source: trimmed, whitePanel: true };
  const frontMatter = FRONT_MATTER_RE.exec(trimmed)?.[0] ?? "";
  return {
    source: `${frontMatter}${LIGHT_THEME_DIRECTIVE}${trimmed.slice(frontMatter.length)}`,
    whitePanel: true,
  };
}
