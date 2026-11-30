"""Exercise both runner processes across a business checkpoint with an offline model."""

import asyncio
import io
import json
import os
import shutil
import socket
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import Request
from fastapi.responses import JSONResponse, Response

from workbench_fixtures import fixture_owner, offline_app, private_base
from apps.api.task_store import TaskError
from apps.api.worker import TaskWorker
from research_core import DeepSeekWebProvider, Library, WebResearch
from research_core.research import REPORT_SECTIONS


SOURCE = "https://example.org/battery"
EXCERPT = "Battery runtime reached 12 hours."
FINDING = "The runtime reached 12 hours. [E1]"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def check_runner_output(monkeypatch, validators):
    launch = TaskWorker.run_child

    async def checked_launch(worker, task_id, command, **kwargs):
        exit_code, events = await launch(worker, task_id, command, **kwargs)
        for seq, event in enumerate(events, start=1):
            validators["WorkbenchRunEvent"].validate(event)
            assert event["seq"] == seq and event["run_id"] == events[0]["run_id"]
        return exit_code, events

    monkeypatch.setattr(TaskWorker, "run_child", checked_launch)


def model_answer(body, *, text=None, tool=None, arguments=None):
    message = {"role": "assistant", "content": text}
    finish_reason = "stop"
    if tool:
        message["tool_calls"] = [{"id": f"call_{tool}", "type": "function", "function": {
            "name": tool, "arguments": json.dumps(arguments),
        }}]
        finish_reason = "tool_calls"
    base = {"id": "offline", "model": "deepseek-flash", "created": 123}
    if not body.get("stream"):
        return JSONResponse({**base, "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}]})
    if tool:
        message["tool_calls"][0]["index"] = 0
    events = [
        {**base, "choices": [{"index": 0, "delta": message, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]},
    ]
    data = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return Response(data + "data: [DONE]\n\n", media_type="text/event-stream")


@asynccontextmanager
async def offline_workbench(library, web, runner, model):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        host = f"127.0.0.1:{sock.getsockname()[1]}"
        env = {**os.environ, "RESEARCH_MODEL_PROVIDER": "deepseek", "RESEARCH_MODEL": "deepseek-flash",
               "RESEARCH_RUNNER": runner, "DEEPSEEK_BASE_URL": "http://" + host,
               "DEEPSEEK_API_KEY": "offline", "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}
        app = offline_app(library, host=host, env=env, start_workers=False, serve_web=False, web_research=web)
        app.post("/chat/completions")(model)
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error"))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if serving.done():
                        serving.result()
                    await asyncio.sleep(0.01)
            yield app.state.task_store, app.state.task_worker
        finally:
            server.should_exit = True
            await serving


@pytest.mark.parametrize(("first_runner", "resumed_runner"), [("pi", "langgraph"), ("langgraph", "pi")])
def test_resume_across_real_runner_processes(tmp_path, first_runner, resumed_runner, validators):
    if not shutil.which("node") or not (ROOT / "apps/agent-runner/node_modules/typebox").is_dir():
        pytest.skip("Pi runner dependencies required for cross-runtime verification")

    async def scenario():
        library = Library(tmp_path, qdrant_url="http://unused.invalid")
        reads, requests = [], []

        async def fetch(request):
            reads.append(json.loads(request.content)["url"])
            return httpx.Response(200, json={"title": "Battery test", "content": EXCERPT})

        async def before(request: Request):
            body = await request.json()
            requests.append(body)
            if len(requests) == 1:
                return model_answer(body, tool="fetch_web_source", arguments={"url": SOURCE})
            if len(requests) == 2:
                return model_answer(body, tool="update_research_notes", arguments={"entries": [
                    {"subquestion": "What was the runtime?", "finding": "12 hours", "citations": ["E1"]},
                ]})
            return Response(status_code=503)

        async def after(request: Request):
            body = await request.json()
            requests.append(body)
            markdown = "COMPLETION: partial\n# Runtime\n\n" + "\n\n".join(
                f"## {title}\n\n{section}" for title, section in zip(
                    REPORT_SECTIONS[:-1], ["Battery test", FINDING, FINDING, "One sample only.", FINDING], strict=True,
                )
            )
            return model_answer(body, text=markdown)

        web = WebResearch(tmp_path, DeepSeekWebProvider("offline", transport=httpx.MockTransport(fetch)))
        async with offline_workbench(library, web, first_runner, before) as (store, worker):
            kb = private_base(library, "Checkpoints")
            conversation = store.create_conversation(kb.id, owner_id=fixture_owner(store))
            task = store.enqueue_question(conversation["id"], f"Check {SOURCE}", [], request_key=None,
                                          options={"mode": "research", "allow_web": True})
            with pytest.raises(TaskError) as exc:
                await worker.research(store.claim("answer"))
            assert exc.value.code == "MODEL_REQUEST_FAILED"
            worker.finish_stopped(task, "failed", {"code": exc.value.code, "message": exc.value.message})
            saved = store.research_work(task["id"])
            [evidence] = saved["evidence"]
            assert saved["notes"][0]["evidence_ids"] == [evidence["evidence_id"]]
            parent_trace = store.trace(task["id"])
        assert len(requests) == 3 and reads == [SOURCE]

        async with offline_workbench(library, web, resumed_runner, after) as (store, worker):
            worker.agent_tools.resume_checkpoint(task["id"])
            child = store.resume(task["id"])
            await worker.research(store.claim("answer"))
            result = store.get_task(child["id"])["result"]
            assert result["model_requests"] == 1 and result["tool_calls"] == 0
            assert result["report"]["completion"] == "partial"
            assert result["report"]["citations"][0]["evidence_id"] == evidence["evidence_id"]
            assert len(requests) == 4 and EXCERPT in json.dumps(requests[-1]["messages"])
            assert reads == [SOURCE] and parent_trace == store.trace(task["id"])
            events, _ = store.events_after(child["id"], 0)
            for event in events:
                validators["Stage2BRunEvent"].validate(event)
            [started] = [event for event in events if event["type"] == "model.started"]
            assert started["data"]["checkpoint_evidence_ids"] == [evidence["evidence_id"]]

    asyncio.run(scenario())


@pytest.mark.parametrize(("mode", "schema"), [("rag", "Stage1RunEvent"), ("agent", "Stage2ARunEvent")])
def test_langgraph_workbench_entrypoints(tmp_path, mode, schema, monkeypatch, validators):
    async def scenario():
        library = Library(tmp_path, qdrant_url="http://unused.invalid")
        monkeypatch.setattr(library._vectors, "add", lambda *_: None)

        def offline(*_):
            raise OSError("Offline embedding")

        monkeypatch.setattr(library._embedder, "embed_query", offline)
        kb = private_base(library, "Runtime")
        document, _ = library.register_upload(kb.id, "battery.txt", io.BytesIO(EXCERPT.encode()))
        library.ingest(document.id)
        calls = []

        async def model(request: Request):
            body = await request.json()
            calls.append(body)
            if mode == "agent" and len(calls) == 1:
                return model_answer(body, tool="search_documents", arguments={"query": "Battery runtime"})
            return model_answer(body, text=FINDING)

        async with offline_workbench(library, None, "langgraph", model) as (store, worker):
            conversation = store.create_conversation(kb.id, owner_id=fixture_owner(store))
            task = store.enqueue_question(conversation["id"], "Battery runtime?", [document.id], request_key=None,
                                          options={"mode": mode})
            run = worker.answer if mode == "rag" else worker.research
            await run(store.claim("answer"))
            result = store.get_task(task["id"])["result"]
            assert not result["refused"] and result["citations"][0]["document_id"] == document.id
            assert len(calls) == (1 if mode == "rag" else 2)
            assert EXCERPT in json.dumps(calls[-1]["messages"])
            events, _ = store.events_after(task["id"], 0)
            for event in events:
                validators[schema].validate(event)

    asyncio.run(scenario())


def test_runner_configuration(tmp_path):
    library = Library(tmp_path, qdrant_url="http://unused.invalid")
    worker = offline_app(library, env={}, start_workers=False, serve_web=False).state.task_worker
    assert worker.runner_command("qa")[1:] == ["-m", "apps.langgraph_runner", "qa"]
    with pytest.raises(ValueError, match="RESEARCH_RUNNER"):
        offline_app(library, env={"RESEARCH_RUNNER": "typo"}, start_workers=False, serve_web=False)
