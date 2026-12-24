/**
 * Motet - Chat Explorer - Chat Input Area
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Message composition area with file attachment and model controls.
 *
 *     Components:
 *     1. Model select: single searchable list of ``provider : model`` options
 *        (plus Auto). An option shows the model's display name; its API id is
 *        the hover title, matches a search, and shows in parentheses only when
 *        another model of the provider has the same display name. A key icon
 *        marks providers with an API key. A model that needs a key and has
 *        none is not listed, nor is the mock test model. The Thinking
 *        select sits to the right. Priced totals for the reply ("Reply") and
 *        the conversation ("Chat") align to the right of the same row.
 *
 *     2. Sender: Text input with send button, the one bordered box in the chat
 *        (antd's border color, and the elevated background one step up from
 *        the chat's container surface)
 *        - Supports Enter to send, Shift+Enter for new line
 *        - While a turn runs the box stays open: Enter sends the message to
 *          the running turn, Cmd/Ctrl+Enter (or the Queue button) makes it
 *          wait for a turn of its own. "Stop response" is always there, and
 *          Queue and "Send to the running turn" join it once there is
 *          something to send
 *        - Prefix button to toggle attachments
 *
 *     3. Attachments Panel (collapsible):
 *        - File count display
 *        - Drop zone for drag-and-drop
 *        - File cards showing upload status
 *        - Close button to collapse panel
 *
 *     Guards:
 *     - Prevents sending while uploads are in progress
 *     - Prevents sending empty messages (unless attachments present)
 *
 * Dependencies:
 *     - @ant-design/x: Sender, Attachments components
 *     - Ant Design: Button, Flex, message, Select, Tooltip, Typography, Badge, Space
 *     - @motet/client: ReasoningEffort, treatsThinkingAsAlwaysOn
 *     - @ant-design/icons: PaperClipOutlined, CloseOutlined, CloudUploadOutlined, KeyOutlined
 *     - ./icons: BrainOutlined, the Thinking select's icon
 *
 * Usage:
 *     <ChatInputArea
 *       inputValue={inputValue}
 *       setInputValue={setInputValue}
 *       isRequesting={isRequesting}
 *       onSend={handleSend}
 *       showAttachments={showAttachments}
 *       // ... other props
 *     />
 *
 * Notes:
 *     - Typing @ offers the person's other conversations by title; picking one writes ``@Title`` and tells the
 *       app, which sends it as the message's mention.
 *     - Model override is one searchable select of ``provider : model`` values
 *       below the sender. Clearing it (or choosing Auto) leaves routing to the backend.
 *     - ``has_api_key`` from ``GET /api/v1/models`` drives the key icon;
 *       ``utils/offeredModels`` says which of the listed models are offered.
 *     - Thinking is one select to the right of the model select: Off, or a
 *       reasoning effort (Low to Max). Off turns thinking off and keeps the
 *       saved effort; a level turns it on at that effort. A model whose
 *       thinking is always on (Kimi K3) shows Max (required), disabled.
 *       Priced estimates, "Reply" (this turn) and "Chat" (the conversation),
 *       sit to the right of that select (formatCostUsd: four decimals under a
 *       cent, two from a cent up). Before them, the history the last reply's
 *       model was sent ("History 24k tokens · 98% cached"; "of 80k" joins
 *       it near the history size, and "earliest N turns not sent" when
 *       turns were left out), with the detail on hover
 *       (describeHistorySent).
 */
import React, { useMemo, useState } from "react";
import { Button, Flex, message, Select, Tooltip, Typography, Badge, Space } from "antd";
import { Attachments, Sender, Suggestion } from "@ant-design/x";
import { PaperClipOutlined, CloseOutlined, StopOutlined, CloudUploadOutlined, KeyOutlined } from "@ant-design/icons";
import { BrainOutlined } from "./icons";
import { randomId, type DraftUploadItem } from "@motet/ui-common";
import {
  treatsThinkingAsAlwaysOn,
  type ReasoningEffort,
  describeHistorySent,
  formatCostUsd,
  type HistorySent,
} from "@motet/client";
import { mentionQuery, mentionable, withMention, type Mention, type MentionRow } from "../api/mentions";
import { isOfferedModel } from "../utils/offeredModels";

const { Text } = Typography;

const MODEL_VALUE_SEP = "\u001f";

type ModelInfo = {
  provider: string;
  name: string;
  display_name?: string;
  requires_api_key?: boolean;
  has_api_key?: boolean;
  available?: boolean;
};

type ModelSelectOption = {
  value: string;
  label: string;
  /** Model API id, matched by search alongside the label. */
  modelId?: string;
  title?: string;
};

function modelOptionNode(text: string, showKey: boolean): React.ReactNode {
  if (!showKey) return text;
  return (
    <span className="model-option-label">
      <KeyOutlined className="model-option-key" aria-hidden />
      <span>{text}</span>
    </span>
  );
}

function modelSelectLabel(value: string, text: string, models: ModelInfo[]): React.ReactNode {
  if (!value) return text || "Auto";
  const { provider, name } = decodeModelValue(value);
  const model = (models || []).find(
    (m) =>
      String(m.provider || "").trim() === provider && String(m.name || "").trim() === name,
  );
  return modelOptionNode(text, Boolean(model?.has_api_key));
}

function encodeModelValue(provider: string, name: string): string {
  return `${provider}${MODEL_VALUE_SEP}${name}`;
}

function decodeModelValue(value: string): { provider: string; name: string } {
  const sep = value.indexOf(MODEL_VALUE_SEP);
  if (sep < 0) return { provider: "", name: "" };
  return { provider: value.slice(0, sep), name: value.slice(sep + 1) };
}

/** ``provider : display name``; the API id joins it only when ``withId`` (two models share the name). */
function modelOptionLabel(provider: string, name: string, displayName?: string, withId = false): string {
  const pretty = String(displayName || "").trim();
  const modelLabel = pretty && pretty !== name ? (withId ? `${pretty} (${name})` : pretty) : pretty || name;
  return `${provider} : ${modelLabel}`;
}

/** ``provider\u0000display name`` pairs that more than one model uses. */
function sharedDisplayNames(models: ModelInfo[]): Set<string> {
  const counts = new Map<string, number>();
  for (const m of models) {
    const pretty = String(m.display_name || "").trim();
    if (!pretty) continue;
    const key = `${String(m.provider || "").trim()}\u0000${pretty}`;
    counts.set(key, (counts.get(key) ?? 0) + 1);
  }
  return new Set([...counts].filter(([, n]) => n > 1).map(([k]) => k));
}

function modelOptionMatches(input: string, option?: ModelSelectOption): boolean {
  const q = input.trim().toLowerCase();
  if (!q || !option) return true;
  return option.label.toLowerCase().includes(q) || Boolean(option.modelId?.toLowerCase().includes(q));
}

/**
 * Props for the ChatInputArea component.
 */
interface ChatInputAreaProps {
  /** Ant Design theme token for consistent styling */
  token: any;
  /** A narrow window: a short placeholder, so the text box keeps its width */
  compact?: boolean;
  /** Current input text value */
  inputValue: string;
  /** Callback to update input value */
  setInputValue: (val: string) => void;
  /** Whether a request is currently in progress */
  isRequesting: boolean;
  /** Send the message: it starts a turn, or while one runs joins it */
  onSend: () => void;
  /** Make the message wait for a turn of its own while one runs */
  onQueue: () => void;
  /** Stop the turn in progress (the Sender's stop button while isRequesting). */
  onStop?: () => void;
  /** The person's conversations, for typing @ to mention one. */
  mentionRows: readonly MentionRow[];
  /** The conversation the message goes to, never offered as a mention. */
  conversationId: string;
  /** The person picked a conversation to mention. */
  onMention: (mention: Mention) => void;
  /** Whether the input is disabled (e.g., when user is not authenticated) */
  disabled?: boolean;
  
  // ─────────────────────────────────────────────────────────────────────────────
  // Attachments props
  // ─────────────────────────────────────────────────────────────────────────────
  
  /** Whether the attachments panel is visible */
  showAttachments: boolean;
  /** Callback to toggle attachments panel */
  setShowAttachments: React.Dispatch<React.SetStateAction<boolean>>;
  /** Combined list of draft and completed file cards for display */
  fileCardList: any[];
  /** In-progress upload items */
  draftUploads: DraftUploadItem[];
  /** Callback to update draft uploads */
  setDraftUploads: React.Dispatch<React.SetStateAction<DraftUploadItem[]>>;
  /** Function to upload a file and return artifact metadata */
  handleUpload: (file: File) => Promise<{ artifact_id: string; filename: string; content_type: string; bytes: number; derivations_pending: boolean }>;
  /** Ref to Attachments component for programmatic control */
  attachmentsRef: React.MutableRefObject<any>;
  /** Callback when attachments list changes (for cleanup) */
  onAttachmentsChange: (info: any) => void;

  /** Available models from `/api/v1/models` */
  availableModels: ModelInfo[];
  /** Selected provider override (empty = auto) */
  selectedModelProvider: string;
  /** Selected model override (empty = auto) */
  selectedModelName: string;
  /** Set both provider and model together (empty pair = auto) */
  onSelectModel: (provider: string, modelName: string) => void;
  /** Enable extended thinking (reasoning summaries) for capable models */
  enableThinking: boolean;
  /** Callback to toggle enable thinking */
  onEnableThinking: (enabled: boolean) => void;
  /** Reasoning effort when thinking is enabled: low | medium | high | xhigh | max */
  reasoningEffort: ReasoningEffort;
  /** Callback when user changes reasoning effort */
  onReasoningEffortChange: (effort: ReasoningEffort) => void;
  /** Priced estimate for the current or last turn; omitted when unknown. */
  turnCostUsd?: number | null;
  /** Priced conversation rollup; omitted when unknown. */
  conversationCostUsd?: number | null;
  /** How much of the conversation the last reply's model was sent; omitted when unknown. */
  historySent?: HistorySent | null;
}

export function ChatInputArea({
  compact = false,
  token,
  inputValue,
  setInputValue,
  isRequesting,
  onStop,
  onSend,
  onQueue,
  mentionRows,
  conversationId,
  onMention,
  disabled = false,
  showAttachments,
  setShowAttachments,
  fileCardList,
  draftUploads,
  setDraftUploads,
  handleUpload,
  attachmentsRef,
  onAttachmentsChange,
  availableModels,
  selectedModelProvider,
  selectedModelName,
  onSelectModel,
  enableThinking,
  onEnableThinking,
  reasoningEffort,
  onReasoningEffortChange,
  turnCostUsd = null,
  conversationCostUsd = null,
  historySent = null,
}: ChatInputAreaProps) {
  /** The mention list is open: it takes Enter. */
  const [picking, setPicking] = useState(false);
  const modelOptions = useMemo(() => {
    const offered = (availableModels || []).filter(isOfferedModel);
    const shared = sharedDisplayNames(offered);
    const items = offered
      .map((m) => {
        const provider = String(m.provider || "").trim();
        const name = String(m.name || "").trim();
        if (!provider || !name) return null;
        const withId = shared.has(`${provider}\u0000${String(m.display_name || "").trim()}`);
        const text = modelOptionLabel(provider, name, m.display_name, withId);
        const option: ModelSelectOption = {
          value: encodeModelValue(provider, name),
          label: text,
          modelId: name,
          title: name,
        };
        return option;
      })
      .filter((item): item is ModelSelectOption => item != null)
      .sort((a, b) => a.label.localeCompare(b.label));
    const selectedProvider = String(selectedModelProvider || "").trim();
    const selectedName = String(selectedModelName || "").trim();
    if (selectedProvider && selectedName) {
      const selectedValue = encodeModelValue(selectedProvider, selectedName);
      if (!items.some((item) => item.value === selectedValue)) {
        const text = modelOptionLabel(selectedProvider, selectedName);
        items.unshift({
          value: selectedValue,
          label: text,
          modelId: selectedName,
          title: selectedName,
        });
      }
    }
    return [{ label: "Auto", value: "" }, ...items];
  }, [availableModels, selectedModelProvider, selectedModelName]);

  const selectedModelValue = useMemo(() => {
    const provider = String(selectedModelProvider || "").trim();
    const name = String(selectedModelName || "").trim();
    if (!provider || !name) return undefined;
    return encodeModelValue(provider, name);
  }, [selectedModelProvider, selectedModelName]);

  const thinkingAlwaysOn = useMemo(
    () => treatsThinkingAsAlwaysOn(selectedModelProvider, selectedModelName),
    [selectedModelProvider, selectedModelName],
  );
  const thinkingEnabled = thinkingAlwaysOn || enableThinking;
  const effortValue: ReasoningEffort = thinkingAlwaysOn ? "max" : reasoningEffort;
  const costTotals = [
    { key: "turn", label: "Reply", amount: formatCostUsd(turnCostUsd) },
    { key: "conversation", label: "Chat", amount: formatCostUsd(conversationCostUsd) },
  ].filter((row) => row.amount);
  const historyText = historySent ? describeHistorySent(historySent) : null;
  // One Thinking select: Off, or the effort to think at.
  const thinkingOptions: Array<{ value: ReasoningEffort | "off"; label: string }> = thinkingAlwaysOn
    ? [{ value: "max" as const, label: "Max (required)" }]
    : [
        { value: "off" as const, label: "Off" },
        { value: "low" as const, label: "Low" },
        { value: "medium" as const, label: "Medium" },
        { value: "high" as const, label: "High" },
        { value: "xhigh" as const, label: "Extra High" },
        { value: "max" as const, label: "Max" },
      ];

  /**
   * Custom upload handler for the Attachments component.
   * Handles the actual file upload to /api/v1/artifacts and updates draft state.
   */
  const handleCustomRequest = async ({ file, onProgress, onSuccess, onError }: any) => {
    const fileObj: any = file;
    const actualFile: File | undefined =
      fileObj instanceof File ? fileObj : (fileObj?.originFileObj as File | undefined);

    if (!actualFile) {
      onError?.(new Error("No file object found"));
      return;
    }

    const tempUid = `temp-${randomId()}`;
    setDraftUploads((prev) => [
      ...prev,
      {
        uid: tempUid,
        name: actualFile.name,
        size: actualFile.size,
        type: actualFile.type || "application/octet-stream",
        status: "uploading",
        percent: 0
      }
    ]);

    try {
      onProgress?.({ percent: 0 });
      setDraftUploads((prev) =>
        prev.map((d) => (d.uid === tempUid ? { ...d, percent: 0 } : d))
      );
      const uploaded = await handleUpload(actualFile);
      onProgress?.({ percent: 100 });
      setDraftUploads((prev) =>
        prev.map((d) => (d.uid === tempUid ? { ...d, percent: 100 } : d))
      );
      onSuccess?.({}, fileObj);
      setDraftUploads((prev) => prev.filter((d) => d.uid !== tempUid));
      if (uploaded.derivations_pending) {
        if (String(uploaded.content_type || "").startsWith("video/")) {
          message.success(`Uploaded ${uploaded.filename} — processing keyframes & transcript…`);
        } else {
          message.success(`Uploaded ${uploaded.filename} — processing…`);
        }
      } else {
        message.success(`Uploaded ${uploaded.filename}`);
      }
    } catch (error) {
      setDraftUploads((prev) =>
        prev.map((d) =>
          d.uid === tempUid
            ? { ...d, status: "error", error: (error as any)?.message || "Upload failed" }
            : d
        )
      );
      message.error(`Upload failed: ${(error as any)?.message || "unknown error"}`);
      onError?.(error as Error);
    }
  };

  /** Send, or queue, what is written and attached, unless there is nothing yet or a file is still uploading. */
  const submit = (value: string, send: () => void) => {
    if (disabled) return;
    // Files alone may be sent.
    if (!value.trim() && fileCardList.length === 0) return;
    if (draftUploads.some((d) => d.status === "uploading")) {
      message.warning("Please wait for uploads to finish before sending.");
      return;
    }
    send();
  };
  const hasDraft = Boolean(inputValue.trim()) || fileCardList.length > 0;
  const queueKeys = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘Enter" : "Ctrl+Enter";

  return (
    <div className="input-area">
      {/* Collapsible Attachments panel */}
      {showAttachments && (
        <div 
          style={{ 
            padding: "12px 16px",
            background: token.colorBgElevated,
            borderRadius: 8,
            marginBottom: 8,
            border: `1px solid ${token.colorBorder}`
          }}
        >
          <Flex justify="space-between" align="center" style={{ marginBottom: 8 }}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {fileCardList.length > 0
                ? `${fileCardList.length} file${fileCardList.length > 1 ? 's' : ''} attached`
                : 'Attach files'
              }
            </Text>
            <Button
              type="text"
              size="small"
              aria-label="Close attachments"
              icon={<CloseOutlined />}
              onClick={() => setShowAttachments(false)}
            />
          </Flex>
          <Attachments
            ref={attachmentsRef}
            items={fileCardList}
            placeholder={{
              icon: <CloudUploadOutlined style={{ fontSize: 24, color: token.colorTextSecondary }} />,
              title: "Drop files here or click to upload",
              description: "Supports images, PDFs, and documents"
            }}
            customRequest={handleCustomRequest}
            onChange={onAttachmentsChange}
            maxCount={5}
          />
        </div>
      )}
      <Suggestion<string>
        block
        onOpenChange={setPicking}
        items={(query) => mentionable(mentionRows, conversationId, query || "")
          .map((m) => ({ value: m.id, label: m.title }))}
        onSelect={(id) => {
          const picked = mentionable(mentionRows, conversationId, mentionQuery(inputValue) || "").find((m) => m.id === id);
          if (!picked) return;
          onMention(picked);
          setInputValue(withMention(inputValue, picked.title));
        }}
      >
        {({ onTrigger, onKeyDown }) => (
          <Sender
              value={inputValue}
              // The one framed box in the chat: antd's border color, and the elevated background
              // one step up from the chat's container surface (Ant Design X's own border token
              // is too faint).
              style={{ borderColor: token.colorBorder, background: token.colorBgElevated }}
              disabled={disabled}
              prefix={
                <Space size={4}>
                  <Badge count={fileCardList.length} size="small" offset={[0, 4]}>
                    <Button
                      type="text"
                      aria-label={fileCardList.length > 0 ? `Attach files (${fileCardList.length} attached)` : "Attach files"}
                      aria-expanded={showAttachments}
                      title="Attach files"
                      icon={<PaperClipOutlined style={{ fontSize: 18, color: showAttachments ? token.colorPrimary : undefined }} />}
                      onClick={() => setShowAttachments((prev) => !prev)}
                      disabled={disabled}
                    />
                  </Badge>
                </Space>
              }
              onSubmit={(value) => submit(String(value || ""), onSend)}
              onKeyDown={(event) => {
                // An open mention list takes the arrows, Enter and Escape.
                if (picking) {
                  onKeyDown(event);
                  if (event.key === "Enter") return false;
                }
                if (event.key !== "Enter" || !(event.metaKey || event.ctrlKey) || event.nativeEvent.isComposing) return;
                event.preventDefault();
                submit(inputValue, isRequesting ? onQueue : onSend);
                return false;
              }}
              suffix={(_, { components: { SendButton } }) =>
                isRequesting ? (
                  <Space size={4}>
                    {hasDraft ? (
                      <Tooltip title={`Runs as its own turn after this one (${queueKeys})`}>
                        <Button size="small" type="text" onClick={() => submit(inputValue, onQueue)}>Queue</Button>
                      </Tooltip>
                    ) : null}
                    <Button
                      shape="circle"
                      aria-label="Stop response"
                      title="Stop response"
                      icon={<StopOutlined />}
                      onClick={onStop}
                    />
                    {hasDraft ? <SendButton aria-label="Send to the running turn" title="Send to the running turn (Enter)" /> : null}
                  </Space>
                ) : (
                  <SendButton aria-label="Send message" title="Send message" />
                )
              }
              onChange={(value) => {
                setInputValue(value as string);
                const query = mentionQuery(value as string);
                if (query !== null && mentionable(mentionRows, conversationId, query).length > 0) onTrigger(query);
                else onTrigger(false);
              }}
              placeholder={
                disabled
                  ? "Please log in to send messages..."
                  : compact
                    ? "Message"
                    : isRequesting
                      ? `Message the agent while it works... (Enter to send, ${queueKeys} to queue)`
                    : "Type your message... (Enter to send, Shift+Enter for new line)"
              }
            />
        )}
      </Suggestion>
      <Flex className="input-model-row" align="center" justify="space-between" gap={12} wrap="wrap">
        <Flex align="center" gap={12} wrap="wrap">
          <Select
              className="input-model-select muted-until-hover-select"
            size="small"
            aria-label="Model"
            popupMatchSelectWidth={false}
            classNames={{ popup: { root: "input-model-popup" } }}
            showSearch
            allowClear
            placeholder="Model (auto)"
            filterOption={(input, option) => modelOptionMatches(input, option as ModelSelectOption | undefined)}
            optionRender={(option) => modelSelectLabel(String(option.value ?? ""), String(option.label ?? ""), availableModels)}
            labelRender={(props) => modelSelectLabel(String(props.value ?? ""), String(props.label ?? ""), availableModels)}
            options={modelOptions}
            value={selectedModelValue}
            onChange={(value) => {
              if (!value) {
                onSelectModel("", "");
                return;
              }
              const next = decodeModelValue(String(value));
              onSelectModel(next.provider, next.name);
            }}
          />
          <Tooltip title={thinkingAlwaysOn ? "Thinking is always on for Kimi K3." : undefined}>
            <Select
              className="input-thinking-select muted-until-hover-select"
              size="small"
              aria-label="Thinking"
              popupMatchSelectWidth={false}
              value={thinkingEnabled ? effortValue : "off"}
              disabled={thinkingAlwaysOn}
              options={thinkingOptions}
              labelRender={(props) => (
                <span className="input-thinking-value">
                  <BrainOutlined aria-hidden />
                  <span>{props.label}</span>
                </span>
              )}
              onChange={(v) => {
                if (v === "off") {
                  onEnableThinking(false);
                  return;
                }
                onReasoningEffortChange((v as ReasoningEffort) || "medium");
                if (!enableThinking) onEnableThinking(true);
              }}
            />
          </Tooltip>
        </Flex>
        {(costTotals.length > 0 || historyText) && (
          <Flex className="input-cost-totals" align="center" gap={12} wrap="wrap">
            {historyText && (
              <Tooltip
                styles={{ root: { maxWidth: 460 } }}
                title={
                  <div className="input-history-detail" style={{ display: "grid", gap: 4 }}>
                    {historyText.details.map((line) => (
                      <div key={line}>{line}</div>
                    ))}
                  </div>
                }
              >
                <Text
                  type="secondary"
                  className="input-history-sent"
                  style={{ fontSize: 12, whiteSpace: "nowrap", cursor: "help" }}
                >
                  {historyText.summary}
                </Text>
              </Tooltip>
            )}
            {costTotals.map((row) => (
              <Text key={row.key} type="secondary" style={{ fontSize: 12, whiteSpace: "nowrap" }}>
                {row.label} {row.amount}
              </Text>
            ))}
          </Flex>
        )}
      </Flex>
    </div>
  );
}

