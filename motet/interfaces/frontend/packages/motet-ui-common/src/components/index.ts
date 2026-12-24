/**
 * Motet - Motet UI Common - Components Index
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-23
 *
 * Description:
 *     Public exports for shared UI components.
 */

// Auth components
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
} from "./auth";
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
} from "./auth";

// Markdown + Mermaid rendering
export { MermaidBlock, renderMarkdownWithMermaid } from "./markdown";

// The lockbox: a person's entries and the token field
export { InfoTip, LockboxEntries, OrganizationServers, TokenField, linkParts } from "./lockbox";
export type { HelpPart, InfoTipProps, LockboxEntriesProps, TokenFieldProps } from "./lockbox";

// A waiting call in words
export { CallSummaryView, LabelledLine } from "./CallSummaryView";
export type { CallSummaryViewProps } from "./CallSummaryView";

// Modals
export { RenameModal } from "./RenameModal";
export type { RenameModalProps } from "./RenameModal";

// Artifact RAG controls

// Media rendering (canonical media parts: generated images, etc.)
export { MediaRenderer } from "./MediaRenderer";
export type { MediaRendererProps } from "./MediaRenderer";
export { TurnSources } from "./TurnSources";
export type { TurnSourcesProps } from "./TurnSources";
