/**
 * Motet - Chat Explorer - Files Panel
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     The person's Files view in the right rail, titled with the project, that
 *     lists every file the agent can use for them there in one list, newest
 *     first (``fileRows``): their uploads, the files their chats made and
 *     the files other people shared with the project.
 *
 *     - A row of privacy tags at the top (file sharing, admin access, the
 *       oversight that applies), each sentence on hover (``PrivacyTags``).
 *     - A filter: All, Mine (your own, shared or not), Project (every file
 *       shared with the project, yours and other people's), each with its
 *       count.
 *     - Each row: an icon for where it came from (a paperclip for an
 *       upload, a chat bubble for a file made in a chat), its name, a badge
 *       ("Shared" on the person's own shared file, "From <name>" on another
 *       person's), a detail line (kind, pages or where it came from, date,
 *       "not searchable yet" for an upload still indexing), Open, Share with
 *       project / Stop sharing as the project's setting allows (sharing asks
 *       first), and Delete on the person's own files.
 *     - The ⋯ menu: "Delete files from chats…" (a confirmation counts them
 *       and the shared ones) and "Delete all my files…" (uploads and files
 *       from chats; counts them and asks for DELETE typed). Other people's
 *       files and the chats themselves are never deleted.
 *
 * Dependencies:
 *     - Ant Design: Button, Dropdown, Empty, Flex, Input, Modal, Segmented, Spin, Tag, Tooltip, Typography
 *     - @ant-design/icons: action icons
 *     - @motet/ui-common: error normalization
 *     - @motet/client: the files calls and openFileInNewTab
 *     - ../api/fileRows: the one list, its filters and the delete-all counts
 *     - ./TurnErrorNotice: error notices with Retry
 *     - ./PanelNotice: the result line for the last action
 *     - ./PrivacyNotice: the privacy tags
 *     - ./RailView: the rail view frame
 *
 * Usage:
 *     <FilesPanel
 *       open={railOpen && railView === "files"}
 *       headers={buildRequestHeaders(requestAuth)}
 *       scopeKey={requestProjectId ?? ""}
 *       projectLabel="Sales"
 *     />
 *
 * Notes:
 *     - Files reload when the view starts showing and when ``scopeKey`` (the
 *       project) changes while it is open.
 *     - Results and failures of each action are announced in a polite live
 *       region at the top of the panel; the rows use the panel list styles
 *       (``panel-*``) the Memory panel shares.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button, Dropdown, Empty, Flex, Input, Modal, Segmented, Space, Spin, Tag, Tooltip, Typography } from "antd";
import type { MenuProps } from "antd";
import {
  DeleteOutlined,
  EllipsisOutlined,
  ExportOutlined,
  MessageOutlined,
  PaperClipOutlined,
  ReloadOutlined,
  ShareAltOutlined,
  StopOutlined,
} from "@ant-design/icons";
import {
  chatTurnErrorFromUnknown, type ChatTurnError, deleteAllFiles, deleteChatFiles, deleteFile, fileDownloadPath,
  listFiles, openFileInNewTab, shareFile, type PersonFilesResponse,
} from "@motet/client";
import {
  fileRows, filesCount, filterCounts, filterRows, ownCounts, type FileFilter, type FileRow,
} from "../api/fileRows";
import { TurnErrorNotice } from "./TurnErrorNotice";
import { PanelNotice, type Notice } from "./PanelNotice";
import { PrivacyTags, usePrivacyNotice } from "./PrivacyNotice";
import { RailView } from "./RailView";

const { Text, Paragraph } = Typography;

export interface FilesPanelProps {
  /** True while the view is showing in the rail; it loads then. */
  open: boolean;
  /** Request headers (auth and X-Project-Id) the rest of Chat Explorer sends. */
  headers: Record<string, string>;
  /** Changes when the project changes; the panel reloads. */
  scopeKey: string;
  /** Project name to show, when the person has more than one project. */
  projectLabel?: string | null;
}


/** ``busyId`` while a delete-all runs. */
const DELETE_ALL = "delete-all";
/** What the person types to confirm deleting every file of theirs. */
const DELETE_ALL_WORD = "DELETE";

const FILTER_LABELS: Record<FileFilter, string> = { all: "All", mine: "Mine", project: "Project" };

const EMPTY_TEXT: Record<FileFilter, string> = {
  all: "Attach a file to a message, or ask me to make one, and it appears here.",
  mine: "You have no files here yet.",
  project: "No files are shared with this project yet.",
};

export function FilesPanel({ open, headers, scopeKey, projectLabel }: FilesPanelProps) {
  const [listing, setListing] = useState<PersonFilesResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<ChatTurnError | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [filter, setFilter] = useState<FileFilter>("all");
  const [confirmingAll, setConfirmingAll] = useState(false);
  const [typed, setTyped] = useState("");
  const [modal, modalContext] = Modal.useModal();
  const headersRef = useRef(headers);
  headersRef.current = headers;
  const loadSeq = useRef(0);

  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    setLoading(true);
    setLoadError(null);
    try {
      const res = await listFiles({ headers: headersRef.current });
      if (seq !== loadSeq.current) return;
      setListing(res);
    } catch (error) {
      if (seq !== loadSeq.current) return;
      setLoadError(chatTurnErrorFromUnknown(error));
    } finally {
      if (seq === loadSeq.current) setLoading(false);
    }
  }, []);

  // A new project is a different set of files: drop what was shown and reload.
  useEffect(() => {
    setListing(null);
    setNotice(null);
  }, [scopeKey]);

  useEffect(() => {
    if (!open) return;
    setNotice(null);
    void load();
  }, [open, scopeKey, load]);

  const rows = useMemo(() => fileRows(listing), [listing]);
  const shown = useMemo(() => filterRows(rows, filter), [rows, filter]);
  const counts = filterCounts(rows);
  const own = ownCounts(rows);
  const privacy = usePrivacyNotice(headers, scopeKey, open);

  const fail = (text: string, error: unknown) => setNotice({ kind: "error", text, error: chatTurnErrorFromUnknown(error) });

  const handleOpen = async (file: FileRow) => {
    try {
      await openFileInNewTab({ headers: headersRef.current }, fileDownloadPath(file.artifact_id), { file: file.file });
    } catch (error) {
      fail(`${file.file} could not be opened.`, error);
    }
  };

  const doShare = async (file: FileRow, shared: boolean) => {
    setBusyId(file.artifact_id);
    setNotice(null);
    try {
      await shareFile({ headers: headersRef.current }, file.artifact_id, shared);
      setNotice({
        kind: "success",
        text: shared
          ? `${file.file} is shared with the project.`
          : `${file.file} is no longer shared; only you can use it.`,
      });
      await load();
    } catch (error) {
      fail(shared ? "That file could not be shared." : "That file could not be unshared.", error);
    } finally {
      setBusyId(null);
    }
  };

  const handleShare = (file: FileRow) => {
    void modal.confirm({
      title: "Share with the project?",
      okText: "Share",
      cancelText: "Cancel",
      content: (
        <Paragraph style={{ marginBottom: 0 }}>
          Everyone in {projectLabel || "this project"} will be able to read <Text strong>{file.file}</Text>, and
          their agents will use it in their chats. You can stop sharing it at any time.
        </Paragraph>
      ),
      onOk: () => doShare(file, true),
    });
  };

  const doDelete = async (file: FileRow) => {
    setBusyId(file.artifact_id);
    setNotice(null);
    try {
      await deleteFile({ headers: headersRef.current }, file.artifact_id);
      setNotice({ kind: "success", text: `${file.file} is deleted.` });
      await load();
    } catch (error) {
      fail("That file could not be deleted.", error);
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = (file: FileRow) => {
    void modal.confirm({
      title: "Delete this file?",
      okText: "Delete",
      okButtonProps: { danger: true },
      cancelText: "Cancel",
      content: (
        <Paragraph style={{ marginBottom: 0 }}>
          <Text strong>{file.file}</Text> will be removed{file.shared ? " for everyone in the project" : ""}, and the
          agent won't find it any more. Your conversations stay as they are. This cannot be undone.
        </Paragraph>
      ),
      onOk: () => doDelete(file),
    });
  };

  const doDeleteAll = async (which: "chats" | "all") => {
    setBusyId(DELETE_ALL);
    setNotice(null);
    try {
      const access = { headers: headersRef.current };
      const res = which === "chats" ? await deleteChatFiles(access) : await deleteAllFiles(access);
      setNotice(
        res.failed_count
          ? { kind: "error", text: `${filesCount(res.deleted_count)} deleted; ${res.failed_count} could not be deleted.` }
          : { kind: "success", text: `${filesCount(res.deleted_count)} deleted.` },
      );
      setConfirmingAll(false);
      await load();
    } catch (error) {
      fail("Your files could not be deleted.", error);
    } finally {
      setBusyId(null);
    }
  };

  const handleDeleteChatFiles = () => {
    const shared = rows.filter((r) => r.owned && r.origin === "chat" && r.shared).length;
    void modal.confirm({
      title: "Delete the files from your chats?",
      okText: "Delete",
      okButtonProps: { danger: true },
      cancelText: "Cancel",
      content: (
        <Paragraph style={{ marginBottom: 0 }}>
          {filesCount(own.chats)} I made in your chats will be deleted
          {shared ? `, ${shared} of them shared with the project and removed for everyone` : ""}. Your chats and the
          files you uploaded stay. This cannot be undone.
        </Paragraph>
      ),
      onOk: () => doDeleteAll("chats"),
    });
  };

  const menuItems: MenuProps["items"] = [
    { key: "chats", label: "Delete files from chats…", danger: true, disabled: own.chats === 0 },
    { key: "all", label: "Delete all my files…", danger: true, disabled: own.uploads + own.chats === 0 },
  ];
  const onMenu: MenuProps["onClick"] = ({ key }) => {
    if (key === "chats") handleDeleteChatFiles();
    if (key === "all") {
      setTyped("");
      setConfirmingAll(true);
    }
  };

  const renderRow = (file: FileRow) => {
    const busy = busyId === file.artifact_id;
    const fromChat = file.origin === "chat";
    return (
      <li key={file.artifact_id} className="panel-row files-file">
        <div className="panel-row-text">
          <Tooltip title={fromChat ? "Made in a chat" : "Uploaded"}>
            <span className="files-origin" aria-label={fromChat ? "Made in a chat" : "Uploaded"} role="img">
              {fromChat ? <MessageOutlined /> : <PaperClipOutlined />}
            </span>
          </Tooltip>
          <span>{file.file}</span>
          {file.badge ? (
            <Tag className="panel-tag" color={file.owned ? "blue" : "green"}>
              {file.badge}
            </Tag>
          ) : null}
        </div>
        <div className="panel-row-meta">
          <Text type="secondary">{file.details}</Text>
        </div>
        <Space size="small" className="panel-row-actions" wrap>
          <Button size="small" icon={<ExportOutlined />} onClick={() => void handleOpen(file)}>
            Open
          </Button>
          {file.can_share ? (
            <Button size="small" icon={<ShareAltOutlined />} loading={busy} onClick={() => handleShare(file)}>
              Share with project
            </Button>
          ) : null}
          {file.can_unshare ? (
            <Button size="small" icon={<StopOutlined />} loading={busy} onClick={() => void doShare(file, false)}>
              Stop sharing
            </Button>
          ) : null}
          {file.owned ? (
            <Tooltip title="Delete">
              <Button
                size="small"
                type="text"
                danger
                icon={<DeleteOutlined />}
                disabled={busy}
                onClick={() => handleDelete(file)}
                aria-label={`Delete ${file.file}`}
              />
            </Tooltip>
          ) : null}
        </Space>
      </li>
    );
  };

  return (
    <RailView
      title={projectLabel ? `Files · ${projectLabel}` : "Files"}
      extra={
        <Space size={0}>
          <Button
            size="small"
            type="text"
            icon={<ReloadOutlined />}
            onClick={() => void load()}
            loading={loading && listing !== null}
            aria-label="Reload files"
            title="Reload"
          />
          <Dropdown menu={{ items: menuItems, onClick: onMenu }} trigger={["click"]} disabled={listing === null}>
            <Button
              size="small"
              type="text"
              icon={<EllipsisOutlined />}
              loading={busyId === DELETE_ALL}
              aria-label="More file actions"
            />
          </Dropdown>
        </Space>
      }
    >
      {modalContext}
      <PrivacyTags notice={privacy} />

      <PanelNotice notice={notice} />

      {loadError ? (
        <TurnErrorNotice
          error={loadError}
          title="Your files could not be loaded"
          onRetry={() => void load()}
          retryLabel="Retry loading your files"
          alwaysOfferRetry
          style={{ marginBottom: 12 }}
        />
      ) : null}

      {listing === null && loading ? (
        <Flex justify="center" style={{ padding: 32 }}>
          <Spin aria-label="Loading your files" />
        </Flex>
      ) : null}

      {listing !== null ? (
        <section aria-label="Files">
          <Segmented<FileFilter>
            block
            size="small"
            value={filter}
            onChange={setFilter}
            options={(Object.keys(FILTER_LABELS) as FileFilter[]).map((f) => ({
              value: f,
              label: `${FILTER_LABELS[f]} (${counts[f]})`,
            }))}
            style={{ marginBottom: 8 }}
          />
          {shown.length === 0 ? (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={
                <Paragraph type="secondary" style={{ marginBottom: 0 }}>
                  {EMPTY_TEXT[filter]}
                </Paragraph>
              }
            />
          ) : (
            <ul className="panel-list" aria-label={FILTER_LABELS[filter]}>
              {shown.map(renderRow)}
            </ul>
          )}
        </section>
      ) : null}

      <Modal
        open={confirmingAll}
        title="Delete all your files?"
        okText="Delete all"
        okButtonProps={{ danger: true, disabled: typed.trim() !== DELETE_ALL_WORD, loading: busyId === DELETE_ALL }}
        onOk={() => void doDeleteAll("all")}
        onCancel={() => setConfirmingAll(false)}
        destroyOnHidden
      >
        <Paragraph>
          {filesCount(own.uploads)} you uploaded and {filesCount(own.chats)} from your chats will be deleted
          {own.shared ? `; ${own.shared} of them are shared with the project and are removed for everyone` : ""}. The
          agent won't find them any more. Your chats stay, and files other people shared stay. This cannot be undone.
        </Paragraph>
        <Text>
          Type <Text strong>{DELETE_ALL_WORD}</Text> to confirm.
        </Text>
        <Input
          autoFocus
          aria-label={`Type ${DELETE_ALL_WORD} to confirm`}
          value={typed}
          onChange={(e) => setTyped(e.target.value)}
          onPressEnter={() => {
            if (typed.trim() === DELETE_ALL_WORD) void doDeleteAll("all");
          }}
        />
      </Modal>
    </RailView>
  );
}
