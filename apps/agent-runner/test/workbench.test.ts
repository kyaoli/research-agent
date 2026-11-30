import { strict as assert } from "node:assert";
import { test } from "node:test";
import { parseAgentInput, runWorkbenchAgent, type AgentEvent, type AgentInput } from "../src/agent.ts";
import { researchAnswer } from "../src/research.ts";

function response(deltas: unknown[], finish = "stop") {
  const chunk = (delta: unknown, finish_reason: string | null) => ({
    id: "deeper", object: "chat.completion.chunk", created: 2, model: "deepseek-flash",
    choices: [{ index: 0, delta, finish_reason }],
  });
  return new Response([...deltas.map((delta) => chunk(delta, null)), chunk({}, finish)]
    .map((entry) => `data: ${JSON.stringify(entry)}\n\n`).join("") + "data: [DONE]\n\n", {
    headers: { "content-type": "text/event-stream" },
  });
}

function call(name: string, args: object, id = "call_one") {
  return { index: 0, id, type: "function", function: { name, arguments: JSON.stringify(args) } };
}

function harness(modelFetch: typeof fetch, bridgeFetch: typeof fetch, allow_web = false,
  options: {
    mode?: AgentInput["mode"]; scope?: AgentInput["scope"]; checkpoint?: AgentInput["checkpoint"];
    signal?: AbortSignal; duration?: number; permit?: typeof fetch;
  } = {}) {
  const events: AgentEvent[] = [];
  const token = "random-test-bridge-secret-0123456789";
  const bridgeUrl = "http://100.64.1.2:18111/internal/tasks/0123456789abcdef0123456789abcdef/tools/";
  const permitUrl = new URL("../model-permit", bridgeUrl).href;
  return {
    events, token,
    run: () => runWorkbenchAgent({
      provider: "deepseek", model: "deepseek-flash", baseUrl: "https://api.deepseek.com",
      apiKey: "test-deepseek-key", fetch: modelFetch,
    }, {
      question: "How long did the battery last?",
      allow_web, bridge_url: bridgeUrl,
      bridge_token: token, deadline_ms: Date.now() + (options.duration ?? 2_000), mode: options.mode,
      scope: options.scope, checkpoint: options.checkpoint,
      model_permit_url: options.mode === "research" ? permitUrl : undefined,
    }, (event) => events.push(event), options.signal, async (url, init) => {
      if (String(url) !== permitUrl) return bridgeFetch(url, init);
      assert.equal(options.mode, "research");
      assert.equal(init?.method, "POST");
      assert.equal(init?.redirect, "error");
      assert.equal(new Headers(init?.headers).get("authorization"), `Bearer ${token}`);
      return options.permit ? options.permit(url, init) : Response.json({ ok: true });
    }),
  };
}

const empty = {
  status: "empty", evidence: [], candidates: [], truncated: false, degraded: false, next_cursor: null, error: null,
};

test("DeepSeek agent receives prior bridged evidence, reopens a doc, and exposes no web tools without consent", async () => {
  const requests: Record<string, any>[] = [];
  const invoked: { name: string; arguments: unknown; auth: string | null }[] = [];
  const agent = harness(async (_url, init) => {
    const request = JSON.parse(String(init?.body));
    requests.push(request);
    if (requests.length === 1) {
      return response([{ tool_calls: [call("search_documents", { query: "battery" })] }], "tool_calls");
    }
    if (requests.length === 2) {
      return response([{ tool_calls: [call("read_source", { source_id: "doc-id" }, "call_two")] }], "tool_calls");
    }
    return response([{ content: "Battery endurance: 12 hours. [E1]" }]);
  }, async (url, init) => {
    const name = String(url).split("/").at(-1)!;
    const arguments_ = JSON.parse(String(init?.body));
    invoked.push({ name, arguments: arguments_, auth: new Headers(init?.headers).get("authorization") });
    return Response.json({
      ...empty, status: "ok",
      evidence: [{ evidence_id: "ev:real", source_id: "doc-id", label: "E1", text: "12 hours" }],
    });
  });
  const result = await agent.run();
  assert.equal(result.status, "completed");
  assert.equal(result.model_attempts, 3);
  assert.deepEqual(result.evidence_ids, ["ev:real"]);
  assert.deepEqual(invoked, [
    { name: "search_documents", arguments: { query: "battery" }, auth: `Bearer ${agent.token}` },
    { name: "read_source", arguments: { source_id: "doc-id" }, auth: `Bearer ${agent.token}` },
  ]);
  for (const body of requests) {
    assert.deepEqual(body.tools.map((tool: { function: { name: string } }) => tool.function.name),
      ["search_documents", "read_source"]);
    assert.deepEqual(body.thinking, { type: "disabled" });
    assert.equal(body.reasoning_effort, undefined);
    assert.equal(body.max_completion_tokens, undefined);
    assert.equal(body.max_tokens, 2048);
    assert.doesNotMatch(JSON.stringify(body), /random-test-bridge-secret|test-deepseek-key/);
  }
  assert.match(JSON.stringify(requests[1].messages.at(-1)), /ev:real/);
  assert.deepEqual(agent.events.filter((event) => event.type === "tool.completed").map((event) => event.data.name), [
    "search_documents", "read_source",
  ]);
});

test("a source read can refocus or turn a page, and an ambiguous call explains how to recover", async () => {
  const source_id = "web-source:known";
  const query = "network filesystem, file locking, multiple computers";
  const reads = [{ source_id, cursor: 59, query }, { source_id, query }, { source_id, cursor: 48 }];
  const dispatched: unknown[] = [];
  let turn = 0;
  const agent = harness(async (_url, init) => {
    const request = JSON.parse(String(init?.body));
    if (turn === 1) {
      const last = JSON.stringify(request.messages.at(-1));
      assert.match(last, /INVALID_ARGUMENT/);
      assert.match(last, /omit cursor/i);
    }
    const args = reads[turn++];
    return args ? response([{ tool_calls: [call("read_source", args, "read_" + turn)] }], "tool_calls")
      : response([{ content: "Network filesystems require reliable file locks. [E1]" }]);
  }, async (_url, init) => {
    dispatched.push(JSON.parse(String(init?.body)));
    return Response.json({ ...empty, status: "ok", evidence: [
      { evidence_id: "web:example:43", source_id, label: "E1", text: "Network filesystems require reliable file locks." },
    ] });
  }, true);
  const result = await agent.run();
  assert.equal(result.status, "completed");
  assert.deepEqual(dispatched, reads.slice(1));
  assert.deepEqual(agent.events.filter((event) => event.type === "tool.completed").map((event) => event.data.status),
    ["error", "ok", "ok"]);
});

test("model-proposed web calls cannot reach the bridge without web permission", async () => {
  let modelCalls = 0;
  let httpCalls = 0;
  const agent = harness(async () => {
    if (++modelCalls === 1) return response([{ tool_calls: [call("search_web", { query: "battery" })] }], "tool_calls");
    return response([{ content: "INSUFFICIENT_EVIDENCE" }]);
  }, async () => {
    ++httpCalls;
    return Response.json(empty);
  });
  const result = await agent.run();
  assert.equal(result.status, "completed");
  assert.equal(httpCalls, 0);
  const rejection = agent.events.find((event) => event.type === "tool.completed");
  assert.equal(rejection?.data.error?.code, "TOOL_NOT_ALLOWED");
});

test("the sixth model call synthesizes existing observations with tools removed", async () => {
  let modelCalls = 0;
  let bridgeCalls = 0;
  let finalPayload: { tools?: unknown; messages: { role: string; content: unknown; tool_calls?: unknown }[] } = { messages: [] };
  const agent = harness(async (_url, init) => {
    ++modelCalls;
    if (modelCalls === 6) {
      finalPayload = JSON.parse(String(init?.body));
      return response([{ content: "The battery lasted 12 hours. [E5]" }]);
    }
    return response([{ tool_calls: [call("search_documents", { query: "battery" }, `call_${modelCalls}`)] }], "tool_calls");
  }, async () => {
    ++bridgeCalls;
    return Response.json({
      ...empty, status: "ok", evidence: [{ evidence_id: `ev:record_${bridgeCalls}`, label: `E${bridgeCalls}`, text: "12 hours" }],
    });
  });
  const result = await agent.run();
  assert.equal(result.status, "completed");
  assert.equal(result.model_attempts, 6);
  assert.equal(bridgeCalls, 5);
  assert.equal(finalPayload.tools, undefined);
  assert.deepEqual(finalPayload.messages.map((message) => message.role), ["system", "user"]);
  assert.ok(finalPayload.messages.every((message) => message.tool_calls === undefined));
  assert.match(JSON.stringify(finalPayload.messages), /This is the final round/);
  assert.match(JSON.stringify(finalPayload.messages), /How long did the battery last\?/);
  assert.match(JSON.stringify(finalPayload.messages), /ev:record_5.*E5/);
  assert.ok(Buffer.byteLength(JSON.stringify(finalPayload)) < 96 * 1024);
});

test("literal DeepSeek call protocol is rejected and is never streamed as an answer", async () => {
  let toolRequests = 0;
  const agent = harness(async () => response([
    { content: "\n<｜｜DS" }, { content: "ML｜｜ calls>\n<｜｜DSML｜｜ invoke name=\"search_web\">" },
  ]), async () => {
    ++toolRequests;
    return Response.json(empty);
  });
  const result = await agent.run();
  assert.equal(result.status, "failed");
  assert.equal(result.code, "UNEXPECTED_TOOL_CALL");
  assert.equal(toolRequests, 0);
  assert.ok(!agent.events.some((event) => event.type === "text.delta"));
});

test("6 model and 12 tool calls are hard budgets, without dispatching an excess request", async () => {
  let modelCalls = 0;
  let bridgeCalls = 0;
  const modelLimited = harness(async () => {
    ++modelCalls;
    return response([{ tool_calls: [call("search_documents", { query: "battery" }, `call_${modelCalls}`)] }], "tool_calls");
  }, async () => {
    ++bridgeCalls;
    return Response.json(empty);
  });
  const first = await modelLimited.run();
  assert.equal(first.status, "failed");
  assert.equal(first.code, "BUDGET_EXCEEDED");
  assert.equal(modelCalls, 6);
  assert.equal(bridgeCalls, 5);

  bridgeCalls = 0;
  const toolLimited = harness(async () => {
    const tools = Array.from({ length: 13 }, (_, index) => ({
      ...call("search_documents", { query: "battery" }, `call_${index}`), index,
    }));
    return response([{ tool_calls: tools }], "tool_calls");
  }, async () => {
    ++bridgeCalls;
    return Response.json(empty);
  });
  const second = await toolLimited.run();
  assert.equal(second.status, "failed");
  assert.equal(second.code, "BUDGET_EXCEEDED");
  assert.equal(second.model_attempts, 1);
  assert.equal(bridgeCalls, 12);
  assert.equal(toolLimited.events.filter((event) => event.type === "tool.started").length, 12);
});

test("a DeepSeek connection failure is reported without leaking provider exception text or retrying", async () => {
  let requests = 0;
  const agent = harness(async () => {
    ++requests;
    throw new Error("private provider request details");
  }, async () => Response.json(empty));
  const result = await agent.run();
  assert.equal(result.status, "failed");
  assert.equal(result.code, "MODEL_TRANSPORT_FAILED");
  assert.equal(requests, 1);
  assert.doesNotMatch(JSON.stringify(agent.events), /private provider request details/);
});

const research = { mode: "research" as const };

test("research accepts the complete user question while ordinary verification keeps its original limit", () => {
  const bridge_url = "http://127.0.0.1/internal/tasks/0123456789abcdef0123456789abcdef/tools/";
  const input = { question: "🔎".repeat(3999) + "?", allow_web: true, bridge_url,
    bridge_token: "random-test-bridge-secret-0123456789", deadline_ms: Date.now() + 60_000 };
  const request = { ...input, ...research, model_permit_url: new URL("../model-permit", bridge_url).href };
  assert.equal(parseAgentInput(request).question, input.question);
  assert.throws(() => parseAgentInput({ ...request, question: input.question + "x" }));
  assert.throws(() => parseAgentInput({ ...input, question: "x".repeat(501) }));
});
const selectedScope = {
  explicit_documents: true, document_count: 1, web_domains: [], web_date_from: null, web_date_to: null, today_utc: "2026-11-18",
};
const refusal = "INSUFFICIENT_EVIDENCE";
const noteEvidence = { evidence_id: "ev:lab", label: "E1", title: "Lab", text: "Lab test: 12 hours." };
const secondEvidence = { evidence_id: "ev:field", label: "E2", title: "Field", text: "Field test: 11 hours." };
const notes = [
  { id: "note-1", subquestion: "Lab duration?", finding: "12 hours in controlled test", evidence_ids: ["ev:lab"], citations: ["E1"], gap: "", conflict: "" },
  { id: "note-2", subquestion: "Field duration?", finding: "11 hours under load", evidence_ids: ["ev:field"], citations: ["E2"], gap: "", conflict: "" },
];
const report = [
  "# Battery duration", "## 研究问题与范围", "Lab and field tests only.",
  "## 主要发现", "- Lab duration?：12 hours in controlled test [E1]", "- Field duration?：11 hours under load [E2]",
  "## 逐项分析", "Field duration was 11 hours. [E2]",
  "## 冲突与不确定性", "Different loads may explain the gap. [E1] [E2]",
  "## 结论", "Do not generalize beyond tested loads.",
  "## 引用来源", "- [E1] Lab", "- [E2] Field",
].join("\n");

test("resumed evidence is in the first actual model request and denial emits no delivery", async () => {
  const checkpoint = {
    notebook: { version: 2, notes },
    evidence: [noteEvidence, secondEvidence].map((item) => ({
      ...item, source_kind: "document", source_id: "doc", snapshot_id: "original", url: null, fetched_at: null,
    })),
  };
  for (const authorized of [true, false]) {
    const requests: { messages: { role: string; content: unknown }[] }[] = [];
    let permits = 0;
    const agent = harness(async (_url, init) => {
      assert.equal(permits, 1);
      requests.push(JSON.parse(String(init?.body)));
      return response([{ content: `COMPLETION: complete\n${report}` }]);
    }, async () => { throw new Error("The restored model run needs no tool"); }, false, {
      ...research, scope: selectedScope, checkpoint,
      permit: async () => {
        ++permits;
        return authorized ? Response.json({ ok: true }) : Response.json({}, { status: 409 });
      },
    });
    const result = await agent.run();
    assert.equal(permits, 1);
    assert.equal(requests.length, authorized ? 1 : 0);
    if (authorized) {
      const content = requests[0]!.messages.find((item) => item.role === "user")?.content;
      const context = JSON.parse(String(Array.isArray(content) ? content[0]?.text : content));
      assert.equal(context.restored_checkpoint, true);
      assert.deepEqual(context.notebook, checkpoint.notebook);
      assert.deepEqual(context.evidence.map(({ label, text }: { label: string; text: string }) => [label, text]),
        [["E1", noteEvidence.text], ["E2", secondEvidence.text]]);
    }
    const started = agent.events.filter((event) => event.type === "model.started");
    assert.deepEqual(started.map((event) => event.data.checkpoint_evidence_ids),
      authorized ? [[noteEvidence.evidence_id, secondEvidence.evidence_id]] : []);
    assert.equal(result.status, authorized ? "completed" : "failed", JSON.stringify(result));
    assert.equal(agent.events.filter((event) => event.type === "tool.started").length, 0);
  }
});

test("large checkpoint redelivers every stable evidence ID and preserves saved notes", async () => {
  const evidence = Array.from({ length: 64 }, (_, index) => ({
    evidence_id: `web:${index.toString(16).padStart(32, "0")}:0`,
    label: `E${index + 1}`,
    title: "汉".repeat(120),
    text: "原文片段".repeat(200),
    source_id: `web-source:${"a".repeat(64)}`,
    snapshot_id: `web-snapshot:${"a".repeat(64)}`,
    source_kind: "web",
    url: `https://example.com/${"b".repeat(260)}/${index}`,
    fetched_at: "2026-11-19T01:23:45.678Z",
  }));
  const notebook = { version: 8, notes: evidence.slice(0, 8).map((item, index) => ({
    subquestion: `Question ${index + 1}`, finding: "发现".repeat(460), gap: "缺".repeat(260), conflict: "",
    evidence_ids: [item.evidence_id], citations: [item.label],
  })) };
  let permits = 0;
  const bodies: string[] = [];
  const agent = harness(async (_url, init) => {
    bodies.push(String(init?.body));
    return response([{ content: refusal }]);
  }, async () => { throw new Error("Unexpected tool"); }, true, {
    ...research, scope: selectedScope, checkpoint: { notebook, evidence },
    permit: async () => {
      ++permits;
      return Response.json({ ok: true });
    },
  });
  const result = await agent.run();
  assert.equal(result.status, "completed", JSON.stringify(result));
  assert.equal(permits, 1);
  assert.equal(bodies.length, 1);
  assert.ok(Buffer.byteLength(bodies[0]!) < 96 * 1024);
  const body = JSON.parse(bodies[0]!);
  const content = body.messages.find((item: { role: string }) => item.role === "user").content;
  const context = JSON.parse(Array.isArray(content) ? content[0].text : content);
  assert.equal(context.restored_checkpoint, true);
  assert.deepEqual(context.notebook, notebook);
  assert.deepEqual(context.evidence.map((item: { evidence_id: string; label: string }) => [item.evidence_id, item.label]),
    evidence.map((item) => [item.evidence_id, item.label]));
  assert.ok(context.evidence.every((item: { text: string }, index: number) => (
    item.text.length > 0 && evidence[index]!.text.startsWith(item.text)
  )));
});

test("selected research documents get a real local attempt before web tools become available", async () => {
  for (const observation of [empty, { ...empty, status: "error", error: { code: "TOOL_UNAVAILABLE", message: "Local search failed." } }]) {
    let modelCalls = 0;
    const bridged: string[] = [];
    const agent = harness(async (_url, init) => {
      const body = JSON.parse(String(init?.body));
      const names = body.tools?.map((tool: { function: { name: string } }) => tool.function.name);
      switch (++modelCalls) {
        case 1:
          assert.deepEqual(names, ["search_documents", "read_source", "update_research_notes", "read_research_notes"]);
          assert.match(body.messages[0].content, /The user explicitly selected local documents/);
          return response([{ tool_calls: [call("search_documents", { query: "battery" }, "local"),
            { ...call("search_web", { query: "battery" }, "held"), index: 1 }] }], "tool_calls");
        case 2:
          assert.ok(names.includes("search_web") && names.includes("fetch_web_source"));
          assert.deepEqual(bridged, ["search_documents"]);
          assert.match(JSON.stringify(body.messages), new RegExp(observation.status));
          return response([{ content: refusal }]);
        default:
          assert.fail("the local gate should not add a model round");
      }
    }, async (url) => {
      bridged.push(new URL(String(url)).pathname.split("/").at(-1)!);
      return Response.json(observation);
    }, true, { ...research, scope: selectedScope });
    assert.equal((await agent.run()).status, "completed");
    assert.deepEqual(bridged, ["search_documents"]);
  }
});

test("local-first tool gating is limited to selected, available documents in web-enabled research", async () => {
  for (const scenario of [
    { allow: true, options: { ...research, scope: { ...selectedScope, explicit_documents: undefined } }, webVisible: true },
    { allow: true, options: { ...research, scope: { ...selectedScope, document_count: 0 } }, webVisible: true },
    { allow: false, options: { ...research, scope: selectedScope }, webVisible: false },
    { allow: true, options: { scope: selectedScope }, webVisible: true },
  ]) {
    const agent = harness(async (_url, init) => {
      const body = JSON.parse(String(init?.body));
      assert.equal(body.tools.some((tool: { function: { name: string } }) => tool.function.name === "search_web"), scenario.webVisible);
      assert.doesNotMatch(body.messages[0].content, /The user explicitly selected local documents/);
      return response([{ content: refusal }]);
    }, async () => { assert.fail("the runner must not search in the background"); }, scenario.allow, scenario.options);
    assert.equal((await agent.run()).status, "completed");
  }
});

test("research schedules notes, follows a source failure, reloads findings and finishes early", async () => {
  const requests: Record<string, any>[] = [];
  const batch = [
    call("update_research_notes", { entries: notes.map(({ subquestion }) => ({ subquestion })) }),
    call("search_documents", { query: "first test" }),
    call("search_documents", { query: "alternate test" }),
    call("update_research_notes", { entries: notes.map(({ subquestion, finding, citations, conflict }) => ({ subquestion, finding, citations, conflict })) }),
    call("read_research_notes", { subquestion: notes[1]!.subquestion }),
  ];
  let attempts = 0;
  let updates = 0;
  const agent = harness(async (_url, init) => {
    requests.push(JSON.parse(String(init?.body)));
    const next = batch[attempts++];
    if (!next) return response([{ content: `COMPLETION: complete\n${report}` }]);
    return response([{ tool_calls: [next] }], "tool_calls");
  }, async (url, init) => {
    const args = JSON.parse(String(init?.body));
    const name = new URL(String(url)).pathname.split("/").at(-1);
    if (name === "update_research_notes") {
      const current = ++updates === 1 ? notes.map(({ id, subquestion }) => ({ id, subquestion, evidence_ids: [] })) : notes;
      return Response.json({ ...empty, status: "ok", notebook: { version: updates, notes: current } });
    }
    if (name === "read_research_notes") return Response.json({ ...empty, status: "ok", notebook: { version: 2, notes: [notes[1]] } });
    if (args.query === "first test") return Response.json({ ...empty, status: "error", error: { code: "TOOL_UNAVAILABLE", message: "Source failed", retryable: true } });
    return Response.json({ ...empty, status: "ok", evidence: [noteEvidence, secondEvidence] });
  }, false, research);
  const result = await agent.run();
  assert.equal(result.status, "completed");
  assert.equal(result.completion, "complete");
  assert.equal(result.answer, report.replace("## 引用来源\n", "## 引用来源\n\n").replace("\n## 引用来源", "\n\n## 引用来源"));
  assert.ok(requests.every((request) => request.max_tokens === 4096));
  assert.deepEqual(result.evidence_ids, ["ev:lab", "ev:field"]);
  assert.equal(result.model_attempts, 6);
  assert.match(JSON.stringify(requests.at(-1)?.messages), /11 hours under load.*ev:field/);
  assert.deepEqual(requests[0]?.tools.map((tool: { function: { name: string } }) => tool.function.name),
    ["search_documents", "read_source", "update_research_notes", "read_research_notes"]);
  assert.equal(agent.events.some((event) => event.type === "text.delta"), false);
});

test("oversized history reloads persisted notes and stable original evidence into reserved synthesis", async () => {
  let attempts = 0;
  let bridgeCalls = 0;
  let compacted = 0;
  const agent = harness(async (_url, init) => {
    const request = JSON.parse(String(init?.body));
    ++attempts;
    if (request.messages[0].content.includes("prior tool history was compacted") || attempts === 16) {
      compacted++;
      assert.equal(request.messages.length, 2);
      const context = JSON.parse(request.messages[1].content);
      assert.deepEqual(context.notebook, { version: 2, notes });
      assert.equal(context.evidence[0].evidence_id, "ev:lab");
      assert.equal(context.evidence[0].label, "E1");
      assert.match(context.evidence[0].text, /^Lab test/);
      assert.equal(context.evidence[1].evidence_id, "ev:field");
      assert.ok(Buffer.byteLength(String(init?.body)) < 96 * 1024);
    }
    if (attempts === 16) {
      assert.equal(request.tools, undefined);
      return response([{ content: `COMPLETION: partial\n${report}` }]);
    }
    const spec = attempts === 1 ? call("read_research_notes", {}, `call_${attempts}`)
      : call("search_documents", { query: "battery" }, `call_${attempts}`);
    return response([{ tool_calls: [spec] }], "tool_calls");
  }, async () => {
    if (++bridgeCalls === 1) return Response.json({ ...empty, status: "ok", notebook: { version: 2, notes } });
    return Response.json({ ...empty, status: "ok", evidence: [
      { ...noteEvidence, text: noteEvidence.text + " 测".repeat(4000) }, secondEvidence,
    ] });
  }, false, research);
  const result = await agent.run();
  assert.equal(result.status, "completed");
  assert.equal(result.completion, "partial");
  assert.equal(result.model_attempts, 16);
  assert.equal(bridgeCalls, 15);
  assert.ok(compacted > 1);
});

test("an over-budget research batch stays serial, skips excess calls and reserves one tool-free request", async () => {
  let attempts = 0;
  let bridgeCalls = 0;
  let active = 0;
  let peak = 0;
  const agent = harness(async (_url, init) => {
    if (++attempts === 1) {
      const batch = Array.from({ length: 28 }, (_, index) => ({ ...call("search_documents", { query: "battery" }, `call_${index}`), index }));
      return response([{ tool_calls: batch }], "tool_calls");
    }
    assert.equal(JSON.parse(String(init?.body)).tools, undefined);
    return response([{ content: refusal }]);
  }, async () => {
    bridgeCalls++;
    peak = Math.max(peak, ++active);
    await new Promise((resolve) => setTimeout(resolve, 1));
    active--;
    return Response.json(empty);
  }, false, research);
  const result = await agent.run();
  assert.equal(result.status, "completed");
  assert.equal(result.completion, "partial");
  assert.equal(result.answer, refusal);
  assert.equal(result.model_attempts, 2);
  assert.equal(bridgeCalls, 24);
  assert.equal(peak, 1);
  assert.equal(agent.events.filter((event) => event.type === "tool.started").length, 24);
});

test("a failed reserved synthesis keeps evidence in trace and avoids extra requests", async () => {
  let attempts = 0;
  let bridgeCalls = 0;
  const agent = harness(async (_url, init) => {
    if (++attempts === 16) {
      assert.equal(JSON.parse(String(init?.body)).tools, undefined);
      return Response.json({ error: { message: "temporarily unavailable" } }, { status: 503 });
    }
    return response([{ tool_calls: [call("search_documents", { query: "battery" }, `call_${attempts}`)] }], "tool_calls");
  }, async () => {
    bridgeCalls++;
    return Response.json({ ...empty, status: "ok", evidence: [noteEvidence] });
  }, false, research);
  const result = await agent.run();
  assert.equal(result.status, "failed");
  assert.equal(result.model_attempts, 16);
  assert.equal(bridgeCalls, 15);
  assert.equal(agent.events.at(-1)?.type, "run.failed");
  assert.ok(agent.events.some((event) => event.type === "tool.completed" && event.data.evidence_ids.includes("ev:lab")));
});

test("cancellation during a research tool prevents any new request", async () => {
  const controller = new AbortController();
  let attempts = 0;
  let bridgeCalls = 0;
  const agent = harness(async () => {
    attempts++;
    return response([{ tool_calls: [call("search_documents", { query: "battery" })] }], "tool_calls");
  }, async () => {
    bridgeCalls++;
    controller.abort();
    return Response.json(empty);
  }, false, { ...research, signal: controller.signal });
  const result = await agent.run();
  assert.equal(result.status, "cancelled");
  assert.equal(attempts, 1);
  assert.equal(bridgeCalls, 1);
  assert.equal(agent.events.at(-1)?.type, "run.cancelled");
});

test("research time limit accepts only the explicit mode, and an expired deadline dispatches nothing", async () => {
  const input = {
    question: "Battery duration?", allow_web: false, bridge_url: "http://127.0.0.1/internal/tasks/0123456789abcdef0123456789abcdef/tools/",
    bridge_token: "random-test-bridge-secret-0123456789", deadline_ms: Date.now() + 590_000,
  };
  const model_permit_url = new URL("../model-permit", input.bridge_url).href;
  assert.throws(() => parseAgentInput(input));
  assert.throws(() => parseAgentInput({ ...input, ...research }));
  assert.throws(() => parseAgentInput({ ...input, ...research, model_permit_url: model_permit_url.replace("127.0.0.1", "example.invalid") }));
  assert.throws(() => parseAgentInput({ ...input, ...research, model_permit_url: model_permit_url.replace("model-permit", "tools/read_source") }));
  assert.equal(parseAgentInput({ ...input, ...research, model_permit_url }).mode, "research");
  assert.throws(() => parseAgentInput({ ...input, ...research, model_permit_url, deadline_ms: Date.now() + 601_000 }));
  const unexpected = async () => { assert.fail("dispatched after deadline"); };
  const result = await harness(unexpected, unexpected, false, { ...research, duration: -1 }).run();
  assert.equal(result.status, "failed");
  assert.equal(result.code, "DEADLINE_EXCEEDED");
  assert.equal(result.model_attempts, 0);
});

test("a cancellation recorded by the backend after a tool prevents the next model dispatch", async () => {
  let permits = 0;
  let requests = 0;
  let tools = 0;
  const agent = harness(async () => {
    requests++;
    return response([{ tool_calls: [call("search_documents", { query: "battery" })] }], "tool_calls");
  }, async () => {
    tools++;
    return Response.json({ ...empty, status: "ok", evidence: [noteEvidence] });
  }, false, { ...research, permit: async () => ++permits === 1 ? Response.json({ ok: true })
    : Response.json({ error: { code: "CANCELLED", message: "Task cancelled." } }, { status: 409 }) });
  const result = await agent.run();
  assert.equal(result.status, "cancelled");
  assert.equal(result.model_attempts, 1);
  assert.equal(permits, 2);
  assert.equal(requests, 1);
  assert.equal(tools, 1);
  assert.equal(agent.events.filter((event) => event.type === "model.started").length, 1);
  assert.equal(agent.events.at(-1)?.type, "run.cancelled");
});

test("the reserved final synthesis also requires a fresh permit and a denial does not count", async () => {
  let permits = 0;
  let requests = 0;
  const agent = harness(async () => {
    requests++;
    return response([{ tool_calls: [call("search_documents", { query: "battery" }, `call_${requests}`)] }], "tool_calls");
  }, async () => Response.json({ ...empty, status: "ok", evidence: [noteEvidence] }), false,
  { ...research, permit: async () => ++permits < 16 ? Response.json({ ok: true })
    : Response.json({ error: { code: "BUDGET_EXCEEDED", message: "No permit left." } }, { status: 409 }) });
  const result = await agent.run();
  assert.equal(result.status, "failed");
  assert.equal(result.code, "BUDGET_EXCEEDED");
  assert.equal(result.model_attempts, 15);
  assert.equal(permits, 16);
  assert.equal(requests, 15);
  assert.equal(agent.events.filter((event) => event.type === "model.completed").length, 15);
});

test("a permit transport error, malformed reply or non-200 success marker fails closed before first dispatch", async () => {
  const unexpected = async () => { assert.fail("dispatched without a valid permit"); };
  const scenarios: Array<() => Promise<Response>> = [
    async () => { throw new Error("transport error"); },
    async () => Response.json({ ok: "true" }),
    async () => Response.json({ ok: true }, { status: 201 }),
  ];
  for (const permit of scenarios) {
    let permitRequests = 0;
    const agent = harness(unexpected, unexpected, false,
      { ...research, permit: async () => { permitRequests++; return permit(); } });
    const result = await agent.run();
    assert.equal(result.status, "failed");
    assert.equal(result.code, "MODEL_PERMIT_UNAVAILABLE");
    assert.equal(result.model_attempts, 0);
    assert.equal(permitRequests, 1);
    assert.deepEqual(agent.events.map((event) => event.type), ["run.failed"]);
  }
});

test("research deadline interrupts in-flight model transport and leaves no success event", async () => {
  let requests = 0;
  let didAbort = false;
  const agent = harness(async (_url, init) => {
    requests++;
    return new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener("abort", () => {
        didAbort = true;
        reject(init.signal?.reason);
      }, { once: true });
    });
  }, async () => { assert.fail("unexpected tool after deadline"); }, false, { ...research, duration: 100 });
  const result = await agent.run();
  assert.equal(result.status, "failed");
  assert.equal(result.code, "DEADLINE_EXCEEDED");
  assert.equal(requests, 1);
  assert.equal(didAbort, true);
  assert.equal(agent.events.at(-1)?.type, "run.failed");
});

test("research rejects invalid references and downgrades an uncovered completion claim", async () => {
  async function run(answer: string) {
    let attempts = 0;
    return harness(async () => ++attempts === 1
      ? response([{ tool_calls: [call("search_documents", { query: "battery" })] }], "tool_calls")
      : response([{ content: `COMPLETION: complete\n${answer}` }]),
    async () => Response.json({ ...empty, status: "ok", evidence: [noteEvidence, secondEvidence] }), false, research).run();
  }
  const invalid = await run(report.replaceAll("[E2]", "[E3]"));
  assert.equal(invalid.status, "failed");
  assert.equal(invalid.code, "INVALID_CITATION");
  const malformed = await run(report.replace("## 逐项分析", "## 其他"));
  assert.equal(malformed.status, "failed");
  assert.equal(malformed.code, "INVALID_REPORT");
  const uncovered = await run(report);
  assert.equal(uncovered.status, "completed");
  assert.equal(uncovered.completion, "partial");
});

test("research generates source entries from delivered titles and accepts unambiguous grouped citations", () => {
  const directory = new Map([
    ["E1", { ...noteEvidence, title: "Lab\n## false [E99] <script>" }], ["E2", secondEvidence],
  ]);
  const body = report.split("\n## 引用来源")[0]!.replace("[E1] [E2]", "[E1, E2]");
  const result = researchAnswer("COMPLETION: complete\n" + body, directory, { version: 2, notes });
  assert.equal(result.completion, "complete");
  assert.ok(result.answer.includes("gap. [E1][E2]"));
  assert.match(result.answer, /\n- \[E1\] Lab &#35;&#35; false &#91;E99&#93; &#60;script&#62;\n- \[E2\] Field$/);
  for (const invalid of ["[E1, E99]", "[E1, 2]", "[E1/E2]", "[E1", "【E1】", "[web:abc]", "[[E1]]", "[E1](https://example.invalid)"]) {
    assert.throws(() => researchAnswer(body.replace("[E1][E2]", invalid).replace("[E1, E2]", invalid), directory), { code: "INVALID_CITATION" });
  }
  assert.throws(() => researchAnswer(body + "\n\n## 引用来源\n- [E99] untrusted", directory), { code: "INVALID_CITATION" });
  assert.throws(() => researchAnswer(body + "\n\n### 引用来源\n- [E1] untrusted", directory), { code: "INVALID_REPORT" });
  assert.throws(() => researchAnswer(body + "\n- [E1] untrusted", directory), { code: "INVALID_REPORT" });
});

test("completion requires every finding to have its own cited bullet and no unresolved gap or conflict", () => {
  const directory = new Map([["E1", noteEvidence], ["E2", secondEvidence]]);
  const run = (markdown = report, savedNotes = notes) => researchAnswer(`COMPLETION: complete\n${markdown}`, directory, { version: 2, notes: savedNotes });
  assert.equal(run().completion, "complete");
  assert.equal(run(report, [notes[0]!, { ...notes[1]!, conflict: "Sources still disagree" }]).completion, "partial");
  assert.equal(run(report, [notes[0]!, { ...notes[1]!, gap: "Test conditions are unknown" }]).completion, "partial");
  const sharedNotes = [notes[0]!, { ...notes[1]!, evidence_ids: ["ev:lab"], citations: ["E1"] }];
  const secondBullet = "- Field duration?：11 hours under load [E2]";
  assert.equal(run(report.replace(secondBullet, ""), sharedNotes).completion, "partial");
  assert.equal(run(report, sharedNotes).completion, "partial");
  assert.equal(run(report.replace(secondBullet, secondBullet.replace("[E2]", "[E1]")), sharedNotes).completion, "complete");
  assert.equal(run(report.replace(secondBullet, secondBullet.replace("11 hours under load", "unknown"))).completion, "partial");
});

test("a plan can expand past five findings and each additional finding still needs its assigned citation", () => {
  const samples = Array.from({ length: 25 }, (_, i) => ({
    subquestion: `Sample ${i + 1}?`, finding: `Mass ${i + 1} g`, evidence_ids: [`sample:${i + 1}`],
  }));
  const directory = new Map(samples.map((sample, i) => [`E${i + 1}`, { evidence_id: sample.evidence_ids[0]! }]));
  function sampleReport(count: number) {
    const findings = samples.slice(0, count).map((sample, i) => `- ${sample.subquestion}：${sample.finding} [E${i + 1}]`);
    return ["# Lab report", "## 研究问题与范围", "Sample weights.", "## 主要发现", ...findings,
      "## 逐项分析", "See the measurements above.", "## 冲突与不确定性", "None recorded.", "## 结论", "Each sample was measured."].join("\n");
  }
  function run(count: number, body = sampleReport(count), marker = "complete") {
    return researchAnswer(`COMPLETION: ${marker}\n${body}`, directory, { version: 2, notes: samples.slice(0, count) }).completion;
  }
  for (const count of [2, 5, 6, 24]) assert.equal(run(count), "complete", `notebook with ${count} notes`);
  for (const count of [1, 25]) assert.equal(run(count), "partial", `notebook with ${count} notes`);
  const body = sampleReport(6);
  const lastFinding = "- Sample 6?：Mass 6 g [E6]";
  assert.equal(run(6, body.replace(lastFinding, "")), "partial");
  assert.equal(run(6, body.replace(lastFinding, lastFinding.replace("[E6]", "[E1]"))), "partial");
  assert.equal(run(6, body, "partial"), "partial");
});
