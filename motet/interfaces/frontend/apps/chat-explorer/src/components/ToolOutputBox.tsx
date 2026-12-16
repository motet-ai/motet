/**
 * Motet - Chat Explorer - Tool Output Box
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-28
 *
 * Description:
 *     The small scrolling window under a tool's step line in the reasoning
 *     panel: what a command printed, streamed while it runs (``tool_output``
 *     frames) and, after a reload, the end of it the turn stored. While new
 *     output arrives it stays scrolled to the bottom, unless the person has
 *     scrolled up to read, and it says when earlier output was not kept.
 *
 * Dependencies:
 *     - React: the scroll position ref and layout effect
 *     - Ant Design theme tokens: colors and the code font for light and dark mode
 *
 * Usage:
 *     <ToolOutputBox output={line.output} clipped={line.outputClipped} />
 *
 * Notes:
 *     - About ten lines tall; the window scrolls, the panel does not grow.
 *     - "Following" means the bottom was in view before the update.
 */
import { useLayoutEffect, useRef } from "react";
import { theme } from "antd";

/** How close to the bottom (px) still counts as following the output. */
const FOLLOW_SLACK_PX = 8;

export function ToolOutputBox({ output, clipped }: { output: string; clipped?: boolean }) {
  const { token } = theme.useToken();
  const ref = useRef<HTMLPreElement>(null);
  const following = useRef(true);

  useLayoutEffect(() => {
    const el = ref.current;
    if (el && following.current) el.scrollTop = el.scrollHeight;
  }, [output]);

  const onScroll = () => {
    const el = ref.current;
    if (el) following.current = el.scrollHeight - el.scrollTop - el.clientHeight <= FOLLOW_SLACK_PX;
  };

  return (
    <pre
      ref={ref}
      onScroll={onScroll}
      aria-label="Tool output"
      style={{
        maxHeight: "12em",
        overflow: "auto",
        margin: "4px 0 0",
        padding: "6px 8px",
        fontFamily: token.fontFamilyCode,
        fontSize: 11,
        lineHeight: 1.4,
        whiteSpace: "pre-wrap",
        wordBreak: "break-word",
        color: token.colorText,
        background: token.colorFillTertiary,
        borderRadius: token.borderRadiusSM,
      }}
    >
      {clipped ? <span style={{ color: token.colorTextTertiary }}>… earlier output not kept …{"\n"}</span> : null}
      {output}
    </pre>
  );
}
