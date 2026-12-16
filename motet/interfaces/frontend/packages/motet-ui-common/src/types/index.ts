/**
 * Motet UI Common - Shared Types
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Types Motet's own apps share: the credentials state their sign-in
 *     keeps, and the state of a file being attached to a message. The chat
 *     stream's types are in @motet/client.
 *
 * Dependencies:
 *     - ./attachments: attachment state and file-card helpers
 *
 * Usage:
 *     import type { AuthState, AttachmentState } from "@motet/ui-common/types";
 */

// ─────────────────────────────────────────────────────────────────────────────
// AUTHENTICATION TYPES
// ─────────────────────────────────────────────────────────────────────────────

/**
 * Authentication credentials state.
 * Multiple auth methods are supported with priority: JWT > Service Account > API Key > Dev Headers
 */
export type AuthState = {
  /** JWT token from SSO/Keycloak (Bearer auth) */
  jwt: string;
  /** Service account token for machine-to-machine auth */
  serviceAccountToken: string;
  /** Principal ID for dev mode (X-Principal-Id header) */
  principal: string;
  /** Tenant ID for dev mode (X-Tenant-Id header) */
  tenant: string;
  /** Comma-separated roles for dev mode (X-Roles header) */
  roles: string;
  /** API key for simple auth (X-API-Key header) */
  apiKey: string;
  /**
   * Project the request works in (X-Project-Id header). Set by the app on
   * the auth it hands to request hooks, never persisted; absent means the
   * token's project, else ``default``.
   */
  project?: string;
};

/** Default auth state for new users (no credentials, dev mode fallbacks). */
export const defaultAuthState: AuthState = {
  jwt: "",
  serviceAccountToken: "",
  principal: "demo-user",
  tenant: "default",
  roles: "",
  apiKey: ""
};

// ─────────────────────────────────────────────────────────────────────────────
// ATTACHMENT TYPES
// ─────────────────────────────────────────────────────────────────────────────

export type {
  AttachmentState,
  DraftUploadItem,
  PresetIcons,
  VideoDerivationStatus,
  VideoDerivationTrackStatus,
} from "./attachments";
export {
  inferPresetIcon,
  inferFileCardProps,
  initialVideoDerivationStatus,
  formatVideoDerivationProcessingStep,
  formatVideoDerivationReadyDescription,
  videoDerivationTrackFromEventStatus,
} from "./attachments";
