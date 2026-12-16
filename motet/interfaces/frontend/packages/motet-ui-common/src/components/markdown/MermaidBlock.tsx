/**
 * Motet UI Common - Mermaid Diagram Rendering
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Components for rendering Mermaid diagrams within markdown content.
 *
 *     Components:
 *     1. MermaidBlock: Renders a single Mermaid diagram with Image/Code toggle,
 *        at its real width (shrinking only to fit the column, never
 *        stretched). One shrunk below 70% of its real width offers Expand:
 *        a large dialog with the diagram at Fit or 100%, scrolling both ways.
 *        The box is as tall as the diagram, the text is in the app's font, and
 *        the mouse wheel scrolls the page. In dark mode a diagram is drawn in
 *        Mermaid's dark theme on the page's background; one whose source sets
 *        colours of its own is drawn as written on a white panel.
 *        The sizing and theme rules are in ./mermaidSizing.
 *     2. renderMarkdownWithMermaid: Parses markdown and extracts ```mermaid```
 *        fenced blocks, rendering them with MermaidBlock while rendering the
 *        rest with standard Markdown. Optionally resolves `artifact:<id>` image
 *        links (ADR-0113) to controlled <img> elements via MediaRenderer, since
 *        the markdown sanitizer strips non-standard URI schemes from `src`.
 *
 * Dependencies:
 *     - @ant-design/x: Mermaid component for diagram rendering
 *     - @ant-design/x-markdown: Markdown component for text rendering
 *     - antd: Segmented for the mode and zoom toggles, Button and Modal for Expand,
 *       the theme token for the diagram font
 *     - @ant-design/icons: ExpandOutlined
 *     - ./mermaidSizing: a diagram's real size, how far it shrank, its theme
 *
 * Usage:
 *     import { MermaidBlock, renderMarkdownWithMermaid } from "@motet/ui-common/components";
 *
 *     <MermaidBlock code="graph LR; A-->B" />
 *     {renderMarkdownWithMermaid(content)}
 */
import React, { useCallback, useMemo, useState, useRef, useEffect } from "react";
import { Button, Modal, Segmented, theme } from "antd";
import { ExpandOutlined } from "@ant-design/icons";
import { Mermaid } from "@ant-design/x";
import Markdown from "@ant-design/x-markdown";
import { MediaRenderer } from "../MediaRenderer";
import { MERMAID_EXPAND_BELOW, diagramScale, pageDiagramTheme, svgNaturalSize, themedDiagram } from "./mermaidSizing";

/**
 * Options for {@link renderMarkdownWithMermaid} that enable resolving
 * `artifact:<id>` Markdown image links to displayable bytes (ADR-0113).
 *
 * Generated images are referenced by agents as `![alt](artifact:<artifact_id>)`.
 * Because the markdown engine's HTML sanitizer strips non-standard URI schemes
 * (`artifact:`, and even `blob:`) from `src`, those images cannot be rendered by
 * passing the URL through Markdown. Instead, such links are tokenized out and
 * rendered as controlled React <img> elements via {@link MediaRenderer}, using a
 * host-resolved blob URL (the host holds auth and fetches the preview bytes).
 */
export interface MarkdownRenderOptions {
  /** Resolve a displayable URL for an artifact-backed image (undefined while loading). */
  resolveImageUrl?: (artifactId: string) => string | undefined;
  /** Request the host fetch an image artifact's preview bytes (called when unresolved). */
  onRequestImage?: (artifactId: string) => void | Promise<unknown>;
}

// Matches Markdown image links that use the artifact URI scheme:
//   ![alt text](artifact:a1c250a1-7a1a-4cb5-9d60-04e7569f20dd)
const ARTIFACT_IMAGE_RE = /!\[([^\]]*)\]\(\s*artifact:([^)\s]+)\s*\)/g;

/**
 * Renders a plain (non-mermaid) markdown segment, tokenizing out artifact-backed
 * media references and rendering them as controlled elements via {@link MediaRenderer}
 * (which bypasses the markdown sanitizer that strips `artifact:`/`blob:` URLs).
 * When no artifact options are provided, the segment is rendered as-is through Markdown.
 *
 * The mechanism is media-general, but the currently *resolved* type is images
 * referenced as `![alt](artifact:<id>)`. Supporting other media (audio/video/file)
 * additionally requires matching the link form `[label](artifact:<id>)`, resolving
 * the artifact's mime type, and audio/video branches in {@link MediaRenderer}.
 */
function renderTextWithArtifactMedia(
  text: string,
  keyPrefix: string,
  darkMode: boolean,
  options?: MarkdownRenderOptions
): React.ReactNode[] {
  if (!options || (!options.resolveImageUrl && !options.onRequestImage)) {
    return [<Markdown key={keyPrefix}>{text}</Markdown>];
  }

  const out: React.ReactNode[] = [];
  const re = new RegExp(ARTIFACT_IMAGE_RE.source, "g");
  let lastIdx = 0;
  let match: RegExpExecArray | null;
  let i = 0;

  while ((match = re.exec(text)) !== null) {
    const before = text.slice(lastIdx, match.index);
    if (before.length > 0) {
      out.push(<Markdown key={`${keyPrefix}:t${i}`}>{before}</Markdown>);
    }
    const alt = match[1] || "generated image";
    const artifactId = match[2];
    out.push(
      <MediaRenderer
        key={`${keyPrefix}:img${i}`}
        media={[{ type: "media", media_type: "image", mime_type: "image/png", artifact_id: artifactId, alt }]}
        resolveImageUrl={options.resolveImageUrl}
        onRequestImage={options.onRequestImage}
        darkMode={darkMode}
      />
    );
    lastIdx = re.lastIndex;
    i++;
  }

  const tail = text.slice(lastIdx);
  if (tail.length > 0) {
    out.push(<Markdown key={`${keyPrefix}:t${i}`}>{tail}</Markdown>);
  }
  if (out.length === 0) {
    out.push(<Markdown key={keyPrefix}>{text}</Markdown>);
  }
  return out;
}

/**
 * Renders a Mermaid diagram with a toggle to switch between visual and code view.
 * The diagram is drawn at its real width and never stretched past it; one too
 * wide for the column shrinks to fit, and below MERMAID_EXPAND_BELOW of its real
 * width it offers Expand (the button, or a click on the diagram): a large dialog
 * with the diagram at Fit or 100%, scrolling both ways. It follows light and dark
 * mode (themedDiagram), and its box is as tall as the diagram.
 */
// The wheel scrolls the page and a drag selects text: Expand is how a reader looks closer.
const DIAGRAM_ACTIONS = { enableZoom: false };

export function MermaidBlock({ code, darkMode = false }: { code: string; darkMode?: boolean }): React.ReactNode {
  const [mode, setMode] = useState<"image" | "code">("image");
  const [scale, setScale] = useState<number | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [zoom, setZoom] = useState<"fit" | "actual">("fit");
  const containerRef = useRef<HTMLDivElement>(null);
  const trimmed = (code || "").trim();
  const { token } = theme.useToken();
  const { source, whitePanel } = useMemo(() => themedDiagram(trimmed, darkMode), [trimmed, darkMode]);
  // One config for every diagram on the page, so the order they draw in does not matter.
  const config = useMemo(
    () => ({ theme: pageDiagramTheme(darkMode), fontFamily: token.fontFamily }),
    [darkMode, token.fontFamily],
  );
  const diagramStyles = useMemo(
    () => ({
      graph: {
        height: "auto",
        border: "none",
        padding: 0,
        background: whitePanel ? "#ffffff" : "transparent",
      },
    }),
    [whitePanel],
  );

  // Draw the diagram at its real width (shrinking only to fit) and keep track of
  // how far it shrank. Mermaid renders asynchronously, so a MutationObserver
  // catches the SVG when it lands.
  useEffect(() => {
    const container = containerRef.current;
    if (mode !== "image" || !container) return;
    const measure = () => {
      const svg = container.querySelector("svg");
      setScale(diagramScale(svgNaturalSize(svg?.getAttribute("viewBox")), container.clientWidth));
    };
    const place = () => {
      const svg = container.querySelector("svg");
      if (!svg) return;
      const natural = svgNaturalSize(svg.getAttribute("viewBox"));
      if (natural) {
        svg.style.width = `${natural.width}px`;
        svg.style.maxWidth = "100%";
        svg.style.height = "auto";
      }
      measure();
    };
    place();
    const observer = new MutationObserver(place);
    observer.observe(container, { childList: true, subtree: true });
    const resize = typeof ResizeObserver === "function" ? new ResizeObserver(measure) : null;
    resize?.observe(container);
    return () => {
      observer.disconnect();
      resize?.disconnect();
    };
  }, [mode, source, config]);

  // The dialog shows a copy of the drawn diagram, in the theme it was drawn in.
  const placeExpanded = useCallback(
    (node: HTMLDivElement | null) => {
      const svg = containerRef.current?.querySelector("svg");
      if (!node || !svg) return;
      const copy = svg.cloneNode(true) as SVGSVGElement;
      const natural = svgNaturalSize(svg.getAttribute("viewBox"));
      copy.style.width = zoom === "actual" && natural ? `${natural.width}px` : "100%";
      copy.style.maxWidth = zoom === "actual" ? "none" : "100%";
      copy.style.height = "auto";
      node.replaceChildren(copy);
    },
    [zoom],
  );

  if (!trimmed) return null;
  const shrunk = mode === "image" && scale !== null && scale < MERMAID_EXPAND_BELOW;

  return (
    <div className="mermaid-block" style={{ margin: "8px 0" }}>
      <div style={{ display: "flex", justifyContent: "flex-end", alignItems: "center", gap: 6, marginBottom: 6 }}>
        {shrunk ? (
          <Button size="small" type="text" icon={<ExpandOutlined />} onClick={() => setExpanded(true)}>
            Expand
          </Button>
        ) : null}
        <Segmented
          size="small"
          options={[
            { label: "Image", value: "image" },
            { label: "Code", value: "code" },
          ]}
          value={mode}
          onChange={(v) => setMode(v as "image" | "code")}
        />
      </div>
      {mode === "image" ? (
        <div
          ref={containerRef}
          className={`mermaid-block-render ${whitePanel ? "mermaid-white-panel" : ""}`}
          title={shrunk ? "Expand diagram" : undefined}
          onClick={shrunk ? () => setExpanded(true) : undefined}
          onMouseDownCapture={(event) => event.stopPropagation()}
          style={{
            backgroundColor: whitePanel ? "#ffffff" : "transparent",
            borderRadius: whitePanel ? 6 : undefined,
            overflow: "visible",
            cursor: shrunk ? "zoom-in" : undefined,
          }}
        >
          <Mermaid header={null} config={config} actions={DIAGRAM_ACTIONS} styles={diagramStyles}>
            {source}
          </Mermaid>
        </div>
      ) : (
        <Markdown>{`\`\`\`mermaid\n${trimmed}\n\`\`\``}</Markdown>
      )}
      <Modal
        open={expanded}
        onCancel={() => setExpanded(false)}
        footer={null}
        width="90vw"
        centered
        destroyOnHidden
        title={
          <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
            <span>Diagram</span>
            <Segmented
              size="small"
              options={[
                { label: "Fit", value: "fit" },
                { label: "100%", value: "actual" },
              ]}
              value={zoom}
              onChange={(v) => setZoom(v as "fit" | "actual")}
            />
          </div>
        }
      >
        <div
          ref={placeExpanded}
          style={{
            overflow: "auto",
            maxHeight: "75vh",
            background: whitePanel ? "#ffffff" : "transparent",
            borderRadius: 6,
            padding: 12,
          }}
        />
      </Modal>
    </div>
  );
}

/**
 * Parses markdown content and renders Mermaid fenced blocks with MermaidBlock,
 * while rendering the rest with standard Markdown.
 */
export function renderMarkdownWithMermaid(
  markdown: string,
  darkMode: boolean = false,
  options?: MarkdownRenderOptions
): React.ReactNode {
  if (!markdown || typeof markdown !== "string") return <Markdown>{""}</Markdown>;

  const parts: React.ReactNode[] = [];
  const re = /```mermaid\s*\n([\s\S]*?)```/g;
  let lastIdx = 0;
  let match: RegExpExecArray | null;

  while ((match = re.exec(markdown)) !== null) {
    const start = match.index;
    const end = re.lastIndex;

    const before = markdown.slice(lastIdx, start);
    if (before.trim().length > 0) {
      parts.push(...renderTextWithArtifactMedia(before, `md:${lastIdx}`, darkMode, options));
    } else if (before.length > 0) {
      parts.push(<div key={`sp:${lastIdx}`} />);
    }

    const mermaidCode = (match[1] || "").trim();
    if (mermaidCode) {
      parts.push(<MermaidBlock key={`mm:${start}`} code={mermaidCode} darkMode={darkMode} />);
    } else {
      parts.push(<Markdown key={`md-empty:${start}`}>{"```mermaid\n\n```"}</Markdown>);
    }

    lastIdx = end;
  }

  const tail = markdown.slice(lastIdx);
  if (tail.trim().length > 0) {
    parts.push(...renderTextWithArtifactMedia(tail, `md:${lastIdx}`, darkMode, options));
  }

  if (parts.length === 0) {
    return <div>{renderTextWithArtifactMedia(markdown, "md:0", darkMode, options)}</div>;
  }

  return <div>{parts}</div>;
}
