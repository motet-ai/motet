/**
 * Motet - Chat Explorer - Server Question Card
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-11-17
 *
 * Description:
 *     The card a thread shows while a running tool call's MCP server asks
 *     the person a question (the turn's ``tool_question`` frames). It names
 *     the server, shows the question as the server's own words, offers one
 *     control per field the question asks for, and sends the answer or a
 *     decline. The call waits for it; the agent is not shown the question.
 *
 * Dependencies:
 *     - Ant Design: Input, InputNumber, Select, Switch, Button, Typography
 *     - @motet/client: the fields, the answer's rules and the send
 *
 * Usage:
 *     <ServerQuestionCard question={q} darkMode={darkMode} getHeaders={() => headers} />
 *
 * Notes:
 *     - After an answer is sent the card says so and offers nothing more;
 *       the thread drops it when the call's frame closes the question.
 *     - A question nobody answers is withdrawn by the server's side; the
 *       card says when it has run out of time.
 */
import { useEffect, useState } from "react";
import { Button, Input, InputNumber, Select, Space, Switch, Typography } from "antd";

import {
  answerContent, answerProblem, answerQuestion, questionFields, startingAnswer, type AnswerValue, type AnswerValues,
  type QuestionField, type ServerQuestion,
} from "@motet/client";

const { Text } = Typography;

interface Props {
  question: ServerQuestion;
  darkMode: boolean;
  getHeaders: () => Record<string, string>;
}

function FieldControl({ field, value, onChange, disabled }: {
  field: QuestionField; value: AnswerValue | undefined; onChange: (v: AnswerValue | undefined) => void;
  disabled: boolean;
}) {
  if (field.type === "boolean") {
    return <Switch checked={Boolean(value)} onChange={onChange} disabled={disabled} aria-label={field.label} />;
  }
  if (field.enum && field.enum.length > 0) {
    return (
      <Select
        style={{ minWidth: 200 }} value={value as string | number | undefined} disabled={disabled}
        onChange={onChange} allowClear={!field.required} aria-label={field.label}
        options={field.enum.map((choice) => ({ value: choice, label: String(choice) }))}
      />
    );
  }
  if (field.type === "number" || field.type === "integer") {
    return (
      <InputNumber
        value={value as number | undefined} disabled={disabled} aria-label={field.label}
        onChange={(v) => onChange(v === null ? undefined : v)} precision={field.type === "integer" ? 0 : undefined}
      />
    );
  }
  return (
    <Input
      value={(value as string | undefined) ?? ""} disabled={disabled} aria-label={field.label} maxLength={2000}
      onChange={(e) => onChange(e.target.value)}
    />
  );
}

export function ServerQuestionCard({ question, darkMode, getHeaders }: Props) {
  const fields = questionFields(question);
  const [values, setValues] = useState<AnswerValues>(() => startingAnswer(question));
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState<"" | "accept" | "decline">("");
  const [failure, setFailure] = useState("");
  const [late, setLate] = useState(false);

  useEffect(() => {
    if (!question.expiresAt) return;
    const left = question.expiresAt * 1000 - Date.now();
    if (left <= 0) { setLate(true); return; }
    const timer = window.setTimeout(() => setLate(true), left);
    return () => window.clearTimeout(timer);
  }, [question.expiresAt]);

  const problem = answerProblem(question, values);
  const closed = Boolean(sent) || late;

  const send = async (action: "accept" | "decline") => {
    setBusy(true);
    setFailure("");
    try {
      await answerQuestion({ headers: getHeaders() }, question.askId, action, answerContent(question, values));
      setSent(action);
    } catch (error) {
      setFailure(error instanceof Error ? error.message : "The answer could not be sent");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      role="group"
      aria-label={`Question from ${question.serverId}`}
      style={{
        marginTop: 12, padding: "10px 12px", borderRadius: 8, fontSize: 13,
        background: darkMode ? "#111b26" : "#e6f4ff", border: `1px solid ${darkMode ? "#15325b" : "#91caff"}`,
      }}
    >
      <div style={{ marginBottom: 6 }}>
        <Text strong>{question.serverId}</Text> <Text type="secondary">asks, while {question.toolName} runs:</Text>
      </div>
      <div style={{ whiteSpace: "pre-wrap", marginBottom: 10 }}>{question.message || "(no question text)"}</div>
      <Space orientation="vertical" size={8} style={{ width: "100%" }}>
        {fields.map((field) => (
          <div key={field.name}>
            <div>
              <Text>{field.label}{field.required ? " *" : ""}</Text>
              {field.description ? <Text type="secondary"> — {field.description}</Text> : null}
            </div>
            <FieldControl
              field={field} value={values[field.name]} disabled={closed || busy}
              onChange={(v) => setValues((known) => ({ ...known, [field.name]: v }))}
            />
          </div>
        ))}
      </Space>
      <div style={{ marginTop: 10 }}>
        {sent ? (
          <Text type="secondary">{sent === "accept" ? "Your answer was sent." : "You declined to answer."}</Text>
        ) : late ? (
          <Text type="secondary">Nobody answered in time; the server was told so.</Text>
        ) : (
          <>
            <Space wrap>
              <Button type="primary" size="small" loading={busy} disabled={Boolean(problem)} onClick={() => send("accept")}>
                Send answer
              </Button>
              <Button size="small" disabled={busy} onClick={() => send("decline")}>Decline</Button>
            </Space>
            {problem ? <div><Text type="secondary">{problem}</Text></div> : null}
          </>
        )}
        {failure ? <div><Text type="danger">{failure}</Text></div> : null}
      </div>
    </div>
  );
}
