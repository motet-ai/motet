/**
 * Motet - Motet UI Common
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Shared UI components, hooks, types, and utilities for Motet applications.
 *     This package provides common functionality used across chat-explorer,
 *     ops-dashboard, and other Motet frontend applications.
 *
 * Usage:
 *     import { useAuth, AuthModal, SignedOutPage, AuthState } from "@motet/ui-common";
 */

// Types
export type { AuthState } from "./types";
export { defaultAuthState } from "./types";
export type { AttachmentState, DraftUploadItem, PresetIcons } from "./types";
export { inferPresetIcon, inferFileCardProps } from "./types";

// Hooks
export { useAuth, buildHeaders, buildAuthHeaders } from "./hooks";
export type { UseAuthOptions } from "./hooks";
export {
  clearSsoTokens,
  preferredSsoAccessToken,
  readSsoTokens,
  ssoTokenKeys,
  writeSsoTokens,
} from "./hooks";
export type { SsoTokenKeys, SsoTokens } from "./hooks";
export type { AdoptOrganizationOptions, PathOrganization, PathOrganizationStatus } from "./hooks";
export {
  adoptOrganizationFromUrl,
  enterOrganizationFromUrl,
  chooseOrganization,
  decodeJwtPayload,
  jwtMemberships,
  organizationUrl,
  ORGANIZATION_HEADER,
  ORGANIZATION_ID_PATTERN,
  organizationBasePath,
  organizationFromPath,
  resolvePathOrganization,
  readTabOrganization,
  SSO_TOKEN_PREFIX,
  switchOrganization,
  tabOrganizationFor,
  writeTabOrganization,
} from "./hooks";
export {
  createAuthSession,
  getAuthSession,
  installAuthSession,
  sessionExpiredResponse,
  SESSION_EXPIRED_CODE,
  SESSION_EXPIRED_MESSAGE,
} from "./hooks";
export type {
  AuthSession,
  AuthSessionEvent,
  AuthSessionListener,
  AuthSessionOptions,
} from "./hooks";
export { useEventBus } from "./hooks";
export type { UseEventBusOptions } from "./hooks";
export { useAttachments } from "./hooks";
export { useConversationManager, computeInitialConversations, scopeStorageKey } from "./hooks";
export { normalizeAgentId, jwtTenant, authIdentityKey } from "./hooks";
export { claimConversationCaches, clearConversationCaches, conversationCachePrefix } from "./hooks";
export type {
  ConversationEntry,
  ConversationStore,
  ConversationListScope,
  UseConversationManagerOptions,
} from "./hooks";
export { useProjectSelection, showsProjectPicker, withRequestProject } from "./hooks";
export type { UseProjectSelectionOptions, ProjectOption } from "./hooks";
export { useRequestContext } from "./hooks";
export type { UseRequestContextOptions } from "./hooks";
export {
  defaultRequestOverrides,
  effectiveOverridesForRequest,
  isSavedOverrideModelUsable,
} from "./hooks";
export type { OverrideCatalogModel, OverridesByConversation } from "./hooks";
export { RecordsFeedProvider, useRecordsChanged } from "./hooks";
export type { RecordsFeedProviderProps, UseRecordsChangedOptions } from "./hooks";

// Components
export {
  AuthModal,
  UserIdentityLabel,
  formatSignedInAs,
  formatUserIdentity,
  organizationLabel,
  SignedOutPage,
  RequireAuthority,
  authorityFromIdentity,
  hasAuthority,
  NO_AUTHORITY,
  SIGNED_OUT_STORAGE_KEY,
  signedOutStorageKey,
  markSignedOut,
  clearSignedOutFlag,
  wasSignedOut,
  signedOutReason,
  appLogoutRedirectUri,
  finishRemoteLogout,
  organizationChoiceLabel,
  organizationMenuItems,
  useOwnOrganizations,
  NotInOrganizationPage,
  usePathOrganization,
} from "./components";
export type {
  AuthModalProps,
  UserIdentityLabelProps,
  SignedOutPageProps,
  SignedOutVariant,
  Authority,
  AuthorityNeed,
  IgnoredRole,
  RequireAuthorityProps,
  OwnOrganization,
  NotInOrganizationPageProps,
} from "./components";
export { MermaidBlock, renderMarkdownWithMermaid } from "./components";
export { CallSummaryView, LabelledLine } from "./components";
export type { CallSummaryViewProps } from "./components";
export { RenameModal } from "./components";
export type { RenameModalProps } from "./components";
export { MediaRenderer, TurnSources } from "./components";
export type { MediaRendererProps, TurnSourcesProps } from "./components";

// Utils
export { randomId, debugLog } from "./utils";
export { RECORDS_FALLBACK_MS, pollEvery } from "./utils";
export { IdleWatch, recordActivity, lastSharedActivity, ACTIVITY_STORAGE_KEY } from "./utils";
export type { IdleWatchOptions } from "./utils";
export { useIdleSignOut, useActivityStamp } from "./hooks";
export type { UseIdleSignOutOptions } from "./hooks";
export type { SignedOutReason } from "./components/auth";
