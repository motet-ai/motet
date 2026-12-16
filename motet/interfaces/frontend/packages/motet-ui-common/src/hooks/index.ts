/**
 * Motet - Motet UI Common - Hooks Index
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Public exports for shared React hooks.
 */

export { useAuth, buildHeaders, buildAuthHeaders } from "./useAuth";
export type { UseAuthOptions } from "./useAuth";
export {
  clearSsoTokens,
  preferredSsoAccessToken,
  readSsoTokens,
  ssoTokenKeys,
  writeSsoTokens,
} from "./ssoTokenStorage";
export type { SsoTokenKeys, SsoTokens } from "./ssoTokenStorage";
export {
  adoptOrganizationFromUrl,
  enterOrganizationFromUrl,
  chooseOrganization,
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
} from "./tabOrganization";
export type { AdoptOrganizationOptions, PathOrganization, PathOrganizationStatus } from "./tabOrganization";
export { decodeJwtPayload } from "./jwtClaims";
export {
  createAuthSession,
  getAuthSession,
  installAuthSession,
  sessionExpiredResponse,
  SESSION_EXPIRED_CODE,
  SESSION_EXPIRED_MESSAGE,
} from "./authSession";
export type {
  AuthSession,
  AuthSessionEvent,
  AuthSessionListener,
  AuthSessionOptions,
} from "./authSession";

export { useEventBus } from "./useEventBus";
export type { UseEventBusOptions } from "./useEventBus";

export { useAttachments } from "./useAttachments";

export { useConversationManager, computeInitialConversations } from "./useConversationManager";
export {
  normalizeAgentId,
  scopeStorageKey,
  scopeListCacheKey,
  scopeKey,
  isAuthenticated,
  authIdentityKey,
  jwtSubject,
  jwtTenant,
  planConversationListSync,
  cachedConversationsFor,
} from "./useConversationManager";
export type {
  ConversationEntry,
  ConversationStore,
  ConversationListScope,
  UseConversationManagerOptions,
  ConversationListSyncPlan,
} from "./useConversationManager";

export {
  claimConversationCaches,
  clearConversationCaches,
  conversationCacheOwnerKey,
  conversationCachePrefix,
} from "./conversationCacheStorage";

export { useProjectSelection } from "./useProjectSelection";
export type { UseProjectSelectionOptions } from "./useProjectSelection";
export {
  displayedProject,
  readRememberedProject,
  rememberProject,
  requestProjectFor,
  showsProjectPicker,
  withRequestProject,
} from "./projectSelection";
export type { ProjectOption } from "./projectSelection";

export { useRequestContext } from "./useRequestContext";
export type { UseRequestContextOptions } from "./useRequestContext";
export {
  defaultRequestOverrides,
  effectiveOverridesForRequest,
  isSavedOverrideModelUsable,
} from "./requestContextStorage";
export type { OverrideCatalogModel, OverridesByConversation } from "./requestContextStorage";

export { RecordsFeedProvider, useRecordsChanged } from "./useRecordsChanged";
export type { RecordsFeedProviderProps, UseRecordsChangedOptions } from "./useRecordsChanged";
export { useIdleSignOut, useActivityStamp, ACTIVITY_EVENTS } from "./useIdleSignOut";
export type { UseIdleSignOutOptions } from "./useIdleSignOut";
