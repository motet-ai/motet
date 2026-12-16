/**
 * Motet - Ops Dashboard - Conversation history card
 *
 * Copyright (c) 2024-2026 Motet Contributors
 * Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.
 *
 * Author: Matt Chisholm <matt@motet.dev>
 * Last Modified: 2026-12-07
 *
 * Description:
 *     Cost › Budgets' conversation history card: how many tokens of a
 *     conversation's past turns each turn sends the model. The organization's
 *     default (used when an agent sets none) and its ceiling (no agent may
 *     send more), then a row for each project, agent or agent in one project
 *     that has its own two values. Read from GET /api/v1/memories/policy and
 *     saved with PUT (the whole policy, only the history fields changed; a
 *     tenant admin). An empty field removes the setting, and a row taken out
 *     removes that entry's. A turn also stays within half the model's
 *     context window and its first price step, whatever is set here.
 *
 * Dependencies:
 *     - @tanstack/react-query: the policy, the choices and the save
 *     - ../../api/historySizeRules: the form, its checks and the request body
 *     - ../../api/historySize: the calls
 *
 * Usage:
 *     <HistorySizeCard />
 */
import { useEffect, useState, type CSSProperties } from "react";
import { Alert, AutoComplete, Button, Card, Flex, Form, Input, Spin, Typography } from "antd";
import { DeleteOutlined, PlusOutlined } from "@ant-design/icons";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { message } from "../../antdApp";
import { fetchHistoryChoices, fetchMemoryPolicy, saveHistorySize, type HistoryChoice } from "../../api/historySize";
import {
  historySizeForm,
  historySizeProblem,
  type HistoryOverrideRow,
  type HistorySizeForm,
} from "../../api/historySizeRules";

const { Paragraph, Text } = Typography;
const POLICY_KEY = ["memories", "policy"];
/** The rows and their headings share one grid, so a heading stays over its column at any width. */
const ROW_GRID: CSSProperties = {
  display: "grid",
  gridTemplateColumns: "minmax(0, 2fr) minmax(0, 2fr) minmax(0, 1fr) minmax(0, 1fr) 32px",
  gap: 8,
  alignItems: "start",
};

function options(choices: HistoryChoice[] | undefined) {
  return (choices ?? []).map((choice) => ({
    value: choice.id,
    label: choice.name === choice.id ? choice.id : `${choice.name} (${choice.id})`,
  }));
}

function matches(typed: string, option: { value: string; label: string } | undefined): boolean {
  const wanted = typed.trim().toLowerCase();
  return !wanted || Boolean(option && `${option.value} ${option.label}`.toLowerCase().includes(wanted));
}

export function HistorySizeCard() {
  const queryClient = useQueryClient();
  const policy = useQuery({ queryKey: POLICY_KEY, queryFn: fetchMemoryPolicy });
  const tenantId = policy.data?.tenant_id;
  const choices = useQuery({
    queryKey: ["memories", "history-choices", tenantId],
    queryFn: () => fetchHistoryChoices(tenantId as string),
    enabled: Boolean(tenantId),
  });
  const [form, setForm] = useState<HistorySizeForm>(historySizeForm(undefined));
  useEffect(() => {
    if (policy.data) setForm(historySizeForm(policy.data.policy));
  }, [policy.data]);
  const save = useMutation({
    mutationFn: (next: HistorySizeForm) => saveHistorySize(policy.data?.policy, next),
    onSuccess: (saved) => {
      message.success("History size saved");
      queryClient.setQueryData(POLICY_KEY, saved);
    },
    onError: (err: Error) => message.error(err.message),
  });
  const problem = historySizeProblem(form);
  const setRow = (index: number, change: Partial<HistoryOverrideRow>) =>
    setForm({ ...form, rows: form.rows.map((entry, at) => (at === index ? { ...entry, ...change } : entry)) });
  const projectOptions = options(choices.data?.projects);
  const agentOptions = options(choices.data?.agents);

  return (
    <Card title="Conversation history" style={{ maxWidth: 820 }}>
      <Paragraph type="secondary">
        Tokens of a conversation's earlier turns each turn sends the model. Fewer tokens cost less; more let the
        agent see further back. Turns past the size are left out, and a summary of them is sent instead. Whatever
        is set here, a turn also stays within half the model's context window and below its first price step.
      </Paragraph>
      {policy.isError ? (
        <Alert type="error" showIcon title="Could not load the history size" description={(policy.error as Error).message} />
      ) : policy.isLoading ? (
        <Spin />
      ) : (
        <Form layout="vertical" onFinish={() => save.mutate(form)}>
          <Flex gap={16} wrap>
            <Form.Item
              label="History size (tokens)"
              htmlFor="history-size"
              extra="Used when an agent sets none; empty is the platform's default"
              style={{ flex: "1 1 240px" }}
            >
              <Input
                id="history-size"
                inputMode="numeric"
                placeholder="Platform default"
                value={form.tokens}
                onChange={(e) => setForm({ ...form, tokens: e.target.value })}
              />
            </Form.Item>
            <Form.Item
              label="Ceiling (tokens)"
              htmlFor="history-ceiling"
              extra="No agent sends more, whatever it sets; empty is no ceiling"
              style={{ flex: "1 1 240px" }}
            >
              <Input
                id="history-ceiling"
                inputMode="numeric"
                placeholder="No ceiling"
                value={form.ceiling}
                onChange={(e) => setForm({ ...form, ceiling: e.target.value })}
              />
            </Form.Item>
          </Flex>
          <Paragraph strong style={{ marginBottom: 4 }}>
            Projects and agents with their own
          </Paragraph>
          <Paragraph type="secondary">
            A row covers a project, an agent, or an agent in one project. The most specific row wins: an agent in a
            project, then the agent, then the project, then the organization's values above.
          </Paragraph>
          {choices.isError ? (
            <Alert
              type="warning"
              showIcon
              title="Could not list the projects and agents; type an id instead"
              style={{ marginBottom: 12 }}
            />
          ) : null}
          <div style={{ overflowX: "auto" }}>
            <div style={{ minWidth: 560 }}>
              {form.rows.length > 0 ? (
                <div style={{ ...ROW_GRID, marginBottom: 4 }} aria-hidden>
                  <Text type="secondary">Project</Text>
                  <Text type="secondary">Agent</Text>
                  <Text type="secondary">History size</Text>
                  <Text type="secondary">Ceiling</Text>
                  <span />
                </div>
              ) : null}
              {form.rows.map((entry, index) => (
                <div key={index} style={{ ...ROW_GRID, marginBottom: 8 }} data-testid="history-row">
                  <AutoComplete
                    aria-label="Project"
                    placeholder="Any project"
                    allowClear
                    style={{ width: "100%" }}
                    options={projectOptions}
                    filterOption={matches}
                    value={entry.project}
                    onChange={(value) => setRow(index, { project: value ?? "" })}
                  />
                  <AutoComplete
                    aria-label="Agent"
                    placeholder="Any agent"
                    allowClear
                    style={{ width: "100%" }}
                    options={agentOptions}
                    filterOption={matches}
                    value={entry.agent}
                    onChange={(value) => setRow(index, { agent: value ?? "" })}
                  />
                  <Input
                    aria-label="History size (tokens)"
                    inputMode="numeric"
                    placeholder="History size"
                    value={entry.tokens}
                    onChange={(e) => setRow(index, { tokens: e.target.value })}
                  />
                  <Input
                    aria-label="Ceiling (tokens)"
                    inputMode="numeric"
                    placeholder="Ceiling"
                    value={entry.ceiling}
                    onChange={(e) => setRow(index, { ceiling: e.target.value })}
                  />
                  <Button
                    aria-label="Remove this row"
                    icon={<DeleteOutlined />}
                    onClick={() => setForm({ ...form, rows: form.rows.filter((_, at) => at !== index) })}
                  />
                </div>
              ))}
            </div>
          </div>
          {form.rows.length === 0 ? (
            <Paragraph>
              <Text type="secondary">None: every project and agent uses the organization's values.</Text>
            </Paragraph>
          ) : null}
          <Button
            icon={<PlusOutlined />}
            style={{ marginBottom: 16 }}
            onClick={() => setForm({ ...form, rows: [...form.rows, { project: "", agent: "", tokens: "", ceiling: "" }] })}
          >
            Add a project or an agent
          </Button>
          {problem ? <Alert type="warning" showIcon title={problem} style={{ marginBottom: 16 }} /> : null}
          <div>
            <Button type="primary" htmlType="submit" disabled={Boolean(problem)} loading={save.isPending}>
              Save
            </Button>
          </div>
        </Form>
      )}
    </Card>
  );
}
