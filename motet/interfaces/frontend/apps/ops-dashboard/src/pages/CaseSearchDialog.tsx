/**
 * Motet - Ops Dashboard - Search inside a case
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     The Search dialog of an open case on Manage › Cases, for its holder
 *     (POST /api/v1/cases/{id}/search). Type what to find and choose Files
 *     or Conversations; the API records the query for each person the case
 *     covers before it searches them, then answers with the files that
 *     matched (name, owner, the pages) or the conversations (owner, the
 *     days), never a snippet, a passage or a title.
 *
 *     Each result has Open: a file opens through POST
 *     /api/v1/artifacts/{id}/open, a conversation through POST
 *     /api/v1/conversations/{id}/admin-open, inside the case, so no reason
 *     is asked; each open writes its own access row under the case. The
 *     file shows in ``OpenedFileModal``, the conversation in
 *     ``ConversationTranscriptDrawer``.
 *
 * Dependencies:
 *     - @tanstack/react-query: the search and the opens
 *     - ../api/cases: searchCase and the search rules
 *     - ../api/peopleFiles: openPersonFile
 *     - ../api/conversations: adminOpenConversation
 *
 * Usage:
 *     <CaseSearchDialog target={caseView} scope={caseScope} onClose={() => setSearching(null)} />
 *
 * Notes:
 *     - Results and opened content live only in this dialog's state.
 *     - Results open in the case's own project for a project case, else in
 *       the page's (``caseSearchScope``).
 */
import { useState } from "react";
import { Alert, Button, Empty, Input, List, Modal, Segmented, Space, Tag, Typography } from "antd";
import { EyeOutlined, FileOutlined, MessageOutlined, SearchOutlined } from "@ant-design/icons";
import { useMutation } from "@tanstack/react-query";
import { message } from "../antdApp";
import type { Scope } from "../hooks/useScope";
import {
  CASE_SEARCH_KINDS,
  CASE_SEARCH_QUERY_MAX,
  caseSearchBody,
  caseSearchProblem,
  caseSearchRows,
  caseSearchScope,
  caseSearchSummary,
  pagesText,
  searchCase,
  type CaseSearchKind,
  type CaseSearchResponse,
  type CaseSearchRow,
  type CaseView,
} from "../api/cases";
import { openPersonFile } from "../api/peopleFiles";
import { adminOpenConversation, type AdminConversationResponse } from "../api/conversations";
import { principalText } from "../api/principals";
import { PrincipalName } from "../components/PrincipalName";
import { OpenedFileModal, type OpenedFile } from "../components/OpenedFileModal";
import { ConversationTranscriptDrawer } from "../components/ConversationTranscriptDrawer";

const { Paragraph, Text } = Typography;

interface CaseSearchDialogProps {
  target: CaseView | null;
  scope: Scope;
  onClose: () => void;
}

function day(value: string): string {
  const date = new Date(`${value}T00:00:00`);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleDateString(undefined, { dateStyle: "medium" });
}

export function CaseSearchDialog({ target, scope, onClose }: CaseSearchDialogProps) {
  const [query, setQuery] = useState("");
  const [kind, setKind] = useState<CaseSearchKind>("files");
  const [result, setResult] = useState<CaseSearchResponse | null>(null);
  const [openedFile, setOpenedFile] = useState<OpenedFile | null>(null);
  const [openedConversation, setOpenedConversation] = useState<AdminConversationResponse | null>(null);
  const openScope = target ? caseSearchScope(target, scope) : scope;
  const problem = caseSearchProblem(query);

  const search = useMutation({
    mutationFn: () => searchCase(scope, target?.case_id ?? "", caseSearchBody(query, kind)),
    onSuccess: (response) => setResult(response),
  });

  const open = useMutation({
    mutationFn: async (row: CaseSearchRow) => {
      if (row.kind === "files") {
        return { row, file: await openPersonFile(openScope, row.id, {}) };
      }
      return { row, conversation: await adminOpenConversation(openScope, row.id, {}) };
    },
    onSuccess: (opened) => {
      if (opened.file) setOpenedFile({ ownerId: opened.row.ownerId, response: opened.file });
      if (opened.conversation) setOpenedConversation(opened.conversation);
    },
    onError: (err: Error) => message.error(`Nothing was opened: ${err.message}`),
  });

  const close = () => {
    search.reset();
    open.reset();
    setResult(null);
    setQuery("");
    onClose();
  };

  const labels = result?.principals ?? {};
  const rows = result ? caseSearchRows(result) : [];
  const covered = target?.people.length
    ? `the ${target.people.length === 1 ? "person" : `${target.people.length} people`} it covers`
    : "everyone in its project";

  return (
    <>
      <Modal
        open={Boolean(target)}
        title={target ? `Search inside "${target.name}"` : "Search"}
        onCancel={close}
        footer={<Button onClick={close}>Close</Button>}
        width={760}
        destroyOnHidden
      >
        <Space orientation="vertical" size={12} style={{ width: "100%" }}>
          <Paragraph type="secondary" style={{ margin: 0 }}>
            Searches what {covered} wrote and stored. Your query is recorded in Audit under this case, once for each
            person searched, before the search runs. Results name the file and the pages that matched, or the
            conversation and the days; what they say shows only when you open one, which is recorded under the case
            too.
          </Paragraph>
          <Segmented
            value={kind}
            onChange={(value) => {
              setKind(value as CaseSearchKind);
              setResult(null);
            }}
            options={CASE_SEARCH_KINDS.map((k) => ({
              value: k.value,
              label: k.label,
              icon: k.value === "files" ? <FileOutlined /> : <MessageOutlined />,
            }))}
          />
          <Input.Search
            autoFocus
            aria-label="What to search for"
            placeholder={kind === "files" ? "For example: the Northwind contract renewal" : "For example: the hand-over plan"}
            value={query}
            maxLength={CASE_SEARCH_QUERY_MAX}
            onChange={(e) => setQuery(e.target.value)}
            enterButton={
              <Button type="primary" icon={<SearchOutlined />} disabled={Boolean(problem)} loading={search.isPending}>
                Search and record
              </Button>
            }
            onSearch={() => {
              if (!problem) search.mutate();
            }}
          />
          {search.isError ? (
            <Alert type="error" showIcon title="Nothing was searched" description={(search.error as Error).message} />
          ) : null}
          {result ? (
            <>
              <Text>{caseSearchSummary(result)}</Text>
              {result.truncated ? (
                <Alert
                  type="warning"
                  showIcon
                  title={`Only the first ${result.people_searched.length} people the case covers were searched`}
                />
              ) : null}
              {rows.length ? (
                <List<CaseSearchRow>
                  size="small"
                  bordered
                  dataSource={rows}
                  renderItem={(row) => (
                    <List.Item
                      actions={[
                        <Button
                          key="open"
                          size="small"
                          icon={<EyeOutlined />}
                          loading={open.isPending && open.variables?.key === row.key}
                          onClick={() => open.mutate(row)}
                        >
                          Open
                        </Button>,
                      ]}
                    >
                      <Space orientation="vertical" size={0} style={{ minWidth: 0 }}>
                        <Space size={6} wrap>
                          {row.kind === "files" ? (
                            <>
                              <FileOutlined />
                              <Text strong>{row.name}</Text>
                            </>
                          ) : (
                            <>
                              <MessageOutlined />
                              <Text strong>Conversation of {principalText(row.ownerId, labels)}</Text>
                            </>
                          )}
                        </Space>
                        <Space size={6} wrap>
                          {row.kind === "files" ? (
                            <>
                              <PrincipalName id={row.ownerId} labels={labels} fontSize={12} />
                              {row.pages.length ? (
                                <Text type="secondary" style={{ fontSize: 12 }}>
                                  · {pagesText(row.pages)}
                                </Text>
                              ) : null}
                            </>
                          ) : (
                            row.dates.map((d) => <Tag key={d}>{day(d)}</Tag>)
                          )}
                        </Space>
                      </Space>
                    </List.Item>
                  )}
                />
              ) : (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="Nothing matched" />
              )}
            </>
          ) : null}
        </Space>
      </Modal>
      <OpenedFileModal opened={openedFile} labels={labels} onClose={() => setOpenedFile(null)} />
      <ConversationTranscriptDrawer
        opened={openedConversation}
        labels={labels}
        onClose={() => setOpenedConversation(null)}
      />
    </>
  );
}
