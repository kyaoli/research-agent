import asyncio
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from apps.api.agent_tools import observation, tool_error
from apps.langgraph_runner import context
from apps.langgraph_runner.graph import REFUSAL, Runtime, run
from apps.langgraph_runner.transport import ModelConfig, RunError, Transport


def request(**overrides):
    return {"question": "Verify the Docker conditions.", "mode": "research", "allow_web": True,
            "deadline_ms": int(time.time() * 1000) + 60_000, **overrides}


def call(name, **args):
    return {"id": uuid4().hex, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class ScriptedTransport:
    config = SimpleNamespace(model="deepseek-flash", provider="deepseek")

    def __init__(self, replies, invoke=None):
        self.replies = iter(replies)
        self.tool = invoke
        self.requests = []
        self.invocations = []
        self.permits = 0

    async def permit(self):
        self.permits += 1

    async def complete(self, payload, on_text):
        self.requests.append(payload)
        reply = next(self.replies)
        if isinstance(reply, list):
            return {"role": "assistant", "content": "", "tool_calls": reply}, "tool_calls", None, 200
        for token in reply:
            on_text(token)
        return {"role": "assistant", "content": reply}, "stop", None, 200

    async def invoke(self, name, args):
        self.invocations.append((name, args))
        return self.tool(name, args)


def execute(request, backend, mode="agent"):
    events = []
    status = asyncio.run(run(mode, request, backend, events.append))
    assert status == events[-1]["type"]
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    return events


def decisions(events, node):
    return [e["data"] for e in events if e["type"] == "graph.decision" and e["data"]["node"] == node]


def test_repeated_fetch_failures_across_searches_stop_the_current_batch_and_degrade():
    def tool(name, args):
        if name == "search_web":
            return observation(candidates=[{"candidate_id": "docker", "url": "https://docs.docker.com/path?private=value"}])
        return tool_error("NO_CONTENT", "Provider HTTP 404")

    replies = [
        [call("search_web", query="Docker")],
        [call("fetch_web_source", candidate_id="docker"), call("fetch_web_source", candidate_id="docker")],
        [call("search_web", query="Docker reference")],
        [call("fetch_web_source", candidate_id="docker") for _ in range(13)],
        REFUSAL,
    ]
    transport = ScriptedTransport(replies, tool)
    events = execute(request(), transport)
    [opened] = decisions(events, "circuit_breaker")
    assert opened == {"node": "circuit_breaker", "reason": "same_origin_failures",
                      "origin": "https://docs.docker.com", "origin_failures": 3, "streak": 1}
    assert sum(name == "fetch_web_source" for name, _ in transport.invocations) == 3
    assert len(transport.invocations) == 5
    assert transport.permits == len(transport.requests) == 5
    assert "tools" not in transport.requests[-1]
    assert events[-1]["data"] == {"answer": REFUSAL, "completion": "partial", "evidence_ids": [], "model_attempts": 5}


def test_consecutive_failures_across_origins_trip_and_success_resets():
    partial_failures = [call("fetch_web_source", url=f"https://example{i}.com") for i in range(3)]
    capped_failures = [call("fetch_web_source", url=f"https://example{i}.org") for i in range(6)]
    transport = ScriptedTransport(
        [[*partial_failures, call("search_web", query="Docker"), *capped_failures], REFUSAL],
        lambda name, _: observation(candidates=[{"candidate_id": "ok"}]) if name == "search_web" else tool_error("NO_CONTENT", "404"),
    )
    events = execute(request(), transport)
    assert decisions(events, "circuit_breaker")[0]["reason"] == "consecutive_failures"
    assert len(transport.invocations) == 3 + 1 + 4


def test_local_first_holds_web_for_the_whole_assistant_batch_then_releases_on_empty_local_search():
    transport = ScriptedTransport([[call("search_documents", query="Q"), call("search_web", query="Q")],
                                   [call("search_web", query="Docker")], REFUSAL], lambda *_: observation())
    events = execute(request(scope={"explicit_documents": True, "document_count": 1}), transport)
    assert [name for name, _ in transport.invocations] == ["search_documents", "search_web"]
    def names(i):
        return {t["function"]["name"] for t in transport.requests[i]["tools"]}
    assert "search_web" not in names(0) and "search_web" in names(1)
    denied = [e["data"] for e in events if e["type"] == "tool.completed" and e["data"]["status"] == "error"]
    assert denied[0]["error"]["code"] == "TOOL_NOT_ALLOWED"


@pytest.mark.parametrize(("batch", "model_count", "tool_count", "reason"), [
    (30, 2, 24, "tool_limit"), (1, 16, 15, "model_limit"),
])
def test_three_dimensional_budget_reserves_one_tool_free_request(batch, model_count, tool_count, reason):
    turns = [[call("search_documents", query="Q") for _ in range(batch)] for _ in range(model_count - 1)]
    transport = ScriptedTransport([*turns, REFUSAL], lambda *_: observation())
    events = execute(request(), transport)
    assert len(transport.requests) == model_count and len(transport.invocations) == tool_count
    assert decisions(events, "final_round")[-1]["reason"] == reason
    assert "tools" not in transport.requests[-1]


def test_no_model_dispatch_after_denied_permit_including_repair():
    class DenySecond(ScriptedTransport):
        async def permit(self):
            await super().permit()
            if self.permits == 2:
                raise RunError("CANCELLED", "Task cancelled")

    restored = {"evidence": [{"label": "E1", "evidence_id": "original", "source_kind": "document", "text": "128"}],
                "notebook": {"version": 1, "notes": []}}
    transport = DenySecond(["wrong report structure"])
    events = execute(request(checkpoint=restored), transport)
    assert transport.permits == 2 and len(transport.requests) == 1
    assert events[-1]["type"] == "run.cancelled"
    assert events[-1]["data"]["model_attempts"] == 1
    assert decisions(events, "repair_report")[0]["repair_count"] == 1
    assert [e["data"]["checkpoint_evidence_ids"] for e in events if e["type"] == "model.started"] == [["original"]]
    prompt = json.loads(transport.requests[0]["messages"][-1]["content"])
    assert prompt["restored_checkpoint"] and prompt["evidence"][0]["text"] == "128"


def test_deadline_aborts_inflight_model_and_slow_tools_reserve_final_round():
    async def scenario():
        class Slow(ScriptedTransport):
            async def complete(self, payload, on_text):
                await asyncio.sleep(60)
        events = []
        await run("agent", request(deadline_ms=int(time.time() * 1000) + 150), Slow([]), events.append)
        assert events[-1]["data"]["code"] == "DEADLINE_EXCEEDED"
        assert any(e["type"] == "model.completed" and e["data"]["error_code"] == "DEADLINE_EXCEEDED" for e in events)
    asyncio.run(scenario())
    runtime = Runtime("agent", request(), ScriptedTransport([]), lambda _: None)
    state = runtime.restore({})
    runtime.deadline = time.monotonic() + runtime.reserve / 2
    assert runtime.budget(state)["final_reason"] == "time_reserve"


def test_all_context_tiers_preserve_restored_label_directory(monkeypatch):
    rows = {f"E{i}": {"label": f"E{i}", "source_kind": "document", "evidence_id": f"doc:{i}",
                       "text": '"漢' * 500, "title": "metadata" * 30} for i in range(1, 13)}
    state = {"evidence": rows, "notebook": {"version": 2, "notes": []}, "errors": [], "candidates": {},
             "recent_tools": [], "final_round": False}
    cap = context.CONTEXT_BYTES
    for expected in range(1, 8):
        monkeypatch.setattr(context, "CONTEXT_BYTES", cap)
        content, tier = context.compact_context("Q", state, restored=True)
        data = json.loads(content)
        assert tier == expected
        assert [row["label"] for row in data["evidence"]] == list(rows)
        assert data["restored_checkpoint"] and data["notebook"]["version"] == 2
        cap = context.encoded_size(content) - 1


def test_qa_stream_only_one_call_without_refusal_fragments():
    for answer in ("The supported value is 128 [E1].", REFUSAL):
        transport = ScriptedTransport([answer])
        events = execute({"question": "value?", "evidence": [{"label": "E1", "text": "128"}],
                          "deadline_ms": 10_000}, transport, "qa")
        delta = "".join(e["data"]["delta"] for e in events if e["type"] == "text.delta")
        assert delta == ("" if answer == REFUSAL else answer)
        assert transport.permits == 0 and len(transport.requests) == 1 and "tools" not in transport.requests[0]
        assert events[-1]["data"]["answer"] == answer


@pytest.mark.parametrize("code", ["CANCELLED", "DEADLINE_EXCEEDED", "BUDGET_EXCEEDED"])
def test_backend_permit_denial_preserves_authoritative_code_without_model_contact(code):
    async def scenario():
        url = "http://bridge.invalid/internal/tasks/" + "a" * 32 + "/model-permit"
        def handler(request):
            assert str(request.url) == url and request.headers["Authorization"] == "Bearer test"
            return httpx.Response(409, json={"error": {"code": code, "message": "Task stopped."}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            transport = Transport(ModelConfig("deepseek-flash", "deepseek", "http://provider.invalid", "key"),
                                  client, client, {"model_permit_url": url, "bridge_token": "test"})
            with pytest.raises(RunError) as error:
                await transport.permit()
            assert error.value.code == code
    asyncio.run(scenario())


@pytest.mark.parametrize("revision", ["correct", "unavailable", "worse", "refusal"])
def test_one_targeted_repair_publishes_only_verified_content_or_previous_safe_partial(revision):
    template = """COMPLETION: partial
# A bounded value
## 研究问题与范围
The question concerns a field's length.
## 主要发现
The field has a documented maximum [E1].
## 逐项分析
The maximum is {number} characters [E1].
## 冲突与不确定性
Only the upper bound was checked.
## 结论
The documented upper bound applies [E1]."""
    original = template.format(number=1128)
    corrected = template.format(number=128)
    class RepairModel(ScriptedTransport):
        async def complete(self, payload, on_text):
            if revision == "unavailable" and self.requests:
                self.requests.append(payload)
                raise RunError("MODEL_REQUEST_FAILED", "Model provider returned HTTP 503.", 503)
            return await super().complete(payload, on_text)
    revised = {"correct": corrected, "unavailable": "", "worse": "broken", "refusal": REFUSAL}[revision]
    transport = RepairModel([original, revised])
    req = request(checkpoint={"evidence": [{"label": "E1", "evidence_id": "old", "source_kind": "document",
                                            "text": "128 characters is the maximum."}],
                              "notebook": {"version": 0, "notes": []}})
    events = execute(req, transport)
    assert transport.permits == len(transport.requests) == 2
    assert "tools" not in transport.requests[-1]
    feedback = json.loads(transport.requests[-1]["messages"][-1]["content"])
    assert "1128" in feedback["issues"][0] and "1128" in feedback["draft"]
    first, *second = decisions(events, "verify_report")
    assert first["diagnostics"] == [{"kind": "number", "section": "逐项分析", "labels": ["E1"]}]
    published = events[-1]["data"]["answer"]
    assert "1128" not in published and "[E1]" in published
    if revision == "correct":
        assert "128 characters" in published and second[0]["reason"] == "passed"
    elif revision == "unavailable":
        assert not second
        assert decisions(events, "repair_report")[-1]["reason"] == "revision_unavailable"
    else:
        assert second[0]["reason"] == "previous_partial_retained"


def test_stream_assembles_fragmented_arguments_and_cache_aware_usage_without_retries():
    async def scenario():
        raw_arguments = '{"query":"Docker"}'
        chunks = [
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call", "function": {
                "name": "search_", "arguments": raw_arguments[:6],
            }}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {
                "name": "web", "arguments": raw_arguments[6:],
            }}]}, "finish_reason": "tool_calls"}]},
            {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 8, "total_tokens": 108,
                                      "prompt_tokens_details": {"cached_tokens": 30}}},
        ]
        response = "".join("data: " + json.dumps(chunk) + "\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        requests = []
        def serve(request):
            requests.append(request)
            return httpx.Response(200, text=response)
        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            transport = Transport(ModelConfig("gpt-6-luna", "cpa", "http://model.invalid", "model-key"),
                                  client, client, {})
            message, finish, usage, status = await transport.complete({}, lambda _: None)
        assert finish == "tool_calls" and status == 200
        assert message["tool_calls"][0]["function"] == {"name": "search_web", "arguments": raw_arguments}
        assert usage["input_tokens"] == 70 and usage["cache_read_tokens"] == 30 and usage["total_tokens"] == 108
        assert len(requests) == 1 and requests[0].headers["Authorization"] == "Bearer model-key"
    asyncio.run(scenario())


def test_stream_rejects_oversize_unterminated_line_before_waiting_for_eof():
    class Data(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(3):
                yield b"x" * (48 * 1024)
            pytest.fail("The oversized line must fail before reading more of the stream.")
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=Data()))) as client:
            transport = Transport(ModelConfig("deepseek-flash", "deepseek", "http://model.invalid", "test"),
                                  client, client, {})
            with pytest.raises(RunError) as error:
                await transport.complete({}, lambda _: None)
            assert error.value.code == "MODEL_OUTPUT_LIMIT"
    asyncio.run(scenario())
