/**
 * Motet - Ops Dashboard - Documentation page rules
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-10
 *
 * Description:
 *     Pure helpers for Manage › Documentation, which draws the same Markdown
 *     the docs site publishes and has to send its links to the same places:
 *     a heading's id (``headingSlug`` / ``headingIds``, the docs site's rule,
 *     so ``page.md#section`` links land), which page and section a link
 *     opens (``docLinkTarget``), and where a link or image that leaves the
 *     docs folder goes (``withDocAssets``: screenshots come from the API,
 *     source files and folders open in the public repository at this
 *     release's tag). No network here; ``docsRules.test.ts`` runs under Node.
 *
 * Usage:
 *     const markdown = withDocAssets(raw, list.version);
 *     const target = docLinkTarget(anchor.getAttribute("href"), window.location.href);
 *     headings.forEach((h, i) => { h.id = ids[i]; });   // ids = headingIds(texts)
 */

export const DOCS_HOME_ID = "home";
export const SOURCE_REPOSITORY = "https://github.com/motet-ai/motet";
export const DOC_IMAGES_API = "/api/v1/developer-docs/images";

const DOC_ID_PATTERN = /^[a-z0-9][a-z0-9-]*$/;
// Where the pages live in the repository: a relative link is resolved from here.
const DOCS_FOLDER = ["docs", "developer_onboarding"];
const IMAGES_FOLDER = "docs/images/";
// A Markdown link or image target, with its optional #section: ``](target#section)``.
const LINK_RE = /(\]\()([^)\s#]+)(#[^)\s]*)?(\))/g;

/** A doc id from a URL segment: ``mcp-integration.md`` is ``mcp-integration``, ``README`` is home. */
export function normalizeDocId(docId: string | undefined): string | undefined {
  if (!docId) return undefined;
  const stripped = docId.endsWith(".md") ? docId.slice(0, -3) : docId;
  if (stripped.toLowerCase() === "readme") return DOCS_HOME_ID;
  return stripped;
}

/**
 * The page (and section) a link inside a page opens, or undefined when it is not a link to a
 * page: another site, mail, or a ``#section`` of the page already open, which the browser follows.
 */
export function docLinkTarget(href: string | null, currentUrl: string): { id: string; hash: string } | undefined {
  if (!href || href.startsWith("#") || href.startsWith("mailto:")) return undefined;
  let url: URL;
  let current: URL;
  try {
    current = new URL(currentUrl);
    url = new URL(href, current);
  } catch {
    return undefined;
  }
  if (url.origin !== current.origin) return undefined;
  const id = normalizeDocId(url.pathname.split("/").pop());
  if (!id || !DOC_ID_PATTERN.test(id)) return undefined;
  return { id, hash: url.hash };
}

/**
 * A heading's id, by the docs site's rule: tags dropped, lower case, everything but letters,
 * digits, ``_``, ``-`` and spaces removed, then each space a hyphen.
 */
export function headingSlug(text: string): string {
  return (text || "")
    .normalize("NFC")
    .replace(/<\/?[^>]*>/g, "")
    .trim()
    .toLowerCase()
    .replace(/[^\p{L}\p{N}_\- ]/gu, "")
    .replace(/ /g, "-");
}

/** The ids of a page's headings in order: a repeated heading gets ``_1``, ``_2``, as on the docs site. */
export function headingIds(texts: readonly string[]): string[] {
  const seen = new Set<string>();
  return texts.map((text) => {
    let id = headingSlug(text);
    while (!id || seen.has(id)) {
      const numbered = /^(.*)_([0-9]+)$/.exec(id);
      id = numbered ? `${numbered[1]}_${Number(numbered[2]) + 1}` : `${id}_1`;
    }
    seen.add(id);
    return id;
  });
}

/** The repository path a page's relative link names; null when it climbs out of the repository. */
function repositoryPath(target: string): string | null {
  const parts = [...DOCS_FOLDER];
  for (const segment of target.split("/")) {
    if (segment === "" || segment === ".") continue;
    if (segment === "..") {
      if (parts.length === 0) return null;
      parts.pop();
    } else {
      parts.push(segment);
    }
  }
  return parts.join("/");
}

/**
 * A page's Markdown with the links that leave the docs folder pointed where a reader can follow
 * them: a screenshot (``../images/x.png``) at the API route that serves it, any other file or
 * folder of the repository at this release's tag in the public repository. Links between pages,
 * to other sites and to the web root are left as written, and so is everything when the version
 * is not known.
 */
export function withDocAssets(markdown: string, version: string | undefined): string {
  return (markdown || "").replace(LINK_RE, (whole, open: string, target: string, section: string | undefined, close: string) => {
    if (target.includes("://") || target.startsWith("mailto:") || target.startsWith("/")) return whole;
    const path = repositoryPath(target);
    if (path === null || path.startsWith(`${DOCS_FOLDER.join("/")}/`) || path === DOCS_FOLDER.join("/")) return whole;
    if (path.startsWith(IMAGES_FOLDER)) {
      return `${open}${DOC_IMAGES_API}/${path.slice(IMAGES_FOLDER.length)}${close}`;
    }
    if (!version) return whole;
    const kind = target.endsWith("/") ? "tree" : "blob";
    return `${open}${SOURCE_REPOSITORY}/${kind}/v${version}/${path}${section ?? ""}${close}`;
  });
}

/** True for a link that leaves Manage (another origin), which opens in a new tab. */
export function leavesManage(href: string | null, currentUrl: string): boolean {
  if (!href || href.startsWith("#") || href.startsWith("mailto:")) return false;
  try {
    const current = new URL(currentUrl);
    const url = new URL(href, current);
    return (url.protocol === "http:" || url.protocol === "https:") && url.origin !== current.origin;
  } catch {
    return false;
  }
}
