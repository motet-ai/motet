/**
 * Motet - Chat Explorer - Privacy Notice
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-08
 *
 * Description:
 *     One row of small tags at the top of the Files and Memory panels saying
 *     who can see the person's data: the project's file sharing, the
 *     organization's admin access and each kind of oversight that applies
 *     (tools off or needing approval, the action record and its reviewers,
 *     checks, provider tools), as the privacy notice API labels them. Each
 *     tag's full sentence shows on hover or keyboard focus and is its
 *     accessible name.
 *
 *     ``usePrivacyNotice(headers, scopeKey, active)`` reads the notice
 *     (once per project per session, ``sessionPrivacyNotice``) while a panel is
 *     open; ``<PrivacyTags>`` shows its tags, less any ``omit`` names.
 *
 * Dependencies:
 *     - Ant Design: Tag, Tooltip
 *     - @ant-design/icons: the info icon
 *     - ../api/privacy: sessionPrivacyNotice
 *
 * Usage:
 *     const notice = usePrivacyNotice(headers, scopeKey, open);
 *     <PrivacyTags notice={notice} omit={["file_sharing"]} />   // Memory has no files
 *
 * Notes:
 *     - A notice that cannot be read shows nothing; the panel works as before.
 */
import { useEffect, useRef, useState } from "react";
import { Tag, Tooltip } from "antd";
import { InfoCircleOutlined } from "@ant-design/icons";
import { type PrivacyNotice } from "@motet/client";
import { sessionPrivacyNotice } from "../api/privacy";

export function usePrivacyNotice(headers: Record<string, string>, scopeKey: string, active: boolean): PrivacyNotice | null {
  const [notice, setNotice] = useState<PrivacyNotice | null>(null);
  const headersRef = useRef(headers);
  headersRef.current = headers;

  useEffect(() => {
    setNotice(null);
  }, [scopeKey]);

  useEffect(() => {
    if (!active) return;
    let cancelled = false;
    sessionPrivacyNotice(headersRef.current, scopeKey)
      .then((next) => {
        if (!cancelled) setNotice(next);
      })
      .catch(() => {
        // The panel works without the notice; the next open asks again.
      });
    return () => {
      cancelled = true;
    };
  }, [active, scopeKey]);

  return notice;
}

export function PrivacyTags({ notice, omit = [] }: { notice: PrivacyNotice | null; omit?: string[] }) {
  const tags = (notice?.tags ?? []).filter((t) => !omit.includes(t.key));
  if (!tags.length) return null;
  return (
    <div className="panel-privacy" role="list" aria-label="Who can see your data">
      <InfoCircleOutlined aria-hidden className="panel-privacy-icon" />
      {tags.map((t) => (
        <Tooltip key={t.key} title={t.text}>
          <Tag className="panel-privacy-tag" role="listitem" tabIndex={0} aria-label={`${t.label}: ${t.text}`}>
            {t.label}
          </Tag>
        </Tooltip>
      ))}
    </div>
  );
}
