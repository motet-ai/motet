/**
 * Motet - Motet UI Common - Signed-Out Page
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-28
 *
 * Description:
 *     Full-page signed-out landing used when the user is not authenticated.
 *     The app shell is not rendered, so session data is not left on screen.
 *     Variants: ``welcome`` (first visit), ``signed_out`` (after Logout) and
 *     ``expired`` (the session ended and could not be refreshed; shown when
 *     the automatic sign-in redirect did not happen). Under the sign-in
 *     buttons are two plain links that need no sign-in: Docs (``/help``,
 *     which the API redirects to the documentation) and ``/llms.txt``, the
 *     stack's page for AI agents and programs.
 *
 * Dependencies:
 *     - Ant Design: Button, Card, Space, Typography, theme
 *     - @ant-design/icons: KeyOutlined, LoginOutlined, MoonOutlined, SunOutlined
 *
 * Usage:
 *     import { SignedOutPage } from "@motet/ui-common";
 *
 *     if (!isAuthenticated) {
 *       return (
 *         <SignedOutPage
 *           variant={sessionExpired ? "expired" : signedOut ? "signed_out" : "welcome"}
 *           onSsoLogin={handleSsoLogin}
 *           onOpenAuthModal={() => setShowAuthModal(true)}
 *         />
 *       );
 *     }
 *
 * Notes:
 *     Render this instead of the authenticated shell. Keep AuthModal as a
 *     sibling so the API key / JWT path still works.
 */

import { Button, Card, Space, Typography, theme } from "antd";
import { KeyOutlined, LoginOutlined, MoonOutlined, SunOutlined } from "@ant-design/icons";

const { Title, Paragraph, Text } = Typography;
const { useToken } = theme;

export type SignedOutVariant = "welcome" | "signed_out" | "expired" | "idle";

export interface SignedOutPageProps {
  /** Open the SSO login popup */
  onSsoLogin: () => void;
  /** Open the manual API key / JWT modal */
  onOpenAuthModal: () => void;
  /** welcome = first visit; signed_out = after Logout; expired = the session ended; idle = signed out after a time without activity */
  variant?: SignedOutVariant;
  /** App name shown in the description (e.g. Administration, Chat Explorer) */
  productLabel?: string;
  /** Motet wordmark image URL */
  logoSrc?: string;
  /** Current theme, for the optional toggle */
  isDarkMode?: boolean;
  /** Theme toggle; omit to hide the control */
  onToggleDarkMode?: () => void;
  /** Where the Docs link goes; the API redirects ``/help`` to the documentation. null hides it */
  docsHref?: string | null;
  /** The stack's page for AI agents and programs. null hides it */
  agentsHref?: string | null;
}

function copyFor(variant: SignedOutVariant, productLabel?: string): { title: string; description: string } {
  const product = productLabel || "Motet";
  if (variant === "expired") {
    return {
      title: "Your session has expired",
      description: `Sign in again to keep using ${product}.`,
    };
  }
  if (variant === "idle") {
    return {
      title: "You were signed out",
      description: `Nobody used ${product} for a while, so it signed you out. Sign in again to continue.`,
    };
  }
  if (variant === "signed_out") {
    return {
      title: "You've been signed out",
      description: `Sign in again to use ${product}.`,
    };
  }
  return {
    title: "Sign in to continue",
    description: `You need to be signed in to use ${product}.`,
  };
}

/**
 * Full-page signed-out / sign-in landing. Does not render a modal or mask.
 */
export function SignedOutPage({
  onSsoLogin,
  onOpenAuthModal,
  variant = "welcome",
  productLabel,
  logoSrc,
  isDarkMode,
  onToggleDarkMode,
  docsHref = "/help",
  agentsHref = "/llms.txt",
}: SignedOutPageProps) {
  const { token } = useToken();
  const { title, description } = copyFor(variant, productLabel);

  return (
    <div
      style={{
        minHeight: "100vh",
        width: "100%",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        padding: 24,
        background: token.colorBgLayout,
        position: "relative",
      }}
    >
      {onToggleDarkMode ? (
        <Button
          type="text"
          aria-label={isDarkMode ? "Switch to light mode" : "Switch to dark mode"}
          icon={isDarkMode ? <SunOutlined /> : <MoonOutlined />}
          onClick={onToggleDarkMode}
          style={{ position: "absolute", top: 16, right: 16 }}
        />
      ) : null}

      <Card
        style={{
          width: "100%",
          maxWidth: 420,
          background: token.colorBgContainer,
          borderColor: token.colorBorderSecondary,
        }}
        styles={{ body: { padding: 32 } }}
      >
        <Space orientation="vertical" size="large" style={{ width: "100%" }}>
          <div>
            {logoSrc ? (
              <img
                src={logoSrc}
                alt="Motet"
                style={{ height: 28, display: "block", marginBottom: 20 }}
              />
            ) : (
              <Text strong style={{ fontSize: 18, display: "block", marginBottom: 20 }}>
                Motet
              </Text>
            )}
            <Title level={3} style={{ margin: 0 }}>
              {title}
            </Title>
            <Paragraph type="secondary" style={{ marginTop: 8, marginBottom: 0 }}>
              {description}
            </Paragraph>
          </div>

          <Space orientation="vertical" size="middle" style={{ width: "100%" }}>
            <Button
              type="primary"
              size="large"
              icon={<LoginOutlined />}
              onClick={onSsoLogin}
              block
            >
              Sign in with SSO
            </Button>
            <Button
              size="large"
              icon={<KeyOutlined />}
              onClick={onOpenAuthModal}
              block
            >
              Use an API key or JWT
            </Button>
          </Space>

          {docsHref || agentsHref ? (
            <Space size="middle" wrap style={{ fontSize: 13 }}>
              {docsHref ? (
                <a href={docsHref} target="_blank" rel="noopener">
                  Docs
                </a>
              ) : null}
              {agentsHref ? (
                <Text type="secondary" style={{ fontSize: 13 }}>
                  AI agents: read <a href={agentsHref}>{agentsHref}</a>
                </Text>
              ) : null}
            </Space>
          ) : null}
        </Space>
      </Card>
    </div>
  );
}
