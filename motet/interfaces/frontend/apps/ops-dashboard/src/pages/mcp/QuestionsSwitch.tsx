/**
 * Motet - Ops Dashboard - Let an MCP Server Ask People Questions
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-17
 *
 * Description:
 *     The switch in a server's review (``GalleryDrawer``, ``TenantServerDrawer``)
 *     that says whether the server may ask a person a question while one
 *     of its tools runs, with one sentence saying what that means. On, the
 *     person whose call it is sees the server's question in the chat and
 *     may answer or decline; off, its questions are declined for them.
 *
 * Usage:
 *     <QuestionsSwitch value={questions} onChange={setQuestions} />
 *
 * Notes:
 *     - The wording is ``tenantServerRules.questionsSentence``; the layout
 *       is ``SettingSwitch``.
 */
import { questionsSentence } from "../../api/tenantServerRules";
import { SettingSwitch } from "./SettingSwitch";

interface Props {
  value: boolean;
  onChange: (value: boolean) => void;
}

export function QuestionsSwitch({ value, onChange }: Props) {
  return (
    <SettingSwitch label="Let this server ask people questions" value={value} onChange={onChange}
      sentence={questionsSentence(value)} />
  );
}
