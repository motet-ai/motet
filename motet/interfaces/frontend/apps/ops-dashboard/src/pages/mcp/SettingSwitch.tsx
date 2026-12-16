/**
 * Motet - Ops Dashboard - A Review Setting's Switch
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-17
 *
 * Description:
 *     One yes-or-no choice in a server's review (``TrustChangesSwitch``,
 *     ``QuestionsSwitch``): a small switch, its label, and one sentence
 *     under it saying what the current choice means.
 *
 * Usage:
 *     <SettingSwitch label="Let this server ask people questions" value={on} onChange={setOn}
 *       sentence={questionsSentence(on)} />
 *
 * Notes:
 *     - The label is also the switch's accessible name.
 *     - ``tone`` colours the sentence: "warning" for a choice the admin
 *       should read twice.
 */
import { Space, Switch, Typography } from "antd";

const { Text } = Typography;

interface Props {
  label: string;
  value: boolean;
  onChange: (value: boolean) => void;
  sentence: string;
  tone?: "secondary" | "warning";
}

export function SettingSwitch({ label, value, onChange, sentence, tone = "secondary" }: Props) {
  return (
    <Space orientation="vertical" size={2} style={{ width: "100%" }}>
      <Space>
        <Switch size="small" checked={value} onChange={onChange} aria-label={label} />
        <Text>{label}</Text>
      </Space>
      <Text type={tone}>{sentence}</Text>
    </Space>
  );
}
