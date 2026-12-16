/**
 * Motet - Chat Explorer - Chat Input Area
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     Message composition area with file attachment and model controls.
 *
 *     Components:
 *     1. Model select: single searchable list of ``provider : model`` options
 *        (plus Auto). An option shows the model's display name; its API id is
 *        the hover title, matches a search, and shows in parentheses only when
 *        another model of the provider has the same display name. A key icon
 *        marks providers with an API key; models
 *        without a key stay listed but cannot be selected. The Thinking
 *        select sits to the right. Priced totals for the reply ("Reply") and
 *        the conversation ("Chat") align to the right of the same row.
 *
 *     2. Sender: Text input with send button, the one bordered box in the chat
 *        (antd's border color, and the elevated background one step up from
 *        the chat's container surface)
 *        - Supports Enter to send, Shift+Enter for new line
 *        - Shows loading state during request; the action button is named
 *          "Send message", or "Stop response" while a turn runs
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
 *     - Prevents double-submit during request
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
 *     - Model override is one searchable select of ``provider : model`` values
 *       below the sender. Clearing it (or choosing Auto) leaves routing to the backend.
 *     - ``has_api_key`` from ``GET /api/v1/models`` drives the key icon; models
 *       that ``requires_api_key`` and lack a key are listed but disabled.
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
import React, { useMemo } from "react";
import { Button, Flex, message, Select, Tooltip, Typography, Badge, Space } from "antd";
import { Attachments, Sender } from "@ant-design/x";
import { PaperClipOutlined, CloseOutlined, CloudUploadOutlined, KeyOutlined } from "@ant-design/icons";
import { BrainOutlined } from "./icons";
import { randomId, type DraftUploadItem } from "@motet/ui-common";
import {
  treatsThinkingAsAlwaysOn,
  type ReasoningEffort,
  describeHistorySent,
  formatCostUsd,
  type HistorySent,
} from "@motet/client";

const { Text } = Typography;

const MODEL_VALUE_SEP = "\u001f";

type ModelInfo = {
  provider: string;
  name: string;
  display_name?: string;
  requires_api_key?: boolean;
  has_api_key?: boolean;
};

type ModelSelectOption = {
  value: string;
  label: string;
  /** Model API id, matched by search alongside the label. */
  modelId?: string;
  disabled?: boolean;
  title?: string;
};

function modelCredentialFlags(model: ModelInfo): { showKey: boolean; disabled: boolean } {
  if (typeof model.has_api_key !== "boolean") {
    return { showKey: false, disabled: false };
  }
  const requiresKey = model.requires_api_key !== false;
  return {
    showKey: Boolean(model.has_api_key),
    disabled: requiresKey && !model.has_api_key,
  };
}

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
  return modelOptionNode(text, model ? modelCredentialFlags(model).showKey : false);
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
  /** Callback to send the message */
  onSend: () => void;
  /** Stop the turn in progress (the Sender's stop button while isRequesting). */
  onStop?: () => void;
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
  const modelOptions = useMemo(() => {
    const shared = sharedDisplayNames(availableModels || []);
    const items = (availableModels || [])
      .map((m) => {
        const provider = String(m.provider || "").trim();
        const name = String(m.name || "").trim();
        if (!provider || !name) return null;
        const withId = shared.has(`${provider}\u0000${String(m.display_name || "").trim()}`);
        const text = modelOptionLabel(provider, name, m.display_name, withId);
        const { disabled } = modelCredentialFlags(m);
        const option: ModelSelectOption = {
          value: encodeModelValue(provider, name),
          label: text,
          modelId: name,
          disabled,
          title: disabled ? `${name}: no API key configured for this provider` : name,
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
      <Sender
        value={inputValue}
        // The one framed box in the chat: antd's border color, and the elevated background
        // one step up from the chat's container surface (Ant Design X's own border token
        // is too faint).
        style={{ borderColor: token.colorBorder, background: token.colorBgElevated }}
        loading={isRequesting}
        onCancel={onStop}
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
        onSubmit={(value) => {
          // Block if disabled (e.g., not authenticated)
          if (disabled) return;
          // Guard against accidental double-submit
          if (isRequesting) return;
          const trimmed = String(value || "").trim();
          // Allow sending if there are attachments even if text is empty
          if (!trimmed && fileCardList.length === 0) return;
          
          if (draftUploads.some((d) => d.status === "uploading")) {
            message.warning("Please wait for uploads to finish before sending.");
            return;
          }
          
          onSend();
        }}
        suffix={(_, { components: { SendButton, LoadingButton } }) =>
          isRequesting ? (
            <LoadingButton aria-label="Stop response" title="Stop response" />
          ) : (
            <SendButton aria-label="Send message" title="Send message" />
          )
        }
        onChange={(value) => setInputValue(value as string)}
        placeholder={
          disabled
            ? "Please log in to send messages..."
            : compact
              ? "Message"
              : "Type your message... (Enter to send, Shift+Enter for new line)"
        }
      />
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
              const chosen = modelOptions.find((item) => item.value === value);
              if (chosen?.disabled) return;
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

