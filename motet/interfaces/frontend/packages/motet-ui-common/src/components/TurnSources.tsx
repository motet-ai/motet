/**
 * Motet UI Common - Turn Sources
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     The sources row under an assistant reply: the sources the turn's tools
 *     showed the model (`TurnCitation`, from the `end` frame or conversation
 *     history): places in the person's files, and links from web search,
 *     bundle tools and MCP tools. The sources the reply cites are chips (a
 *     file and page, or a link's title; the matching sentences on hover); the
 *     others sit behind a "+N more" toggle, or a "Searched N places" toggle
 *     when the reply cites none. A file shared with the project by someone
 *     else says "Project". Clicking a file chip asks the host to open the
 *     file at that place; a link chip opens its URL in a new tab; a record
 *     without a URL is a label only.
 *
 * Dependencies:
 *     - react
 *     - antd Tooltip for the snippet
 *     - TurnCitation types (../api/chat)
 *
 * Usage:
 *     <TurnSources
 *       citations={message.citations}
 *       onOpen={(citation) => openCitation(citation)}
 *       darkMode={darkMode}
 *     />
 *
 * Notes:
 *     - Auth-agnostic: the host fetches a file (it holds the session) in `onOpen`.
 *     - A link opens only when its URL is http or https, with `noopener noreferrer`.
 */
import React, { useState } from "react";
import { Tooltip } from "antd";
import { type FileCitation, type TurnCitation, isLinkCitation } from "@motet/client";

/** Props for {@link TurnSources}. */
export interface TurnSourcesProps {
  /** The turn's citations; nothing renders when empty. */
  citations: TurnCitation[] | undefined;
  /** Open the file at this citation's place (the host downloads it with its auth). */
  onOpen?: (citation: FileCitation) => void;
  /** Dark mode toggles chip colors. */
  darkMode?: boolean;
}

const WEB_URL = /^https?:\/\//i;

/** Short chip text: the file or link title, then the page or section. */
function citationChipText(citation: TurnCitation): string {
  const name = isLinkCitation(citation) ? citation.title : citation.file;
  if (citation.page) return `${name} · p. ${citation.page}`;
  if (!isLinkCitation(citation) && citation.section) return `${name} · ${citation.section}`;
  return name;
}

/** The URL a link chip opens, when it has a web URL. */
function linkHref(citation: TurnCitation): string | undefined {
  return isLinkCitation(citation) && citation.url && WEB_URL.test(citation.url) ? citation.url : undefined;
}

/** The sources row: cited sources as chips, the rest behind a toggle. */
export const TurnSources: React.FC<TurnSourcesProps> = ({ citations, onOpen, darkMode }) => {
  const [expanded, setExpanded] = useState(false);
  const all = citations || [];
  if (all.length === 0) return null;
  const cited = all.filter((c) => c.cited);
  const others = all.filter((c) => !c.cited);
  const shown = expanded ? [...cited, ...others] : cited;
  const border = darkMode ? "#434343" : "#d9d9d9";
  const chipBackground = darkMode ? "#1f1f1f" : "#fafafa";
  const text = darkMode ? "rgba(255, 255, 255, 0.85)" : "rgba(0, 0, 0, 0.88)";
  const muted = "#8c8c8c";

  const toggleText = expanded
    ? "Show fewer"
    : cited.length > 0
      ? `+${others.length} more`
      : `Searched ${others.length} ${others.length === 1 ? "place" : "places"}`;

  return (
    <div className="turn-sources" style={{ marginTop: 8, display: "flex", flexWrap: "wrap", gap: 6, alignItems: "center" }}>
      {cited.length > 0 || expanded ? (
        <span style={{ fontSize: 12, color: muted, marginRight: 2 }}>Sources</span>
      ) : null}
      {shown.map((citation) => {
        const href = linkHref(citation);
        const link = isLinkCitation(citation);
        const clickable = href !== undefined || (!link && !!onOpen);
        const chipStyle: React.CSSProperties = {
          display: "inline-block",
          fontSize: 12,
          lineHeight: "20px",
          padding: "0 8px",
          borderRadius: 10,
          border: `1px solid ${border}`,
          background: chipBackground,
          color: citation.cited ? text : muted,
          cursor: clickable ? "pointer" : "default",
          maxWidth: 320,
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
          textDecoration: "none",
        };
        const className = citation.cited ? "turn-source cited" : "turn-source";
        const projectFile = !link && citation.project_file;
        const chipText = citationChipText(citation);
        const tooltip = citation.snippet ? <span style={{ fontSize: 12 }}>{citation.snippet}</span> : citation.label;
        return (
          <Tooltip key={citation.citation_id} title={tooltip}>
            {href !== undefined ? (
              <a className={className} href={href} target="_blank" rel="noopener noreferrer"
                aria-label={`Open ${citation.label} in a new tab`} style={chipStyle}>
                {chipText}
              </a>
            ) : link ? (
              <span className={className} aria-label={citation.label} style={chipStyle}>
                {chipText}
              </span>
            ) : (
              <button
                type="button"
                className={className}
                onClick={() => onOpen?.(citation)}
                aria-label={`Open ${citation.label}${projectFile ? " (project file)" : ""}`}
                style={chipStyle}
              >
                {projectFile ? (
                  <span className="turn-source-project" style={{ color: muted, marginRight: 4 }}>
                    Project
                  </span>
                ) : null}
                {chipText}
              </button>
            )}
          </Tooltip>
        );
      })}
      {others.length > 0 ? (
        <button
          type="button"
          className="turn-sources-toggle"
          onClick={() => setExpanded((value) => !value)}
          style={{ fontSize: 12, border: "none", background: "none", color: muted, cursor: "pointer", padding: 0 }}
        >
          {toggleText}
        </button>
      ) : null}
    </div>
  );
};
