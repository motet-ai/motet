/**
 * Motet - Chat Explorer - Left Sidebar
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     Collapsible left sidebar containing the conversation list and controls.
 *
 *     Features:
 *     - One header row: collapse, the search box, New conversation and a
 *       ⋯ menu (Refresh list, Delete all chats… with a confirmation modal)
 *     - Collapsed, a 48px icon strip like the right rail's: expand, New
 *       conversation and Search (opens the list with the search box focused).
 *       In a narrow window the app hides the collapsed sider and opens it
 *       from the conversation header row
 *     - Search: typing filters the list by title (every word, any order);
 *       Enter, or "Search messages" under the list, searches what was said
 *       in the person's chats in the project and shows those results in
 *       place of the list (title, day, the best sentence from the person
 *       and from the agent; a chat outside the current agent and surface's
 *       list is marked "Not in this list"). Editing the query or Escape
 *       goes back to the list; an empty result says what search covers.
 *       When the person has chats with no message for 30 days, "Search
 *       older chats too" under the results searches those message by
 *       message (the server does it on its own when nothing else matched),
 *       and a line says when they were searched or a limit refused it
 *     - Sub-agent chats sit under the chat that started them
 *       (``parent_conversation_id``): a parent has a chevron that shows or
 *       hides them, indented, oldest first; the path to the open chat opens
 *       by itself, a title search opens the parents of its matches, and a
 *       chat whose parent is not in the list is top-level (utils/conversationTree)
 *     - "Chats from" under the header row, when the app passes surface
 *       choices (Motet Settings' Show other channels, or while the list is
 *       on another surface): which channel's chats the list shows
 *     - Single-conversation Delete also asks for confirmation; both
 *       confirmations offer "Also delete the files I made in it" (off by
 *       default: the chat's files stay in the Files panel)
 *     - Conversation list using Ant Design X Conversations component
 *     - The list sits on the rail itself, no card around it, and scrolls
 *       within the remaining viewport
 *     - Context menu on each conversation with Rename, "Don't remember this
 *       chat" (or "Remember this chat" when it is off), "Workspace…" (opens
 *       that chat and the right rail's Workspace view: its workspaces and
 *       previews) and Delete
 *     - A conversation the person chose not to have remembered shows an
 *       slashed-bulb marker after its title (named "Not remembered"), the
 *       same icon as the chat header's toggle and the menu item
 *     - Tooltip with the full title when the list label is truncated
 *     - Active conversation highlighting
 *     - Spinner to the left of the title while that chat's turn is in flight
 *     - List label is "New Chat" when title is unset; custom / auto titles otherwise
 *     - Memoized so chat-stream re-renders do not rebuild the list or close menus
 *     - A failed list load or delete shows the API message above the list
 *       with Retry (reload the list) and a close button; the list keeps the
 *       last known conversations instead of going empty
 *
 * Dependencies:
 *     - @ant-design/x: Conversations component for list display
 *     - Ant Design: Button, Dropdown, Input, Layout/Sider, Space, Spin, Tag, Tooltip, Typography
 *     - @motet/client: the message search (searchConversations)
 *     - ../api/conversationSearch: the title filter and the search's wording
 *     - ../utils/surfaces: SurfaceOption
 *     - ../utils/conversationTree: sub-agent chats under their parent
 *     - @ant-design/icons: MenuUnfoldOutlined, MenuFoldOutlined, etc.
 *
 * Usage:
 *     <LeftSidebar
 *       collapsed={siderCollapsed}
 *       setCollapsed={setSiderCollapsed}
 *       conversations={conversations}
 *       activeKey={activeConversationKey}
 *       onNewConversation={handleNewConversation}
 *       searchHeaders={buildRequestHeaders(requestAuth)}
 *       // ... other props
 *     />
 *
 * Notes:
 *     - The sider uses `.rail-left-sider` so the conversation list fills the
 *       remaining viewport below the header and scrolls inside it.
 *     - Open, it is 280px wide up to a 1280px window and grows with the
 *       window to 340px (OPEN_WIDTH); a phone's open list is sized by CSS.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Button, Checkbox, Dropdown, Input, Layout, Modal, Select, Space, Spin, Tag, Tooltip, Typography, type InputRef,
} from "antd";
import {
  DownOutlined, RightOutlined, MenuUnfoldOutlined, MenuFoldOutlined, PlusOutlined, SyncOutlined, EditOutlined,
  DeleteOutlined, ClearOutlined, LoadingOutlined, EllipsisOutlined, BulbOutlined, CodeOutlined, SearchOutlined,
} from "@ant-design/icons";
import { BulbOffOutlined } from "./icons";
import { Conversations } from "@ant-design/x";
import {
  chatTurnErrorFromUnknown, countText, type ChatTurnError, searchConversations, type ConversationOlderSearch,
  type ConversationSearchResult,
} from "@motet/client";
import { TurnErrorNotice } from "./TurnErrorNotice";
import { matchesTitle, plainPassage, resultDateText, olderSearchNote } from "../api/conversationSearch";
import type { SurfaceOption } from "../utils/surfaces";
import { ancestorsOf, nestConversations } from "../utils/conversationTree";

const { Sider } = Layout;
const { Text } = Typography;

/** The open list's width: 280px up to a 1280px window, growing with it to 340px. */
const OPEN_WIDTH = "clamp(280px, 22vw, 340px)";

/** A message search: its query and, once it answers, its results or error. */
type MessageSearch = {
  query: string;
  results: ConversationSearchResult[] | null;
  error: ChatTurnError | null;
  older?: ConversationOlderSearch | null;
  includeOlder?: boolean;
};

const SPEAKER_LABEL: Record<string, string> = { you: "You", agent: "Agent" };

/** Display label: custom or auto title when set, otherwise "New Chat". */
function conversationListLabel(conv: { key?: string; label?: string }): string {
  const title = String(conv.label || "").trim();
  return title || "New Chat";
}

/** Truncated list label with a tooltip of the full title when it overflows. */
function ConversationTitle({ title, notRemembered }: { title: string; notRemembered?: boolean }) {
  const textRef = useRef<HTMLSpanElement>(null);
  const [overflows, setOverflows] = useState(false);

  useEffect(() => {
    const el = textRef.current;
    if (!el) return;
    const update = () => {
      setOverflows(el.scrollWidth > el.clientWidth + 1);
    };
    update();
    const observer = new ResizeObserver(update);
    observer.observe(el);
    return () => observer.disconnect();
  }, [title]);

  return (
    <Tooltip
      title={overflows ? title : undefined}
      placement="right"
      autoAdjustOverflow={false}
      mouseEnterDelay={0.35}
      getPopupContainer={() => document.body}
      styles={{ container: { maxWidth: 360, whiteSpace: "normal" } }}
    >
      <span className="conversation-title-row">
        <span ref={textRef} className="conversation-title-text">
          {title}
        </span>
        {notRemembered ? (
          <BulbOffOutlined
            className="conversation-memory-off-icon"
            role="img"
            aria-label="Not remembered"
            title="Not remembered: nothing from this chat is added to your memory"
          />
        ) : null}
      </span>
    </Tooltip>
  );
}

/**
 * Props for the LeftSidebar component.
 */
interface LeftSidebarProps {
  /** Ant Design theme token for consistent styling */
  token: any;
  /** Whether the sidebar is collapsed */
  collapsed: boolean;
  /** Callback to toggle collapse state */
  setCollapsed: (collapsed: boolean) => void;
  /** Array of conversation objects from useConversation */
  conversations: any[];
  /** Conversation ids with an in-flight turn (spinner beside the title). */
  inFlightConversationIds?: ReadonlySet<string>;
  /** Currently active conversation key */
  activeKey: string;
  /** Callback to create a new conversation */
  onNewConversation: () => void;
  /** Callback when a conversation is selected */
  onSelectConversation: (key: string) => void;
  /** Callback to rename a conversation */
  onRenameConversation: (key: string) => void;
  /** Callback to delete a conversation (its files too when ``deleteFiles``) */
  onDeleteConversation: (key: string, options?: { deleteFiles?: boolean }) => void;
  /** Callback to delete all conversations (show confirmation before calling) */
  onDeleteAllConversations?: (options?: { deleteFiles?: boolean }) => void | Promise<void>;
  /** Callback to refresh conversation list from API (Option A) */
  onRefreshConversationList?: () => void | Promise<void>;
  /** Conversation ids the person chose not to have remembered. */
  notRememberedIds?: ReadonlySet<string>;
  /** Turn "don't remember this chat" on (remember=false) or off for a conversation. */
  onSetRemembered?: (key: string, remember: boolean) => void;
  /** Open a conversation on the right rail's Workspace view. */
  onShowWorkspace?: (key: string) => void;
  /** Last list load or delete failure, shown above the list. */
  listError?: ChatTurnError | null;
  /** Hide the list error notice. */
  onDismissListError?: () => void;
  /** Request headers (auth and X-Project-Id) for the message search; without them only titles are searched. */
  searchHeaders?: Record<string, string>;
  /** "Chats from" choices; omitted, the list shows no surface choice. */
  surfaceChoices?: SurfaceOption[];
  /** The surface whose chats the list shows. */
  selectedSurfaceId?: string;
  onSelectSurfaceId?: (surfaceId: string) => void;
}

function sidebarPropsEqual(prev: LeftSidebarProps, next: LeftSidebarProps): boolean {
  return (
    prev.collapsed === next.collapsed &&
    prev.activeKey === next.activeKey &&
    prev.conversations === next.conversations &&
    prev.inFlightConversationIds === next.inFlightConversationIds &&
    prev.notRememberedIds === next.notRememberedIds &&
    prev.onSetRemembered === next.onSetRemembered &&
    prev.onShowWorkspace === next.onShowWorkspace &&
    prev.onNewConversation === next.onNewConversation &&
    prev.onSelectConversation === next.onSelectConversation &&
    prev.onRenameConversation === next.onRenameConversation &&
    prev.onDeleteConversation === next.onDeleteConversation &&
    prev.onDeleteAllConversations === next.onDeleteAllConversations &&
    prev.onRefreshConversationList === next.onRefreshConversationList &&
    prev.listError === next.listError &&
    prev.onDismissListError === next.onDismissListError &&
    prev.searchHeaders === next.searchHeaders &&
    prev.surfaceChoices === next.surfaceChoices &&
    prev.selectedSurfaceId === next.selectedSurfaceId &&
    prev.onSelectSurfaceId === next.onSelectSurfaceId &&
    prev.setCollapsed === next.setCollapsed &&
    prev.token?.colorBgLayout === next.token?.colorBgLayout &&
    prev.token?.colorBorder === next.token?.colorBorder &&
    prev.token?.colorBgContainer === next.token?.colorBgContainer &&
    prev.token?.colorError === next.token?.colorError
  );
}

function LeftSidebarInner({
  token,
  collapsed,
  setCollapsed,
  conversations,
  inFlightConversationIds,
  notRememberedIds,
  onSetRemembered,
  onShowWorkspace,
  activeKey,
  onNewConversation,
  onSelectConversation,
  onRenameConversation,
  onDeleteConversation,
  onDeleteAllConversations,
  onRefreshConversationList,
  listError,
  onDismissListError,
  searchHeaders,
  surfaceChoices,
  selectedSurfaceId,
  onSelectSurfaceId,
}: LeftSidebarProps) {
  const [query, setQuery] = useState("");
  const [messageSearch, setMessageSearch] = useState<MessageSearch | null>(null);
  const searchInputRef = useRef<InputRef>(null);
  const searchAbort = useRef<AbortController | null>(null);
  const focusSearchOnOpen = useRef(false);

  useEffect(() => {
    if (!collapsed && focusSearchOnOpen.current) {
      focusSearchOnOpen.current = false;
      searchInputRef.current?.focus();
    }
  }, [collapsed]);

  useEffect(() => () => searchAbort.current?.abort(), []);

  const runMessageSearch = useCallback(async (includeOlder = false) => {
    const q = query.trim();
    if (!q || !searchHeaders) return;
    searchAbort.current?.abort();
    const controller = new AbortController();
    searchAbort.current = controller;
    setMessageSearch({ query: q, results: null, error: null, includeOlder });
    try {
      const { results, older } = await searchConversations({ headers: searchHeaders }, q, {
        signal: controller.signal,
        includeOlder,
      });
      if (!controller.signal.aborted) setMessageSearch({ query: q, results, error: null, older, includeOlder });
    } catch (e) {
      if (!controller.signal.aborted) {
        setMessageSearch({ query: q, results: null, error: chatTurnErrorFromUnknown(e), includeOlder });
      }
    }
  }, [query, searchHeaders]);

  const clearSearch = useCallback(() => {
    searchAbort.current?.abort();
    setMessageSearch(null);
    setQuery("");
  }, []);

  const handleDeleteAllClick = () => {
    const choice = { deleteFiles: false };
    Modal.confirm({
      title: "Delete all conversations?",
      content: (
        <DeleteChatContent choice={choice} label="Also delete the screenshots, images and files I made in them">
          Are you sure? This cannot be undone. A new empty conversation will be created.
        </DeleteChatContent>
      ),
      okText: "Delete all",
      okButtonProps: { danger: true },
      cancelText: "Cancel",
      onOk: () => void (onDeleteAllConversations?.({ ...choice }) ?? Promise.resolve()),
    });
  };

  const handleDeleteOneClick = (key: string) => {
    if (conversations.length <= 1) return;
    const match = conversations.find((c: { key?: string }) => c.key === key);
    const title = conversationListLabel(match || { key });
    const choice = { deleteFiles: false };
    Modal.confirm({
      title: "Delete this conversation?",
      content: (
        <DeleteChatContent choice={choice} label="Also delete the screenshots, images and files I made in it">
          {title} will be permanently deleted, including any spawned child chats. This cannot be undone.
        </DeleteChatContent>
      ),
      okText: "Delete",
      okButtonProps: { danger: true },
      cancelText: "Cancel",
      onOk: () => onDeleteConversation(key, { ...choice }),
    });
  };

  const listedIds = useMemo(() => new Set<string>(conversations.map((c: { key?: string }) => String(c.key ?? ""))), [conversations]);
  // Sub-agent chats sit under the chat that started them; the path to the open chat opens.
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(() => new Set());
  useEffect(() => {
    const above = ancestorsOf(conversations, activeKey);
    if (above.length === 0) return;
    setExpanded((prev) => (above.every((k) => prev.has(k)) ? prev : new Set([...prev, ...above])));
  }, [conversations, activeKey]);
  const toggleExpanded = useCallback((key: string) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (!next.delete(key)) next.add(key);
      return next;
    });
  }, []);

  const rows = useMemo(
    () =>
      nestConversations(conversations, {
        expanded,
        match: query.trim() ? (c: any) => matchesTitle(conversationListLabel(c), query) : undefined,
      }),
    [conversations, expanded, query],
  );

  const items = useMemo(
    () =>
      rows.map(({ conversation: conv, depth, childCount, expanded: open }) => {
        const inFlight = !!inFlightConversationIds?.has(conv.key);
        const title = conversationListLabel(conv);
        const toggle = childCount > 0 ? (
          <Button
            type="text"
            size="small"
            className="conversation-children-toggle"
            aria-expanded={open}
            aria-label={`${open ? "Hide" : "Show"} ${countText(childCount, "sub-agent chat")} of ${title}`}
            title={countText(childCount, "sub-agent chat")}
            icon={open ? <DownOutlined /> : <RightOutlined />}
            onClick={(event) => {
              event.stopPropagation();
              toggleExpanded(conv.key);
            }}
          />
        ) : null;
        const spinner = inFlight ? (
          <LoadingOutlined spin className="conversation-in-flight-icon" aria-label="Responding" />
        ) : null;
        return {
          key: conv.key,
          icon: toggle || spinner ? <>{toggle}{spinner}</> : undefined,
          className: depth > 0 ? "conversation-child" : undefined,
          style: depth > 0 ? ({ "--depth": depth } as React.CSSProperties) : undefined,
          label: <ConversationTitle title={title} notRemembered={!!notRememberedIds?.has(conv.key)} />,
          timestamp: conv.timestamp,
        };
      }),
    [rows, inFlightConversationIds, notRememberedIds, toggleExpanded],
  );

  const conversationMenu = useCallback(
    (conv: any) => ({
      // A real button so the row menu is focusable and named. ``conv`` is the
      // rendered item (its label is an element), so the title comes from the list.
      trigger: (
        <Button
          type="text"
          size="small"
          className="conversation-menu-button"
          aria-label={`Actions for ${conversationListLabel(
            conversations.find((c: { key?: string }) => c.key === conv.key) || { key: conv.key },
          )}`}
          aria-haspopup="menu"
          icon={<EllipsisOutlined />}
          onClick={(event) => event.stopPropagation()}
        />
      ),
      items: [
        {
          key: "rename",
          icon: <EditOutlined />,
          label: "Rename",
          onClick: () => onRenameConversation(conv.key),
        },
        ...(onSetRemembered
          ? [
              notRememberedIds?.has(conv.key)
                ? {
                    key: "remember",
                    icon: <BulbOutlined />,
                    label: "Remember this chat",
                    onClick: () => onSetRemembered(conv.key, true),
                  }
                : {
                    key: "dont-remember",
                    icon: <BulbOffOutlined />,
                    label: "Don't remember this chat",
                    onClick: () => onSetRemembered(conv.key, false),
                  },
            ]
          : []),
        ...(onShowWorkspace
          ? [{ key: "workspace", icon: <CodeOutlined />, label: "Workspace…", onClick: () => onShowWorkspace(conv.key) }]
          : []),
        {
          key: "delete",
          icon: <DeleteOutlined />,
          label: "Delete",
          danger: true,
          disabled: conversations.length <= 1,
          onClick: () => handleDeleteOneClick(conv.key),
        },
      ],
    }),
    [conversations, onRenameConversation, onDeleteConversation, notRememberedIds, onSetRemembered, onShowWorkspace],
  );

  const moreMenu = {
    items: [
      ...(onRefreshConversationList
        ? [{ key: "refresh", icon: <SyncOutlined />, label: "Refresh list", onClick: () => void onRefreshConversationList() }]
        : []),
      ...(onDeleteAllConversations
        ? [
            { type: "divider" as const },
            {
              key: "delete-all",
              icon: <ClearOutlined />,
              label: "Delete all chats…",
              danger: true,
              disabled: conversations.length <= 1,
              onClick: handleDeleteAllClick,
            },
          ]
        : []),
    ],
  };

  const searching = query.trim().length > 0;

  return (
    <Sider
      width={OPEN_WIDTH}
      collapsedWidth={48}
      collapsible
      collapsed={collapsed}
      onCollapse={setCollapsed}
      trigger={null}
      className="rail rail-left-sider"
      style={{ background: token.colorBgLayout, borderRight: `1px solid ${token.colorBorder}` }}
    >
      {collapsed ? (
        <nav className="rail-strip" aria-label="Conversations">
          <Tooltip title="Show conversations" placement="right">
            <Button
              type="text"
              className="rail-strip-button"
              aria-label="Expand conversation list"
              aria-expanded={false}
              icon={<span className="rail-strip-icon"><MenuUnfoldOutlined /></span>}
              onClick={() => setCollapsed(false)}
            />
          </Tooltip>
          <Tooltip title="New conversation" placement="right">
            <Button
              type="text"
              className="rail-strip-button"
              aria-label="New conversation"
              icon={<span className="rail-strip-icon"><PlusOutlined /></span>}
              onClick={onNewConversation}
            />
          </Tooltip>
          <Tooltip title="Search chats" placement="right">
            <Button
              type="text"
              className="rail-strip-button"
              aria-label="Search chats"
              icon={<span className="rail-strip-icon"><SearchOutlined /></span>}
              onClick={() => {
                focusSearchOnOpen.current = true;
                setCollapsed(false);
              }}
            />
          </Tooltip>
        </nav>
      ) : (
        <div className="conversation-rail-stack" style={{ background: token.colorBgLayout }}>
          <div className="conversation-rail-header">
            <Tooltip title="Collapse">
              <Button
                type="text"
                size="small"
                aria-label="Collapse conversation list"
                aria-expanded
                icon={<MenuFoldOutlined />}
                onClick={() => setCollapsed(true)}
              />
            </Tooltip>
            <Input
              ref={searchInputRef}
              size="small"
              allowClear
              prefix={<SearchOutlined />}
              placeholder={searchHeaders ? "Search chats" : "Search titles"}
              aria-label="Search chats"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                if (messageSearch) {
                  searchAbort.current?.abort();
                  setMessageSearch(null);
                }
              }}
              onPressEnter={() => void runMessageSearch()}
              onKeyDown={(e) => {
                if (e.key === "Escape") clearSearch();
              }}
            />
            <Tooltip title="New conversation">
              <Button size="small" icon={<PlusOutlined />} onClick={onNewConversation} aria-label="New conversation" />
            </Tooltip>
            {moreMenu.items.length > 0 && (
              <Dropdown menu={moreMenu} trigger={["click"]} placement="bottomRight">
                <Button type="text" size="small" icon={<EllipsisOutlined />} aria-label="More conversation actions" />
              </Dropdown>
            )}
          </div>
          {surfaceChoices && onSelectSurfaceId ? (
            <div className="conversation-surface-row">
              <Text type="secondary">Chats from</Text>
              <Select
                size="small"
                aria-label="Chats from"
                value={selectedSurfaceId}
                options={surfaceChoices}
                onChange={(v) => onSelectSurfaceId(String(v))}
                popupMatchSelectWidth={false}
                getPopupContainer={() => document.body}
              />
            </div>
          ) : null}
          <div className="conversation-list">
            {listError ? (
              <div style={{ padding: 8 }}>
                <TurnErrorNotice
                  error={listError}
                  title={null}
                  onRetry={onRefreshConversationList ? () => void onRefreshConversationList() : undefined}
                  retryLabel="Retry loading conversations"
                  alwaysOfferRetry
                />
                {onDismissListError ? (
                  <Button
                    type="link"
                    size="small"
                    onClick={onDismissListError}
                    aria-label="Dismiss the conversation list error"
                    style={{ paddingLeft: 0 }}
                  >
                    Dismiss
                  </Button>
                ) : null}
              </div>
            ) : null}
            {messageSearch ? (
              <MessageSearchResults
                search={messageSearch}
                listedIds={listedIds}
                onSelect={onSelectConversation}
                onBack={clearSearch}
                onRetry={() => void runMessageSearch(Boolean(messageSearch.includeOlder))}
                onSearchOlder={() => void runMessageSearch(true)}
              />
            ) : (
              <>
                <Conversations
                  items={items}
                  activeKey={activeKey}
                  onActiveChange={onSelectConversation}
                  menu={conversationMenu}
                />
                {searching && (
                  <div className="conversation-search-footer">
                    {items.length === 0 && <Text type="secondary">No chat titles match.</Text>}
                    {searchHeaders && (
                      <Button type="link" size="small" icon={<SearchOutlined />} onClick={() => void runMessageSearch()}>
                        Search messages for “{query.trim()}”
                      </Button>
                    )}
                  </div>
                )}
              </>
            )}
          </div>
        </div>
      )}
    </Sider>
  );
}

/** A message search's results in place of the list: each chat once, with its day and best sentences. */
function MessageSearchResults({
  search,
  listedIds,
  onSelect,
  onBack,
  onRetry,
  onSearchOlder,
}: {
  search: MessageSearch;
  listedIds: ReadonlySet<string>;
  onSelect: (key: string) => void;
  onBack: () => void;
  onRetry: () => void;
  onSearchOlder: () => void;
}) {
  const older = search.results ? olderSearchNote(search.older) : { offer: false, note: null };
  return (
    <section
      className="conversation-search-results"
      aria-label="Message search results"
      aria-busy={!search.results && !search.error}
    >
      <div className="conversation-search-head">
        <Text type="secondary">Found in messages</Text>
        <Button type="link" size="small" onClick={onBack}>
          Back to chats
        </Button>
      </div>
      {search.error ? (
        <div style={{ padding: 8 }}>
          <TurnErrorNotice error={search.error} title="Could not search your messages" onRetry={onRetry} />
        </div>
      ) : !search.results ? (
        <div style={{ textAlign: "center", padding: 24 }}>
          <Spin />
        </div>
      ) : search.results.length === 0 ? (
        <Text type="secondary" className="conversation-search-empty">
          Nothing found. Search covers what was said in your chats in this project, except chats marked “Don't
          remember this chat” and short greetings. Try a phrase, like what you decided or asked about.
        </Text>
      ) : (
        <ul className="conversation-search-list">
          {search.results.map((r) => (
            <li key={r.conversation_id}>
              <button type="button" className="conversation-search-result" onClick={() => onSelect(r.conversation_id)}>
                <span className="conversation-search-result-title">
                  <span className="conversation-search-result-name">{r.title?.trim() || "New Chat"}</span>
                  <Text type="secondary" className="conversation-search-result-date">
                    {resultDateText(r.date)}
                  </Text>
                </span>
                {r.passages.slice(0, 2).map((p, i) => (
                  <span key={i} className="conversation-search-passage">
                    {SPEAKER_LABEL[p.speaker] ? <strong>{SPEAKER_LABEL[p.speaker]}: </strong> : null}
                    {plainPassage(p.text)}
                  </span>
                ))}
                {!listedIds.has(r.conversation_id) && (
                  <Tooltip title="This chat is in another agent's or surface's list.">
                    <Tag className="panel-tag">Not in this list</Tag>
                  </Tooltip>
                )}
              </button>
            </li>
          ))}
        </ul>
      )}
      {(older.note || older.offer) && (
        <div className="conversation-search-footer">
          {older.note && <Text type="secondary">{older.note}</Text>}
          {older.offer && (
            <Tooltip title="Chats with no message for 30 days are searched message by message; it takes a few seconds.">
              <Button type="link" size="small" icon={<SearchOutlined />} onClick={onSearchOlder}>
                Search older chats too
              </Button>
            </Tooltip>
          )}
        </div>
      )}
    </section>
  );
}

/** A delete confirmation's text and its "also delete the files" choice, written into ``choice`` as it changes. */
function DeleteChatContent({ choice, label, children }: {
  choice: { deleteFiles: boolean };
  label: string;
  children: React.ReactNode;
}) {
  const [checked, setChecked] = useState(choice.deleteFiles);
  return (
    <Space orientation="vertical" size={8}>
      <span>{children}</span>
      <Checkbox
        checked={checked}
        onChange={(e) => {
          choice.deleteFiles = e.target.checked;
          setChecked(e.target.checked);
        }}
      >
        {label}
      </Checkbox>
      <span style={{ fontSize: 12, opacity: 0.75 }}>
        {checked
          ? "Ones you shared with the project are removed for everyone. Files you uploaded stay."
          : "They stay in your Files panel until you delete them."}
      </span>
    </Space>
  );
}

export const LeftSidebar = React.memo(LeftSidebarInner, sidebarPropsEqual);

