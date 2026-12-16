/**
 * Motet - Chat Explorer - Keep running control
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     One workspace row's keep-awake in the Workspace view. A workspace
 *     pauses with its programs when the organization goes idle; its person
 *     can keep it running instead while a program runs in it.
 *
 *     - Kept running: one quiet line, "Kept running until 4:30 PM", and a
 *       Stop button.
 *     - Not kept, with a program running in a running workspace and the
 *       organization allowing it: a Keep running button whose menu offers
 *       1 hour, 4 hours, 8 hours and "Until it finishes", each held to the
 *       organization's cap (``keepRunningChoices``).
 *     - Otherwise nothing: with no program running there is nothing to keep.
 *
 * Dependencies:
 *     - Ant Design: Button, Dropdown, Typography
 *     - ../api/workspaces: keepRunningChoices and keptRunningText
 *     - @motet/client: the row's type
 *
 * Usage:
 *     <KeepRunningControl
 *       workspace={w}
 *       setting={keepAwake}
 *       busy={busy === `keep:${keyOf(w)}`}
 *       disabled={busy !== null}
 *       onKeep={(choice) => keep(w, choice)}
 *       onStop={() => stopKeeping(w)}
 *     />
 *
 * Notes:
 *     - The time is the browser's local time; a time on another day names the day.
 *     - The caller runs the request and refreshes the list; this draws and asks only.
 */
import { Button, Dropdown, Typography } from "antd";
import { type ConversationWorkspace, type KeepAwakeSetting } from "@motet/client";
import { keepRunningChoices, keptRunningText } from "../api/workspaces";

const { Text } = Typography;

export interface KeepRunningControlProps {
  workspace: Pick<ConversationWorkspace, "state" | "running" | "kept_awake_until">;
  /** The organization's setting; null while unknown, when nothing is offered. */
  setting: KeepAwakeSetting | null;
  /** This row's request is under way. */
  busy: boolean;
  /** Another request of the view is under way. */
  disabled: boolean;
  onKeep: (choice: string) => void;
  onStop: () => void;
  /** For tests: the time "today" is judged against. */
  now?: Date;
}

export function KeepRunningControl({ workspace, setting, busy, disabled, onKeep, onStop, now }: KeepRunningControlProps) {
  if (workspace.kept_awake_until) {
    return (
      <div className="panel-row-meta">
        <Text type="secondary">{keptRunningText(workspace.kept_awake_until, now)}</Text>{" "}
        <Button size="small" onClick={onStop} loading={busy} disabled={disabled && !busy}>
          Stop
        </Button>
      </div>
    );
  }
  if (!setting?.allowed || workspace.state !== "running" || workspace.running.length === 0) return null;
  const items = keepRunningChoices(setting).map(({ choice, label }) => ({ key: choice, label }));
  return (
    <div className="panel-row-meta">
      <Dropdown menu={{ items, onClick: ({ key }) => onKeep(String(key)) }} trigger={["click"]} disabled={disabled}>
        <Button size="small" loading={busy}>
          Keep running
        </Button>
      </Dropdown>
    </div>
  );
}
