import { strict as assert } from "node:assert";
import { test } from "node:test";
import { setTimeout as sleep } from "node:timers/promises";
import type { RunEvent } from "../src/contracts.ts";
import { answerQuestion, parseQuestion, REFUSAL } from "../src/qa.ts";
import { runResearch } from "../src/runner.ts";

function sse(deltas: unknown[], finish = "stop", usage?: object) {
  const chunk = (delta: unknown, finish_reason: string | null) => ({
    id: "chatcmpl-test", object: "chat.completion.chunk", created: 1, model: "gpt-6-luna",
    choices: [{ index: 0, delta, finish_reason }],
  });
  const chunks = [...deltas.map((delta) => chunk(delta, null)), chunk({}, finish)];
  const lines = usage ? [...chunks, { ...chunk({}, finish), choices: [], usage }] : chunks;
  return new Response(lines.map((line) => `data: ${JSON.stringify(line)}\n\n`).join("") + "data: [DONE]\n\n", {
    headers: { "content-type": "text/event-stream" },
  });
}

function toolCall(args: string) {
  return sse([{ tool_calls: [{ index: 0, id: "call_test", type: "function", function: {
    name: "search_documents", arguments: args,
  } }] }], "tool_calls");
}

const request = JSON.stringify({ query: "battery endurance", document_ids: [] });
const testEvidence = {
  evidence_id: "ev:test", source_id: "source:test", snapshot_id: "snapshot:test",
  document_id: "doc:test", title: "Test lab report", text: "The test battery lasted 12 hours.",
  retrieval_text: "Test battery endurance 12 hours", locators: [{ page_number: 1 }],
};
const unusedFetch: typeof fetch = async () => {
  throw new Error("unexpected tool call");
};

function harness(model: typeof fetch, search: typeof fetch = unusedFetch) {
  const events: RunEvent[] = [];
  return {
    events,
    run: (options: { maxAttempts?: number; deadlineMs?: number; signal?: AbortSignal } = {}) => runResearch({
      model: { model: "gpt-6-luna", baseUrl: "http://provider.invalid/v1", apiKey: "test-model-key", fetch: model },
      search: { apiUrl: "http://search.invalid", serviceToken: "test-service-token", fetch: search },
    }, { query: "How long did the battery last?", ...options, onEvent: (event) => events.push(event) }),
  };
}

test("fixed document Q&A submits one Pi HTTP request with evidence and no tools", async () => {
  let calls = 0;
  const events: RunEvent[] = [];
  const question = parseQuestion({
    question: "How long did the battery last?",
    evidence: [{ label: "E1", text: testEvidence.text }],
    deadline_ms: 3_000,
  });
  const result = await answerQuestion({
    model: "gpt-6-luna", baseUrl: "http://provider.invalid/v1", apiKey: "test-model-key",
    fetch: async (_input, init) => {
      ++calls;
      const request = JSON.parse(String(init?.body));
      assert.equal(request.tools, undefined);
      assert.equal(request.parallel_tool_calls, undefined);
      assert.deepEqual(JSON.parse(request.messages[1].content[0].text), {
        question: question.question, evidence: question.evidence,
      });
      return sse([{ content: "12 hours " }, { content: "[E1]" }]);
    },
  }, question, (event) => events.push(event));
  assert.equal(calls, 1);
  assert.equal(result.status, "completed");
  assert.equal(result.answer, "12 hours [E1]");
  assert.deepEqual(events.map((event) => event.type), [
    "model.started", "text.delta", "text.delta", "model.completed", "run.completed",
  ]);
});

test("fixed Q&A does not retry a provider error and keeps refusal markers out of the draft", async () => {
  const input = parseQuestion({
    question: "How heavy is the battery?",
    evidence: [{ label: "E1", text: testEvidence.text }],
    deadline_ms: 3_000,
  });
  let calls = 0;
  const events: RunEvent[] = [];
  const configure = (fetch: typeof globalThis.fetch) => ({
    model: "gpt-6-luna" as const, baseUrl: "http://provider.invalid/v1", apiKey: "test-model-key", fetch,
  });
  const failed = await answerQuestion(configure(async () => {
    ++calls;
    return new Response(null, { status: 503, headers: { "retry-after": "0" } });
  }), input, (event) => events.push(event));
  assert.equal(calls, 1);
  assert.equal(failed.status, "failed");
  assert.equal(failed.code, "MODEL_REQUEST_FAILED");
  assert.deepEqual(events.map((event) => event.type), ["model.started", "model.completed", "run.failed"]);

  events.length = 0;
  const rejected = await answerQuestion(configure(async () => sse([
    { content: REFUSAL.slice(0, 10) }, { content: REFUSAL.slice(10) },
  ])), input, (event) => events.push(event));
  assert.equal(rejected.status, "completed");
  assert.equal(rejected.answer, REFUSAL);
  assert.deepEqual(events.map((event) => event.type), ["model.started", "model.completed", "run.completed"]);
});

test("Pi forwards evidence from the sole business tool into the next completion", async () => {
  let calls = 0;
  const { run, events } = harness(async (input, init) => {
    assert.equal(String(input), "http://provider.invalid/v1/chat/completions");
    const body = JSON.parse(String(init?.body));
    assert.deepEqual(body.tools.map((tool: { function: { name: string } }) => tool.function.name), ["search_documents"]);
    assert.equal(body.messages[0].role, "system");
    assert.match(body.messages[0].content, /research assistant/);
    assert.doesNotMatch(JSON.stringify(body), /test-model-key|test-service-token/);
    if (++calls === 1) return toolCall(request);
    assert.equal(body.messages.at(-1).role, "tool");
    const evidence = JSON.parse(body.messages.at(-1).content);
    assert.deepEqual(evidence.results, [testEvidence]);
    return sse([{ content: "12 hours " }, { content: "[ev:test]" }], "stop", {
      prompt_tokens: 25, completion_tokens: 5, total_tokens: 30, prompt_tokens_details: { cached_tokens: 15 },
    });
  }, async (input, init) => {
    assert.equal(String(input), "http://search.invalid/internal/capabilities/search_documents");
    const headers = new Headers(init?.headers);
    assert.equal(headers.get("authorization"), "Bearer test-service-token");
    assert.ok(Number(headers.get("x-research-deadline-ms")) > Date.now());
    const request = JSON.parse(String(init?.body));
    assert.deepEqual(request, { query: "battery endurance", document_ids: [], limit: 5 });
    return Response.json({ schema_version: "1", query: request.query, results: [testEvidence], truncated: false });
  });
  const result = await run();
  assert.equal(result.status, "completed");
  assert.equal(result.model_attempts, 2);
  assert.deepEqual(events.map((event) => event.seq), events.map((_, i) => i + 1));
  assert.deepEqual(events.map((event) => event.type), [
    "model.started", "model.completed", "tool.started", "tool.completed",
    "model.started", "text.delta", "text.delta", "model.completed", "run.completed",
  ]);
  const attempts = events.filter((event) => event.type === "model.completed");
  assert.equal(attempts[0].data.usage, null);
  assert.deepEqual(attempts[1].data.usage, {
    input_tokens: 10, output_tokens: 5, total_tokens: 30, cache_read_tokens: 15, cache_write_tokens: null,
  });
  const end = events.at(-1);
  assert.equal(end?.type, "run.completed");
  assert.deepEqual(end.data, { answer: "12 hours [ev:test]", evidence_ids: ["ev:test"], model_attempts: 2 });
});

test("empty model response is observable and incurs exactly one attempt", async () => {
  const { run, events } = harness(async () => sse([]));
  const result = await run();
  assert.equal(result.status, "failed");
  assert.equal(result.code, "EMPTY_MODEL_RESPONSE");
  assert.equal(result.model_attempts, 1);
  assert.equal(events.at(-1)?.type, "run.failed");
});

test("invalid and malformed tool arguments never reach the HTTP business tool", async () => {
  for (const args of [
    '{"query":"battery endurance","document_ids":"all"}',
    '{"query":"battery endurance","document_ids":[]',
  ]) {
    let calls = 0;
    let toolHttpCalls = 0;
    const { run, events } = harness(async (_input, init) => {
      if (++calls === 1) return toolCall(args);
      const body = JSON.parse(String(init?.body));
      assert.match(body.messages.at(-1).content, /Use a query/);
      return sse([{ content: "No documents were retrieved." }]);
    }, async () => {
      toolHttpCalls++;
      throw new Error("invalid model arguments must not reach fetch");
    });
    assert.equal((await run()).status, "completed");
    assert.equal(toolHttpCalls, 0);
    const tool = events.find((event) => event.type === "tool.completed");
    assert.deepEqual(tool?.data, {
      tool_name: "search_documents", tool_call_id: "call_test", status: "error",
      error_code: "INVALID_TOOL_ARGUMENTS", evidence_ids: [],
    });
  }
});

test("transient HTTP failure uses one retry and counts it toward the run limit", async () => {
  let calls = 0;
  const unavailable = () => new Response("test body", { status: 503, headers: { "retry-after": "0" } });
  const { run, events } = harness(async () => ++calls === 1 ? unavailable() : sse([{ content: "complete" }]));
  assert.equal((await run({ maxAttempts: 2 })).status, "completed");
  assert.equal(calls, 2);
  assert.deepEqual(events.filter((event) => event.type === "model.completed").map((event) => event.data.http_status), [503, 200]);

  calls = 0;
  const limited = harness(async () => {
    calls++;
    return unavailable();
  });
  const result = await limited.run({ maxAttempts: 1 });
  assert.equal(result.status, "failed");
  assert.equal(result.code, "MODEL_ATTEMPTS_EXHAUSTED");
  assert.equal(calls, 1);
});

test("budget also gates the second model request after a tool turn", async () => {
  let calls = 0;
  const { run } = harness(async () => {
    calls++;
    return toolCall(request);
  }, async () => Response.json({ schema_version: "1", query: "battery endurance", results: [], truncated: false }));
  const result = await run({ maxAttempts: 1 });
  assert.equal(result.status, "failed");
  assert.equal(result.code, "MODEL_ATTEMPTS_EXHAUSTED");
  assert.equal(calls, 1);
});

test("deadline aborts a stalled model transport and reports failure after disconnection", async () => {
  let disconnected = false;
  const { run, events } = harness(async (_input, init) => {
    try {
      await sleep(10_000, undefined, { signal: init?.signal ?? undefined });
      throw new Error("deadline should interrupt the request");
    } finally {
      disconnected = init?.signal?.aborted ?? false;
    }
  });
  const result = await run({ deadlineMs: 100 });
  assert.equal(result.status, "failed");
  assert.equal(result.code, "DEADLINE_EXCEEDED");
  assert.ok(disconnected);
  assert.equal(result.model_attempts, 1);
  assert.equal(events.at(-1)?.type, "run.failed");
});

test("AbortSignal cancels the in-flight tool and no follow-up reaches the model", async () => {
  const controller = new AbortController();
  let modelCalls = 0;
  let disconnected = false;
  const { run, events } = harness(async () => {
    modelCalls++;
    return toolCall(request);
  }, async (_input, init) => {
    const timer = setTimeout(() => controller.abort(), 10);
    try {
      await sleep(10_000, undefined, { signal: init?.signal ?? undefined });
      throw new Error("cancellation should interrupt the tool");
    } finally {
      clearTimeout(timer);
      disconnected = init?.signal?.aborted ?? false;
    }
  });
  const result = await run({ signal: controller.signal });
  assert.equal(result.status, "cancelled");
  assert.equal(result.code, "CANCELLED");
  assert.ok(disconnected);
  assert.equal(modelCalls, 1);
  assert.equal(events.find((event) => event.type === "tool.completed")?.data.status, "cancelled");
  assert.equal(events.at(-1)?.type, "run.cancelled");
});

test("pre-cancelled run sends no model or tool requests", async () => {
  const { run, events } = harness(unusedFetch);
  assert.equal((await run({ signal: AbortSignal.abort() })).status, "cancelled");
  assert.deepEqual(events.map((event) => event.type), ["run.cancelled"]);
  assert.equal(events[0].type, "run.cancelled");
  assert.equal(events[0].data.model_attempts, 0);
});
