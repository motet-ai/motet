/**
 * Motet - Chat Explorer - Turn Error Notice
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-08
 *
 * Description:
 *     Notice for a failure the app needs to show: a chat turn that did not
 *     complete, or a conversation list or history request that failed. It is
 *     an antd Alert, not assistant markdown, so a platform failure never
 *     reads as the agent's reply. Shows the API's user-safe message, a
 *     "Try again in N seconds." hint when the API gave one, and a Retry
 *     button when the failure is retryable.
 *
 * Dependencies:
 *     - antd: Alert, Button
 *     - @motet/client: ChatTurnError, retryAfterHint
 *
 * Usage:
 *     <TurnErrorNotice
 *       error={turnError}
 *       title="The reply could not be completed"
 *       onRetry={retryLastTurn}
 *       retryLabel="Retry the last message"
 *       retryDisabled={isRequesting}
 *     />
 *
 * Notes:
 *     - Retryable failures render as a warning, others as an error
 *     - The Retry button carries an explicit aria-label (retryLabel)
 */
import type { CSSProperties } from "react";
import { Alert, Button } from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import { retryAfterHint, type ChatTurnError } from "@motet/client";

export interface TurnErrorNoticeProps {
  /** Normalized failure from the stream or API client. */
  error: ChatTurnError;
  /** Short heading; the API message goes in the body. Null shows the message as the heading. */
  title?: string | null;
  /** Resend / reload action. The button shows only when the error is retryable. */
  onRetry?: () => void;
  /** Accessible name for the Retry button. */
  retryLabel?: string;
  /** Disable Retry (e.g. while another turn is running). */
  retryDisabled?: boolean;
  /** Show Retry even when the API did not mark the error retryable. */
  alwaysOfferRetry?: boolean;
  style?: CSSProperties;
}

export function TurnErrorNotice({
  error,
  title = "The reply could not be completed",
  onRetry,
  retryLabel = "Retry",
  retryDisabled,
  alwaysOfferRetry,
  style,
}: TurnErrorNoticeProps) {
  const hint = retryAfterHint(error);
  const canRetry = Boolean(onRetry) && (error.retryable || alwaysOfferRetry);
  return (
    <Alert
      type={error.retryable ? "warning" : "error"}
      showIcon
      title={title ?? error.message}
      description={
        title === null ? (
          hint || undefined
        ) : (
          <>
            <div>{error.message}</div>
            {hint ? <div style={{ marginTop: 4, opacity: 0.85 }}>{hint}</div> : null}
          </>
        )
      }
      action={
        canRetry ? (
          <Button
            size="small"
            icon={<ReloadOutlined />}
            onClick={onRetry}
            disabled={retryDisabled}
            aria-label={retryLabel}
          >
            Retry
          </Button>
        ) : undefined
      }
      style={style}
    />
  );
}
