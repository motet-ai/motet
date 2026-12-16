/**
 * Motet - Ops Dashboard - Page intro
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-09
 *
 * Description:
 *     The one line under a Manage page's title that says what the page is
 *     for, with an optional "How this works" link to the guide that
 *     explains the rules behind it. Pages keep the rules a reader needs
 *     to act in the dialogs where they act; the guide holds the rest.
 *
 * Usage:
 *     <PageIntro guide={GUIDES.privacy}>Who may read your people's data and how long it is kept.</PageIntro>
 *
 * Notes:
 *     - A guide is a developer onboarding page, served by Manage's
 *       /developer-docs/:docId route to every reader.
 */
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { Typography } from "antd";

const { Paragraph } = Typography;

/** The onboarding pages a Manage page links to for the rules behind it. */
export const GUIDES = {
  privacy: "your-peoples-data",
  toolPolicy: "tool-policy-and-approvals",
} as const;

interface PageIntroProps {
  children: ReactNode;
  /** An onboarding page id from ``GUIDES``. */
  guide?: string;
}

export function PageIntro({ children, guide }: PageIntroProps) {
  return (
    <Paragraph type="secondary" style={{ marginBottom: 0, maxWidth: 820 }}>
      {children}
      {guide ? (
        <>
          {" "}
          <Link to={`/developer-docs/${guide}`}>How this works</Link>
        </>
      ) : null}
    </Paragraph>
  );
}
