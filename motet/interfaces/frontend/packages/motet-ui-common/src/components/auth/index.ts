/**
 * Motet - Motet UI Common - Auth Components Index
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     Public exports for shared authentication UI.
 */

export { AuthModal } from "./AuthModal";
export type { AuthModalProps } from "./AuthModal";
export { UserIdentityLabel } from "./UserIdentityLabel";
export type { UserIdentityLabelProps } from "./UserIdentityLabel";
export {
  formatSignedInAs,
  formatUserIdentity,
  organizationLabel,
} from "./identityDisplay";

export { SignedOutPage } from "./SignedOutPage";
export type { SignedOutPageProps, SignedOutVariant } from "./SignedOutPage";

export {
  SIGNED_OUT_STORAGE_KEY,
  signedOutStorageKey,
  markSignedOut,
  clearSignedOutFlag,
  wasSignedOut,
  signedOutReason,
  appLogoutRedirectUri,
  finishRemoteLogout,
} from "./signedOutSession";
export type { SignedOutReason } from "./signedOutSession";

export { RequireAuthority, authorityFromIdentity, hasAuthority, NO_AUTHORITY } from "./RequireAuthority";
export { organizationChoiceLabel, organizationMenuItems, useOwnOrganizations } from "./organizationMenu";
export type { OwnOrganization } from "./organizationMenu";
export type { Authority, AuthorityNeed, IgnoredRole, RequireAuthorityProps } from "./RequireAuthority";
export { NotInOrganizationPage, usePathOrganization } from "./NotInOrganizationPage";
export type { NotInOrganizationPageProps } from "./NotInOrganizationPage";
