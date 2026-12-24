import assert from "node:assert/strict";
import { test } from "node:test";
import {
  failureDetail,
  formatActivityLine,
  formatCostUsd,
  formatUsd,
  formatExecutionStatusLine,
  formatLabelledExecutionLine,
  countText,
  formatThinkingTitle,
  groupToolSummariesIntoSteps,
  isConductorSidebarThought,
  knownCostUsd,
  positiveLoopStep,
  stepsFromAgentStreamSlice,
  sumKnownCostUsd,
  toolExecutionsToSummaries,
  toolHint,
  toolSummaryStatusLines,
} from "./formatting.ts";

test("toolSummaryStatusLines: success includes preview", () => {
  assert.deepEqual(
    toolSummaryStatusLines({
      tool_name: "core.browse_page",
      status: "success",
      preview: "CNN homepage",
    }),
    [{ text: "✅ core.browse_page completed\nCNN homepage" }]
  );
});

test("toolSummaryStatusLines: success includes duration", () => {
  assert.deepEqual(
    toolSummaryStatusLines({
      tool_name: "core.http_get_browser",
      status: "success",
      duration_ms: 2364,
    }),
    [{ text: "✅ core.http_get_browser completed (2364ms)" }]
  );
});

test("isConductorSidebarThought: drops loop conductor lines", () => {
  assert.equal(isConductorSidebarThought("Starting agentic loop iteration 2"), true);
  assert.equal(isConductorSidebarThought("LLM decided to use: core.tool_call"), true);
  assert.equal(isConductorSidebarThought("LLM provided final response"), true);
  assert.equal(isConductorSidebarThought("✅ core.http_get_browser completed (2364ms)"), false);
});

test("positiveLoopStep: only finite values above zero", () => {
  assert.equal(positiveLoopStep(2), 2);
  assert.equal(positiveLoopStep("3"), 3);
  assert.equal(positiveLoopStep(0), undefined);
  assert.equal(positiveLoopStep(-1), undefined);
  assert.equal(positiveLoopStep(undefined), undefined);
});

test("knownCostUsd: absent and zero stay unknown", () => {
  assert.equal(knownCostUsd(undefined), null);
  assert.equal(knownCostUsd(0), null);
  assert.equal(knownCostUsd(0.0124), 0.0124);
  assert.equal(formatCostUsd(0), null);
  assert.equal(formatCostUsd(0.0124), "$0.01");
  assert.equal(sumKnownCostUsd([0.01, undefined, 0.02]), 0.03);
  assert.equal(sumKnownCostUsd([0, null]), null);
});

test("formatUsd: zero is $0.00, unknown is null", () => {
  assert.equal(formatUsd(0), "$0.00");
  assert.equal(formatUsd(0.0064), "$0.0064");
  assert.equal(formatUsd(12.3456), "$12.35");
  assert.equal(formatUsd(undefined), null);
  assert.equal(formatUsd(Number.NaN), null);
});

test("formatCostUsd: four decimals under a cent, two from a cent up", () => {
  assert.equal(formatCostUsd(0.0064), "$0.0064");
  assert.equal(formatCostUsd(0.00004), "$0.0000");
  assert.equal(formatCostUsd(0.01), "$0.01");
  assert.equal(formatCostUsd(0.4249), "$0.42");
  assert.equal(formatCostUsd(3.1842), "$3.18");
});

test("groupToolSummariesIntoSteps: uses stored step, else index", () => {
  const grouped = groupToolSummariesIntoSteps([
    { tool_name: "core.browse_page", status: "success", preview: "CNN homepage", step: 1 },
    { tool_name: "core.web_search", status: "success", step: 1 },
    { tool_name: "core.http_get", status: "error", preview: "timeout" },
  ]);
  assert.equal(grouped.length, 2);
  assert.equal(grouped[0].step, 1);
  assert.equal(grouped[0].lines.length, 2);
  assert.match(grouped[0].lines[0].text, /browse_page/);
  assert.equal(grouped[1].step, 3);
  assert.match(grouped[1].lines[0].text, /http_get/);
});

test("stepsFromAgentStreamSlice: live toolExecutions rebuild steps when summaries are absent", () => {
  const fromLive = stepsFromAgentStreamSlice({
    toolExecutions: [
      { toolName: "core.web_search", status: "completed", preview: "list price", durationMs: 120, step: 2 },
      { toolName: "core.browse_page", status: "completed", step: 2 },
    ],
  });
  assert.equal(fromLive.length, 1);
  assert.equal(fromLive[0].step, 2);
  assert.equal(fromLive[0].lines.length, 2);
  assert.match(fromLive[0].lines[0].text, /web_search/);
  assert.match(fromLive[0].lines[0].text, /list price/);
  assert.equal(
    toolExecutionsToSummaries([{ toolName: "core.web_search", status: "completed", step: 2 }])[0].step,
    2
  );
});

test("stepsFromAgentStreamSlice: persisted summaries win over live executions", () => {
  const grouped = stepsFromAgentStreamSlice({
    toolSummaries: [{ tool_name: "core.browse_page", status: "success", step: 2 }],
    toolExecutions: [{ toolName: "core.web_search", status: "completed" }],
  });
  assert.equal(grouped.length, 1);
  assert.equal(grouped[0].step, 2);
  assert.match(grouped[0].lines[0].text, /browse_page/);
});

test("failureDetail: generic tool and step failures add nothing to the status line", () => {
  assert.equal(failureDetail("The tool 'core.http_get' failed.", "tool_failed"), undefined);
  assert.equal(failureDetail("The workflow step 'Fetch' failed.", "step_failed"), undefined);
  assert.equal(
    failureDetail("The request took too long and was stopped. Try again.", "timeout"),
    "The request took too long and was stopped. Try again.",
  );
  assert.equal(formatExecutionStatusLine("core.http_get", "auth_required"), "🔐 core.http_get needs authorization");
});

test("toolSummaryStatusLines: a failed history row does not repeat the fixed message", () => {
  assert.deepEqual(
    toolSummaryStatusLines({
      tool_name: "core.http_get",
      status: "error",
      preview: "The tool 'core.http_get' failed.",
      duration_ms: 40,
    }),
    [{ text: "❌ core.http_get failed (40ms)" }],
  );
});

test("toolSummaryStatusLines: a command's printed output goes to its own window, not the line", () => {
  const [line] = toolSummaryStatusLines({
    tool_name: "core.code_shell", status: "success", preview: "{\"status\"", output: "step 1\nstep 2\n", duration_ms: 6100,
  });
  assert.deepEqual(line, { text: "✅ core.code_shell completed (6100ms)", output: "step 1\nstep 2\n" });
  const [failed] = toolSummaryStatusLines({ tool_name: "core.code_shell", status: "error", output: "x" });
  assert.equal(failed.output, undefined);
  const [plain] = toolSummaryStatusLines({ tool_name: "core.web_search", status: "success", preview: "3 pages" });
  assert.deepEqual(plain, { text: "✅ core.web_search completed\n3 pages" });
});

test("toolExecutionsToSummaries: a live call's streamed output rides its row", () => {
  const [row] = toolExecutionsToSummaries([{ toolName: "core.code_shell", status: "running", output: "built\n" }]);
  assert.equal(row.output, "built\n");
});

test("formatLabelledExecutionLine: a labelled tool row reads like an activity row", () => {
  assert.equal(formatLabelledExecutionLine("Searching your files", "started"), "⏳ Searching your files…");
  assert.equal(
    formatLabelledExecutionLine("Searching your files", "completed", { durationMs: 874 }),
    "✅ Searching your files (0.9s)",
  );
  assert.equal(
    formatLabelledExecutionLine("Searching your files", "error", { durationMs: 40, error: "The tool failed." }),
    "❌ Searching your files failed: The tool failed. (0.0s)",
  );
  assert.equal(
    formatLabelledExecutionLine("Connecting a service", "auth_required"),
    "🔐 Connecting a service needs authorization",
  );
  assert.equal(formatLabelledExecutionLine("Searching your files", "queued"), null);
});

test("formatActivityLine: running with or without detail, done with seconds, failed with its message", () => {
  assert.equal(formatActivityLine("Calling the model", "running"), "⏳ Calling the model…");
  assert.equal(
    formatActivityLine("Calling the model", "running", { detail: "Preparing core.code_shell" }),
    "⏳ Calling the model: Preparing core.code_shell",
  );
  assert.equal(formatActivityLine("Calling the model", "done", { durationMs: 1840 }), "✅ Calling the model (1.8s)");
  assert.equal(
    formatActivityLine("Calling the model", "failed", { durationMs: 90, error: "Timed out" }),
    "❌ Calling the model failed: Timed out (0.1s)",
  );
  assert.equal(formatActivityLine("Calling the model", "stopped"), "⏹️ Calling the model: stopped");
  assert.equal(formatActivityLine("", "running"), null);
  assert.equal(formatActivityLine("Calling the model", "paused"), null);
});

test("formatThinkingTitle: seconds, minutes, and unknown time", () => {
  assert.equal(formatThinkingTitle(undefined), "Done thinking");
  assert.equal(formatThinkingTitle(Number.NaN), "Done thinking");
  assert.equal(formatThinkingTitle(120), "Thought for 1s");
  assert.equal(formatThinkingTitle(12_400), "Thought for 12s");
  assert.equal(formatThinkingTitle(65_000), "Thought for 1m 5s");
  assert.equal(formatThinkingTitle(120_000), "Thought for 2m");
});

test("toolSummaryStatusLines: a labelled row reads as it did live, an unlabelled one by name", () => {
  assert.deepEqual(
    toolSummaryStatusLines({ tool_name: "core.http_get_browser", label: "Reading a web page", status: "success", duration_ms: 10441 }),
    [{ text: "✅ Reading a web page (10.4s)", hint: { term: "Reading a web page", title: "core.http_get_browser" } }],
  );
  assert.deepEqual(
    toolSummaryStatusLines({ tool_name: "core.http_get_browser", status: "success", duration_ms: 10441 }),
    [{ text: "✅ core.http_get_browser completed (10441ms)" }],
  );
  assert.equal(
    toolExecutionsToSummaries([{ toolName: "core.http_get_browser", label: "Reading a web page", status: "completed" }])[0].label,
    "Reading a web page",
  );
});

test("countText: one, many and an irregular plural", () => {
  assert.equal(countText(1, "chat"), "1 chat");
  assert.equal(countText(3, "chat"), "3 chats");
  assert.equal(countText(0, "step"), "0 steps");
  assert.equal(countText(2, "child", "children"), "2 children");
});

test("stepsFromAgentStreamSlice: stored model calls read as live, ahead of their step's tools", () => {
  const steps = stepsFromAgentStreamSlice({
    modelCalls: [
      { step: 1, label: "Calling the model", status: "done", duration_ms: 1700, model: "claude-haiku-5-5" },
      { step: 2, label: "Calling the model", status: "done", duration_ms: 900 },
    ],
    toolSummaries: [{ tool_name: "core.code_shell", label: "Running a command in the workspace", status: "success", duration_ms: 2200, step: 1 }],
  });
  assert.deepEqual(
    steps.map((s) => [s.step, s.lines.map((l) => l.text)]),
    [
      [1, ["✅ Calling the model (1.7s)", "✅ Running a command in the workspace (2.2s)"]],
      [2, ["✅ Calling the model (0.9s)"]],
    ],
  );
  // The word "model" shows the model on hover; a call that never named one has no hint.
  assert.deepEqual(steps[0].lines[0].hint, { term: "model", title: "claude-haiku-5-5" });
  assert.equal(steps[1].lines[0].hint, undefined);
});

test("stepsFromAgentStreamSlice: a turn with only a model call still has its step", () => {
  const steps = stepsFromAgentStreamSlice({ modelCalls: [{ label: "Calling the model", status: "failed" }] });
  assert.deepEqual(steps.map((s) => [s.step, s.lines.map((l) => l.text)]), [[1, ["❌ Calling the model failed"]]]);
});

test("a background call's row says it runs in the background, then that it had no result", () => {
  const lines = (status: string, label?: string) => stepsFromAgentStreamSlice({
    toolExecutions: [{ toolName: "core.web_search", label, background: true, status, step: 1 }],
  })[0].lines.map((l) => l.text);
  assert.deepEqual(lines("running", "Searching the web"), ["⏳ Searching the web: running in background"]);
  assert.deepEqual(lines("running"), ["⏳ core.web_search: running in background"]);
  assert.deepEqual(lines("no_result", "Searching the web"), ["⏹️ Searching the web: no result"]);
  assert.deepEqual(toolSummaryStatusLines({ tool_name: "core.web_search", status: "no_result" }), [{ text: "⏹️ core.web_search: no result" }]);
});

test("toolSummaryStatusLines: hovering a labelled tool's label shows its name; an unlabelled line already does", () => {
  const [labelled] = toolSummaryStatusLines({ tool_name: "mcp.google_workspace.send_gmail_message", label: "Sending email", status: "success" });
  assert.deepEqual(labelled.hint, { term: "Sending email", title: "mcp.google_workspace.send_gmail_message" });
  assert.ok(labelled.text.includes("Sending email"));
  const [workflow] = toolSummaryStatusLines({ tool_name: "workflow_web_research", label: "Researching", status: "error" });
  assert.equal(workflow.hint?.title, "workflow_web_research");
  const [plain] = toolSummaryStatusLines({ tool_name: "core.web_search", status: "success" });
  assert.equal(plain.hint, undefined);
  assert.deepEqual(toolHint("Sending email", ""), {});
});
