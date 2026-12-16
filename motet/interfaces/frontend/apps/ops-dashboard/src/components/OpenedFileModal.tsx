/**
 * Motet - Ops Dashboard - Opened file
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     The dialog that shows a file an admin opened (POST
 *     /api/v1/artifacts/{id}/open): its owner, what the open was recorded
 *     on (the caller's own file, a project share, a case or a reason), its
 *     type, size and upload date, how long the content link is good for,
 *     a preview (image, video, audio, PDF or text up to 500 KB) and a
 *     download. Manage › Artifacts and a search inside a case on the Cases
 *     page open files through it.
 *
 * Dependencies:
 *     - antd: Modal, Descriptions and the preview elements
 *     - ../api/peopleFiles: the open response, previewKind, formatBytes, openedFileName
 *     - ../api/accessRows: the basis in words
 *
 * Usage:
 *     <OpenedFileModal opened={{ ownerId, response }} labels={principals} onClose={() => setOpened(null)} />
 *
 * Notes:
 *     - The content link lives only in the caller's state; closing the
 *       dialog drops it, and nothing is cached.
 */
import { useEffect, useState } from "react";
import { Alert, Button, Descriptions, Modal, Space, Spin, Typography, theme } from "antd";
import { DownloadOutlined } from "@ant-design/icons";
import { accessBasisLabel } from "../api/accessRows";
import { formatBytes, openedFileName, previewKind, type FileOpenResponse } from "../api/peopleFiles";
import type { PrincipalLabels } from "../api/principals";
import { PrincipalName } from "./PrincipalName";

const { Text } = Typography;

const TEXT_PREVIEW_MAX_BYTES = 512_000;

export interface OpenedFile {
  ownerId: string;
  response: FileOpenResponse;
}

function uploadedAt(seconds: number): string {
  return seconds ? new Date(seconds * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "—";
}

interface OpenedFileModalProps {
  opened: OpenedFile | null;
  labels: PrincipalLabels;
  onClose: () => void;
}

export function OpenedFileModal({ opened, labels, onClose }: OpenedFileModalProps) {
  const { token } = theme.useToken();
  const [text, setText] = useState<string | null>(null);
  const [textError, setTextError] = useState<string | null>(null);
  const meta = opened?.response.metadata;
  const kind = previewKind(meta?.content_type);
  const url = opened?.response.content_url ?? "";
  const name = meta ? openedFileName(meta) : "";

  useEffect(() => {
    setText(null);
    setTextError(null);
    if (!opened || kind !== "text" || (meta?.bytes ?? 0) > TEXT_PREVIEW_MAX_BYTES) return;
    let cancelled = false;
    fetch(url)
      .then((response) => (response.ok ? response.text() : Promise.reject(new Error(`${response.status} ${response.statusText}`))))
      .then((body) => {
        if (!cancelled) setText(body);
      })
      .catch((err: Error) => {
        if (!cancelled) setTextError(err.message);
      });
    return () => {
      cancelled = true;
    };
  }, [opened, kind, url, meta?.bytes]);

  const basis = opened?.response.basis;
  return (
    <Modal
      open={Boolean(opened)}
      title={name}
      onCancel={onClose}
      width={kind === "image" || kind === "video" || kind === "pdf" ? "80vw" : 760}
      footer={
        opened ? (
          <Space>
            <Button icon={<DownloadOutlined />} href={url} download={name}>
              Download
            </Button>
            <Button type="primary" onClick={onClose}>
              Close
            </Button>
          </Space>
        ) : null
      }
      destroyOnHidden
    >
      {opened && meta ? (
        <Space orientation="vertical" size={12} style={{ width: "100%" }}>
          <Descriptions size="small" column={2} bordered>
            <Descriptions.Item label="Owner">
              <PrincipalName id={opened.ownerId} labels={labels} />
            </Descriptions.Item>
            <Descriptions.Item label="Opened on">
              {basis === "owner" ? "Your file" : accessBasisLabel(basis)}
            </Descriptions.Item>
            <Descriptions.Item label="Type">{meta.content_type}</Descriptions.Item>
            <Descriptions.Item label="Size">{formatBytes(meta.bytes)}</Descriptions.Item>
            <Descriptions.Item label="Uploaded">{uploadedAt(meta.created_at)}</Descriptions.Item>
            <Descriptions.Item label="Link">
              good for {Math.max(1, Math.round(opened.response.expires_in / 60))} min
            </Descriptions.Item>
          </Descriptions>
          {kind === "image" ? (
            <img src={url} alt={name} style={{ display: "block", maxWidth: "100%", maxHeight: "65vh", margin: "0 auto" }} />
          ) : kind === "video" ? (
            <video src={url} controls style={{ display: "block", maxWidth: "100%", maxHeight: "65vh", margin: "0 auto" }} />
          ) : kind === "audio" ? (
            <audio src={url} controls style={{ width: "100%" }} />
          ) : kind === "pdf" ? (
            <iframe title={name} src={url} style={{ width: "100%", height: "65vh", border: 0 }} />
          ) : kind === "text" && (meta.bytes ?? 0) <= TEXT_PREVIEW_MAX_BYTES ? (
            textError ? (
              <Alert type="error" showIcon title="The preview could not be loaded" description={textError} />
            ) : text === null ? (
              <Spin />
            ) : (
              <pre
                style={{
                  margin: 0,
                  maxHeight: "60vh",
                  overflow: "auto",
                  fontSize: 12,
                  background: token.colorFillSecondary,
                  padding: 12,
                  borderRadius: 4,
                  whiteSpace: "pre-wrap",
                }}
              >
                {text}
              </pre>
            )
          ) : (
            <Text type="secondary">No preview for this kind of file. Use Download.</Text>
          )}
        </Space>
      ) : null}
    </Modal>
  );
}
