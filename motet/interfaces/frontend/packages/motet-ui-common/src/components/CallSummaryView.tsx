/**
 * Motet - A waiting call in words
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     How an approval shows a call: the server's title for it, its labelled
 *     lines (what runs, when and how often, or each argument), and what the
 *     screen adds under "Details". Chat Explorer's approval card and Manage's
 *     review draw the same component.
 *
 *     - ``LabelledLine``: "Name: value" on one line; a value with line breaks
 *       as a ruled block under its name, so it cannot pose as another line.
 *     - ``CallSummaryView``: title, lines, an optional note, then "Details".
 *
 * Usage:
 *     <CallSummaryView summary={call.summary}>{rawArguments}</CallSummaryView>
 */
import type { ReactNode } from "react";
import { Typography } from "antd";
import { summaryLineText, type ApprovalSummary } from "@motet/client";

const WRAP = { whiteSpace: "pre-wrap", wordBreak: "break-word" } as const;

export function LabelledLine({ name, text }: { name: string; text: string }) {
  const block = text.includes("\n");
  return (
    <div>
      <Typography.Text type="secondary">{name}: </Typography.Text>
      {block ? (
        <div style={{ ...WRAP, borderLeft: "2px solid rgba(128, 128, 128, 0.45)", paddingLeft: 8, marginLeft: 2,
          maxHeight: 240, overflow: "auto" }}>
          <Typography.Text>{text}</Typography.Text>
        </div>
      ) : (
        <Typography.Text style={WRAP}>{text}</Typography.Text>
      )}
    </div>
  );
}

export interface CallSummaryViewProps {
  summary: ApprovalSummary;
  /** Shown between the lines and "Details". */
  note?: ReactNode;
  /** What "Details" holds: the call's tool and arguments as written. */
  children: ReactNode;
}

export function CallSummaryView({ summary, note, children }: CallSummaryViewProps) {
  return (
    <div>
      <Typography.Text strong>{summary.title}</Typography.Text>
      {summary.lines.map((line, index) => (
        <LabelledLine key={index} name={line.label} text={summaryLineText(line)} />
      ))}
      {note}
      <details style={{ marginTop: 4 }}>
        <summary style={{ cursor: "pointer" }}>Details</summary>
        {children}
      </details>
    </div>
  );
}
