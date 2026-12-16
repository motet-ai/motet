/**
 * Motet - Chat Explorer - Own Workspace Section
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The person's own workspaces in the Workspace view: workspaces kept
 *     beyond any one chat, so a repository, installed packages and build
 *     caches carry over to the next chat they are attached to.
 *
 *     - This chat: the workspace attached to the open chat (its agent runs
 *       its own code there instead of in the chat's workspace), with Reset
 *       and Detach; or a picker of the person's workspaces and Attach.
 *     - Your workspaces: each with its use, "Deleted on <date> if unused"
 *       and the days it is kept unused, the chats it is attached to, and
 *       Default (attached to new chats), Keep unused (days), Delete. New
 *       workspace makes one (name, size, days, default).
 *     Only the person attaches, resets or deletes; nothing the agent does
 *     changes which workspace a chat works in.
 *
 * Dependencies:
 *     - Ant Design: Button, Checkbox, Input, InputNumber, Popconfirm, Popover, Select, Space, Tag, Typography
 *     - @motet/client: countText
 *     - ../hooks/usePanel: PanelAct, the Workspace view's one-at-a-time actions
 *     - @motet/client: the own-workspace calls
 *     - ../api/workspaces: ownWorkspaceLabel, ownLifeText, usageText
 *
 * Usage:
 *     <OwnWorkspaceSection
 *       conversationId={conversationId}
 *       headers={headers}
 *       own={own}
 *       attachedId={attachedId}
 *       act={act}
 *       busy={busy}
 *     />
 *
 * Notes:
 *     - The parent loads the list with the chat's workspaces and passes it
 *       in; each action runs through the parent's ``act``, which reports in
 *       the view's notice and loads again, one action at a time across the
 *       whole view (``busy``).
 */
import { useState } from "react";
import { Button, Checkbox, Input, InputNumber, Popconfirm, Popover, Select, Space, Tag, Typography } from "antd";
import {
  countText, attachWorkspace, createOwnWorkspace, deleteOwnWorkspace, detachWorkspace, resetOwnWorkspace,
  updateOwnWorkspace, type OwnWorkspace, type OwnWorkspaces,
} from "@motet/client";
import { ownLifeText, ownWorkspaceLabel, usageText } from "../api/workspaces";
import type { PanelAct } from "../hooks/usePanel";

const { Text } = Typography;

export interface OwnWorkspaceSectionProps {
  conversationId: string | null;
  headers: Record<string, string>;
  own: OwnWorkspaces | null;
  /** The workspace attached to the open chat; null for none. */
  attachedId: string | null;
  /** The Workspace view's action runner: busy row, result notice, reload. */
  act: PanelAct;
  /** The key of the action running anywhere in the view; null when none. */
  busy: string | null;
}

function chatsText(w: OwnWorkspace): string | null {
  const n = w.conversations.length;
  if (n === 0) return null;
  return `Attached to ${countText(n, "chat")}`;
}

function DaysEditor({ w, max, onSave }: { w: OwnWorkspace; max: number; onSave: (days: number) => void }) {
  const [days, setDays] = useState<number>(w.retire_after_days);
  return (
    <Space direction="vertical" size={4}>
      <Text type="secondary">Days kept unused before it is deleted (1 to {max})</Text>
      <Space>
        <InputNumber min={1} max={max} value={days} onChange={(v) => setDays(Number(v) || 1)} aria-label="Days kept unused" />
        <Button size="small" type="primary" onClick={() => onSave(days)}>
          Save
        </Button>
      </Space>
    </Space>
  );
}

export function OwnWorkspaceSection({
  conversationId,
  headers,
  own,
  attachedId,
  act,
  busy,
}: OwnWorkspaceSectionProps) {
  const [picked, setPicked] = useState<string | undefined>(undefined);
  const [creating, setCreating] = useState(false);
  const [name, setName] = useState("");
  const [size, setSize] = useState("medium");
  const [days, setDays] = useState<number | null>(null);
  const [asDefault, setAsDefault] = useState(false);

  const workspaces = own?.workspaces ?? [];
  const attached = workspaces.find((w) => w.id === attachedId) ?? null;

  const create = () =>
    act(
      "create",
      async () => {
        const made = await createOwnWorkspace({ headers }, {
          name: name.trim(),
          size_class: size,
          default: asDefault,
          ...(days ? { retire_after_days: days } : {}),
        });
        if (conversationId && !attachedId) await attachWorkspace({ headers }, conversationId, made.id);
        setCreating(false);
        setName("");
        setDays(null);
        setAsDefault(false);
      },
      conversationId && !attachedId
        ? `Made ${name.trim()} and attached it to this chat.`
        : `Made ${name.trim()}.`,
      "Could not make the workspace",
    );

  return (
    <>
      <section aria-label="This chat's workspace" className="panel-section">
        <Text strong className="panel-section-title">Your workspace in this chat</Text>
        {!conversationId ? (
          <Text type="secondary">Open a chat to attach one of your workspaces to it.</Text>
        ) : attached ? (
          <ul className="panel-list">
            <li className="panel-row">
              <div className="panel-row-text">
                <span>{ownWorkspaceLabel(attached)}</span>
                <Tag className="panel-tag" color={attached.state === "running" ? "processing" : "default"}>
                  {attached.state === "running" ? "Running" : attached.state === "none" ? "Not started" : "Parked"}
                </Tag>
              </div>
              <div className="panel-row-meta">
                <Text type="secondary">
                  The agent runs its own code here, not in this chat's workspace.{" "}
                  {[usageText(attached), ownLifeText(attached)].filter(Boolean).join(" · ")}
                </Text>
              </div>
              {attached.running.length > 0 && (
                <div className="panel-row-meta">
                  <Text type="secondary">Programs: {attached.running.join(", ")}</Text>
                </div>
              )}
              <Space size={4} className="panel-row-actions">
                <Popconfirm
                  title={`Reset ${ownWorkspaceLabel(attached)}?`}
                  description="Its files, packages and programs are deleted in every chat it is attached to."
                  okText="Reset"
                  okButtonProps={{ danger: true }}
                  onConfirm={() =>
                    act("reset", () => resetOwnWorkspace({ headers }, attached.id),
                      `${ownWorkspaceLabel(attached)}: reset. Its next call starts empty.`,
                      "Could not reset the workspace")
                  }
                >
                  <Button danger size="small" type="text" loading={busy === "reset"} disabled={busy !== null}>
                    Reset
                  </Button>
                </Popconfirm>
                <Button
                  size="small"
                  type="text"
                  loading={busy === "detach"}
                  disabled={busy !== null}
                  onClick={() =>
                    void act("detach", () => detachWorkspace({ headers }, conversationId),
                      "Detached. The agent works in this chat's own workspace again.",
                      "Could not detach the workspace")
                  }
                >
                  Detach
                </Button>
              </Space>
            </li>
          </ul>
        ) : (
          <Space direction="vertical" size={4} style={{ width: "100%" }}>
            <Text type="secondary">
              Attach one of your workspaces so files and installed packages carry over from your other chats.
            </Text>
            <Space.Compact style={{ width: "100%" }}>
              <Select
                style={{ flex: 1 }}
                placeholder={workspaces.length ? "Pick a workspace" : "No workspace of yours yet"}
                value={picked}
                onChange={setPicked}
                disabled={!workspaces.length}
                options={workspaces.map((w) => ({ value: w.id, label: ownWorkspaceLabel(w) }))}
                aria-label="Your workspace to attach"
              />
              <Button
                disabled={!picked || busy !== null}
                loading={busy === "attach"}
                onClick={() =>
                  picked &&
                  void act("attach", () => attachWorkspace({ headers }, conversationId, picked),
                    "Attached. The agent runs its own code there from its next call.",
                    "Could not attach the workspace")
                }
              >
                Attach
              </Button>
            </Space.Compact>
          </Space>
        )}
      </section>

      <section aria-label="Your workspaces" className="panel-section">
        <Text strong className="panel-section-title">Your workspaces</Text>
        {workspaces.length > 0 && (
          <ul className="panel-list">
            {workspaces.map((w) => (
              <li key={w.id} className="panel-row">
                <div className="panel-row-text">
                  <span>{ownWorkspaceLabel(w)}</span>
                  {w.default && <Tag className="panel-tag" color="blue">Default</Tag>}
                </div>
                <div className="panel-row-meta">
                  <Text type="secondary">
                    {[usageText(w), ownLifeText(w), chatsText(w)].filter(Boolean).join(" · ")}
                  </Text>
                </div>
                <Space size={4} className="panel-row-actions">
                  <Button
                    size="small"
                    type="text"
                    disabled={busy !== null}
                    onClick={() =>
                      void act(`default:${w.id}`, () => updateOwnWorkspace({ headers }, w.id, { default: !w.default }),
                        w.default ? "New chats start in their own workspace." : `New chats start in ${ownWorkspaceLabel(w)}.`,
                        "Could not change the default")
                    }
                  >
                    {w.default ? "Not default" : "Make default"}
                  </Button>
                  <Popover
                    trigger="click"
                    content={
                      <DaysEditor
                        w={w}
                        max={own?.retire_after_days_max ?? w.retire_after_days}
                        onSave={(d) =>
                          void act(`days:${w.id}`, () => updateOwnWorkspace({ headers }, w.id, { retire_after_days: d }),
                            `${ownWorkspaceLabel(w)} is kept ${d} days unused.`, "Could not change the days")
                        }
                      />
                    }
                  >
                    <Button size="small" type="text" disabled={busy !== null}>
                      Keep unused…
                    </Button>
                  </Popover>
                  <Popconfirm
                    title={`Delete ${ownWorkspaceLabel(w)}?`}
                    description="Its files, packages and programs are deleted, and every chat it is attached to goes back to its own workspace."
                    okText="Delete"
                    okButtonProps={{ danger: true }}
                    onConfirm={() =>
                      act(`delete:${w.id}`, () => deleteOwnWorkspace({ headers }, w.id),
                        `Deleted ${ownWorkspaceLabel(w)}.`, "Could not delete the workspace")
                    }
                  >
                    <Button danger size="small" type="text" loading={busy === `delete:${w.id}`} disabled={busy !== null}>
                      Delete
                    </Button>
                  </Popconfirm>
                </Space>
              </li>
            ))}
          </ul>
        )}
        {creating ? (
          <Space direction="vertical" size={6} style={{ width: "100%" }}>
            <Input
              placeholder="Name, such as my-app"
              maxLength={64}
              value={name}
              onChange={(e) => setName(e.target.value)}
              aria-label="Workspace name"
            />
            <Select
              value={size}
              onChange={setSize}
              aria-label="Workspace size"
              options={Object.entries(own?.sizes ?? { medium: "" }).map(([k, v]) => ({
                value: k,
                label: v ? `${k[0].toUpperCase()}${k.slice(1)}: ${v}` : k,
              }))}
            />
            <Space>
              <Text type="secondary">Kept unused</Text>
              <InputNumber
                min={1}
                max={own?.retire_after_days_max}
                placeholder={String(own?.retire_after_days_default ?? 90)}
                value={days}
                onChange={(v) => setDays(v == null ? null : Number(v))}
                aria-label="Days kept unused"
              />
              <Text type="secondary">days</Text>
            </Space>
            <Checkbox checked={asDefault} onChange={(e) => setAsDefault(e.target.checked)}>
              Use for my new chats
            </Checkbox>
            <Space>
              <Button type="primary" size="small" disabled={!name.trim() || busy !== null} loading={busy === "create"}
                onClick={() => void create()}>
                Make workspace
              </Button>
              <Button size="small" onClick={() => setCreating(false)}>
                Cancel
              </Button>
            </Space>
          </Space>
        ) : (
          <Button size="small" onClick={() => setCreating(true)} disabled={busy !== null}>
            New workspace…
          </Button>
        )}
      </section>
    </>
  );
}
