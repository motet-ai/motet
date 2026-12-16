/**
 * Motet - Ops Dashboard - Case or reason
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-10-24
 *
 * Description:
 *     What an admin's dialog shows before it reads, exports, forgets or
 *     deletes another person's private item:
 *
 *     - ``useCoveringCase(scope, personId)``: the open cases that cover the
 *       person (GET /api/v1/cases?subject_id=) and the organization's
 *       setting, read while the dialog is open; ``covering`` is the
 *       caller's own open case among them, the only kind the API reads
 *       under. ``noteRefusal(error)`` takes a failed action: on the API's
 *       ``reason_needed`` code the dialog asks for a reason (and the cases
 *       are read again: the one offered may have ended), on
 *       ``admin_access_off`` it says the setting is off.
 *     - ``<CaseOrReason>``: for the ``AccessNeed`` the rules chose, either
 *       "Recorded under case <name>" (no reason asked), a reason box (5 to
 *       500 characters, with the count), a line saying the setting is off,
 *       or nothing for the caller's own item or a shared file.
 *
 * Dependencies:
 *     - @tanstack/react-query: the covering-cases read
 *     - ../api/cases: fetchCoveringCases, coveringCasesKey, the access rules
 *
 * Usage:
 *     const { need, noteRefusal } = useCoveringCase(scope, ownerId, { owned, shared, enabled: open });
 *     useMutation({ ..., onError: noteRefusal });
 *     <CaseOrReason need={need} reason={reason} onReason={setReason} placeholder="…" />
 *     okButtonProps={{ disabled: !reasonReady(need, reason) }}
 *
 * Notes:
 *     - While the cases are loading, ``need`` is a reason, so the dialog
 *       never sends without one it might need; when they arrive and a case
 *       covers the person, the reason box gives way to the case.
 *     - If the cases cannot be read, the dialog still works with a reason.
 *     - A refusal is kept until the person changes or the dialog closes
 *       (``enabled`` turns false); it is read from the
 *       API's code, never from its message.
 */
import { useCallback, useEffect, useState } from "react";
import { Input, Typography } from "antd";
import { FolderOpenOutlined } from "@ant-design/icons";
import { Link } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { Scope } from "../hooks/useScope";
import {
  ACCESS_REASON_MAX,
  ACCESS_REASON_MIN,
  accessNeed,
  caseAuditPath,
  coveringCase,
  coveringCasesKey,
  fetchCoveringCases,
  needAfterRefusal,
  refusalCode,
  type AccessNeed,
  type CaseView,
  type RefusalCode,
} from "../api/cases";

const { Text } = Typography;

interface CoveringCaseOptions {
  owned?: boolean;
  shared?: boolean;
  enabled?: boolean;
}

export interface CoveringCase {
  need: AccessNeed;
  covering: CaseView | null;
  setting: string | null;
  loading: boolean;
  /** Take a failed action: a ``reason_needed`` or ``admin_access_off`` refusal changes what ``need`` asks for. */
  noteRefusal: (error: unknown) => void;
}

export function useCoveringCase(scope: Scope, personId: string | null | undefined, options: CoveringCaseOptions = {}): CoveringCase {
  const { owned, shared, enabled = true } = options;
  const lookup = Boolean(personId) && enabled && !owned && !shared;
  const cases = useQuery({
    queryKey: coveringCasesKey(scope, personId),
    queryFn: () => fetchCoveringCases(scope, personId as string),
    enabled: lookup,
    staleTime: 15_000,
    retry: false,
  });
  const queryClient = useQueryClient();
  const [refusal, setRefusal] = useState<RefusalCode | null>(null);
  useEffect(() => setRefusal(null), [personId, enabled, scope.tenantId, scope.projectId]);
  const noteRefusal = useCallback(
    (error: unknown) => {
      const code = refusalCode(error);
      if (!code) return;
      setRefusal(code);
      if (personId) void queryClient.invalidateQueries({ queryKey: coveringCasesKey(scope, personId) });
    },
    [personId, queryClient, scope],
  );
  const covering = coveringCase(cases.data?.cases);
  const setting = cases.data?.admin_data_access ?? null;
  return {
    need: needAfterRefusal(accessNeed({ owned, shared, setting, covering }), refusal),
    covering,
    setting,
    loading: lookup && cases.isLoading,
    noteRefusal,
  };
}

interface CaseOrReasonProps {
  need: AccessNeed;
  reason: string;
  onReason: (value: string) => void;
  placeholder: string;
  /** For the case link: the scope the Audit page opens in. */
  scope: Scope;
}

export function CaseOrReason({ need, reason, onReason, placeholder, scope }: CaseOrReasonProps) {
  if (need.kind === "none") return null;
  if (need.kind === "off") {
    return (
      <Text type="secondary">
        This organization's admin access to people's data is off: nobody but the person can do this.
      </Text>
    );
  }
  if (need.kind === "case") {
    return (
      <Text>
        <FolderOpenOutlined /> Recorded under case{" "}
        <Link to={caseAuditPath(scope, need.case.case_id)}>{need.case.name}</Link>, which covers this person. No
        reason is asked.
      </Text>
    );
  }
  const short = reason.length > 0 && reason.trim().length < ACCESS_REASON_MIN;
  return (
    <div>
      <Text strong>Reason</Text>
      <Input.TextArea
        autoFocus
        value={reason}
        onChange={(e) => onReason(e.target.value)}
        placeholder={placeholder}
        maxLength={ACCESS_REASON_MAX}
        showCount
        autoSize={{ minRows: 2, maxRows: 5 }}
        style={{ marginBottom: 20 }}
      />
      {short ? (
        <Text type="secondary" style={{ fontSize: 12 }}>
          At least {ACCESS_REASON_MIN} characters.
        </Text>
      ) : null}
      <div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          An open case of yours that covers this person is recorded instead of a reason.
        </Text>
      </div>
    </div>
  );
}
