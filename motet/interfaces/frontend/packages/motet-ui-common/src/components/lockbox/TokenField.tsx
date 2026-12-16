/**
 * Motet UI Common - Lockbox Token Field
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-13
 *
 * Description:
 *     The form a person pastes a token into: the service's help text (how
 *     to make the token, with its links), a password field and Save. The
 *     Lockbox view, Manage's Credentials and the thread card all use it.
 *     The field is cleared as soon as Save is pressed; the page never
 *     keeps a token and the API never returns one.
 *
 * Usage:
 *     <TokenField title="GitHub" help={row.help} busy={saving} onSave={(token) => save(token)}
 *       onCancel={() => setOpen(false)} />
 *
 * Notes:
 *     - Browsers are told not to offer saved passwords for the field.
 *     - ``linkParts`` splits help text into words and links; it is the
 *       only part with logic, and has its own test.
 *     - The JSX import source is named in this file so a test in another
 *       package (the thread card's) compiles it the same way.
 */
/** @jsxRuntime automatic */
/** @jsxImportSource react */
import { useState, type ReactNode } from "react";
import { Button, Input, Space, Typography } from "antd";
import { linkParts } from "./helpText";

const { Paragraph, Text } = Typography;

export interface TokenFieldProps {
  /** The service's name, for the field's label. */
  title: string;
  /** How to make a token for the service. */
  help?: string;
  busy?: boolean;
  /** Called with the pasted token; the field is already cleared. */
  onSave: (token: string) => void;
  onCancel?: () => void;
  saveLabel?: string;
  /** Shown between the help text and the field (which projects the entry is for). */
  children?: ReactNode;
  /** The field's placeholder; "Paste your {title} token" when left out. */
  placeholder?: string;
}

export function TokenField({
  title, help, busy, onSave, onCancel, saveLabel = "Save", children, placeholder,
}: TokenFieldProps) {
  const [token, setToken] = useState("");
  const submit = () => {
    const value = token.trim();
    if (!value) return;
    setToken("");
    onSave(value);
  };
  return (
    <div className="lockbox-token-field">
      {help ? (
        <Paragraph type="secondary" style={{ marginBottom: 8 }}>
          {linkParts(help).map((part, index) => part.href
            ? <a key={index} href={part.href} target="_blank" rel="noopener noreferrer">{part.text}</a>
            : <span key={index}>{part.text}</span>)}
        </Paragraph>
      ) : null}
      {children}
      <Space.Compact style={{ width: "100%", marginTop: children ? 8 : 0 }}>
        <Input.Password
          aria-label={`${title} token`}
          placeholder={placeholder ?? `Paste your ${title} token`}
          autoComplete="off"
          value={token}
          disabled={busy}
          onChange={(event) => setToken(event.target.value)}
          onPressEnter={submit}
        />
        <Button type="primary" loading={busy} disabled={!token.trim()} onClick={submit}>{saveLabel}</Button>
      </Space.Compact>
      <div style={{ display: "flex", justifyContent: "space-between", marginTop: 6, gap: 8 }}>
        <Text type="secondary" style={{ fontSize: 12 }}>
          It is checked with {title}, stored, and never shown again.
        </Text>
        {onCancel ? <Button size="small" type="link" onClick={onCancel} disabled={busy}>Cancel</Button> : null}
      </div>
    </div>
  );
}
