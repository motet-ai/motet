/**
 * Motet - Chat Explorer - Schedule Accounts
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The accounts of one schedule's row under Automations, drawn from
 *     what the schedule listing sends (``scheduleAccounts``): code in a
 *     scheduled run uses none of the person's accounts until they allow
 *     that schedule. Each account is one line: its name, what it needs at
 *     a glance, an info icon with the line in full, and its buttons.
 *
 *     - Allowed: its level as a pill, then the other level ("Make it read
 *       only", or "Allow read and write", which asks first) and Remove.
 *     - Needs the person's OK (never allowed, switched off, a run that
 *       was refused it, said with when it ran): Read only and Read and
 *       write (which asks first, and says nobody watches a run).
 *     - Changed since the person allowed it (what it runs, or where the
 *       organization's service sends it): never shown as allowed; it says
 *       so, and the same two buttons allow it again for what it runs now.
 *     - Not allowed by the organization: it says so, with the
 *       organization's words behind the info icon, and no button.
 *
 * Dependencies:
 *     - Ant Design: Button, Popconfirm, Space, Tag, Typography
 *     - @motet/client: the wording (SCHEDULE_LEVEL_BUTTONS, SCHEDULE_WRITE_WARNING, levelChange, accessWords)
 *     - @motet/ui-common/components/lockbox: InfoTip
 *
 * Usage:
 *     <ScheduleAccounts rows={scheduleAccounts(schedule, ranAtText)} busy={busy}
 *                       onSet={(row, on, access) => setAccount(schedule, row, on, access)} />
 *
 * Notes:
 *     - The buttons write the schedule's own use through the Lockbox's
 *       route, the one the card writes; only the schedule's creator gets
 *       rows (the server sends none for anyone else's schedule).
 */
import { Button, Popconfirm, Space, Tag, Typography } from "antd";
import {
  ALLOW_AT, SCHEDULE_LEVEL_BUTTONS, SCHEDULE_WRITE_WARNING, accessWords, levelChange, scheduleChangedWhy,
  type ScheduleAccountRow, type AccessLevel,
} from "@motet/client";
import { InfoTip } from "@motet/ui-common/components/lockbox";

const { Text } = Typography;

export interface ScheduleAccountsProps {
  /** The schedule's accounts, in words (``scheduleAccounts``). */
  rows: ScheduleAccountRow[];
  /** The action running in the panel, if any: every button waits for it. */
  busy: string | null;
  /** Allow the schedule at a level, or stop that. */
  onSet: (row: ScheduleAccountRow, on: boolean, access?: AccessLevel) => void;
}

/** A line's words for its info icon: a program's name written as code (`gh`) reads as plain text there. */
const plain = (text: string) => text.replace(/`([^`]+)`/g, "$1");

export function ScheduleAccounts({ rows, busy, onSet }: ScheduleAccountsProps) {
  return (
    <>
      {rows.map((row) => {
        const change = levelChange(row.access);
        const changed = row.status === "changed";
        const raise = (label: string, plain = true) => (
          <Popconfirm
            title={`Let this schedule's runs read and write at ${row.title} as you?`}
            description={changed ? `${scheduleChangedWhy(row)} ${SCHEDULE_WRITE_WARNING}` : SCHEDULE_WRITE_WARNING}
            okText={ALLOW_AT.write}
            onConfirm={() => onSet(row, true, "write")}
          >
            <Button size="small" type={plain ? "text" : "default"} disabled={busy !== null}>{label}</Button>
          </Popconfirm>
        );
        const asks = row.status !== "allowed" && row.status !== "not_allowed";
        return (
          <div key={row.entry} className="panel-row-meta schedule-account" data-account={row.entry}
            data-status={row.status}>
            <Space size={6} wrap>
              <Text>{row.title}</Text>
              {row.status === "allowed" ? (
                <Tag color={row.access === "write" ? "orange" : "blue"} style={{ marginInlineEnd: 0 }}>
                  {accessWords(row.access)}
                </Tag>
              ) : (
                <Text type={asks ? "warning" : "secondary"} style={{ fontSize: 12 }}>{row.label}</Text>
              )}
              <InfoTip text={plain(row.line)} />
            </Space>
            {row.status === "not_allowed" ? null : (
              <Space size={4} wrap>
                {row.status === "allowed" ? (
                  <>
                    {change.access === "write" ? raise(change.label) : (
                      <Button size="small" type="text" disabled={busy !== null}
                        onClick={() => onSet(row, true, change.access)}>
                        {change.label}
                      </Button>
                    )}
                    <Button size="small" type="text" danger disabled={busy !== null} onClick={() => onSet(row, false)}>
                      Remove
                    </Button>
                  </>
                ) : (
                  <>
                    <Button size="small" disabled={busy !== null} onClick={() => onSet(row, true, "read")}>
                      {SCHEDULE_LEVEL_BUTTONS.read}
                    </Button>
                    {raise(SCHEDULE_LEVEL_BUTTONS.write, false)}
                  </>
                )}
              </Space>
            )}
          </div>
        );
      })}
    </>
  );
}
