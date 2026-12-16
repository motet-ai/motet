/**
 * Motet Client - A Server's Question to the Person
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Apache License, Version 2.0. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-12
 *
 * Description:
 *     What a question card needs, whatever draws it: the fields a
 *     question asks for, in order, the answer the card starts from, what
 *     stops it being sent, and the call that sends it. An MCP server asks
 *     the person a question while one of its tools runs; the answer goes
 *     to ``POST /api/v1/mcp/asks/{ask_id}`` and the running call hands it
 *     to the server.
 *
 * Dependencies:
 *     - ./access: the one request sender
 *     - ../types: ``ServerQuestion``, as the turn's stream carries it
 *
 * Usage:
 *     const fields = questionFields(question);
 *     const problem = answerProblem(question, values);
 *     await answerQuestion(access, question.askId, "accept", answerContent(question, values));
 *
 * Notes:
 *     - A field's label is its title, else its name. The server's words
 *       are shown as the server's, never as Motet's.
 *     - An empty text field is left out of the answer unless the question
 *       requires it.
 */

import { apiJson, jsonHeaders, type AccessSource } from "./access.ts";
import type { ServerQuestion, ServerQuestionField } from "../types/index.ts";

export type AnswerValue = string | number | boolean;
export type AnswerValues = Record<string, AnswerValue | undefined>;

export type QuestionField = ServerQuestionField & { name: string; label: string; required: boolean };

/** The question's fields in the order the server listed them. */
export function questionFields(question: ServerQuestion): QuestionField[] {
  const required = new Set(question.schema.required || []);
  return Object.entries(question.schema.properties || {}).map(([name, field]) => ({
    ...field,
    name,
    label: field.title || name,
    required: required.has(name),
  }));
}

/** What the card starts from: each field's default, and off for a yes/no without one. */
export function startingAnswer(question: ServerQuestion): AnswerValues {
  const values: AnswerValues = {};
  for (const field of questionFields(question)) {
    if (field.default !== undefined) values[field.name] = field.default;
    else if (field.type === "boolean") values[field.name] = false;
  }
  return values;
}

/** The answer as it is sent: empty text left out. */
export function answerContent(question: ServerQuestion, values: AnswerValues): Record<string, AnswerValue> {
  const content: Record<string, AnswerValue> = {};
  for (const field of questionFields(question)) {
    const value = values[field.name];
    if (value === undefined || value === null || value === "") continue;
    content[field.name] = value;
  }
  return content;
}

/** Why the answer cannot be sent yet ("" when it can). */
export function answerProblem(question: ServerQuestion, values: AnswerValues): string {
  const content = answerContent(question, values);
  for (const field of questionFields(question)) {
    if (field.required && !(field.name in content)) return `${field.label} is required`;
    if (field.type === "integer" && field.name in content && !Number.isInteger(content[field.name])) {
      return `${field.label} must be a whole number`;
    }
  }
  return "";
}

/** Send the person's answer; the running call hands it to the server. */
export function answerQuestion(
  access: AccessSource,
  askId: string,
  action: "accept" | "decline",
  values: Record<string, AnswerValue> = {},
): Promise<{ status: string; ask_id: string; action: string }> {
  return apiJson(access, `/api/v1/mcp/asks/${encodeURIComponent(askId)}`, {
    method: "POST",
    headers: jsonHeaders(),
    body: JSON.stringify({ action, content: action === "accept" ? values : {} }),
  });
}
