"""Local test peer for verify_stage3_faults.py. No external provider or vector service."""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
import uvicorn

from apps.api.stage1 import create_stage1_app
from research_core import DeepSeekWebProvider, Library, WebResearch
from research_core.research import REPORT_SECTIONS


FIRST = "https://example.com/battery/first"
PENDING = "https://example.com/battery/pending"
PHASE = os.environ["STAGE3_FAULT_PHASE"]
DATA = Path(os.environ["STAGE3_FAULT_DATA"])
PEER = "tests.fixtures.stage3_fault_peer"


def barrier():
    (DATA / (PHASE + ".ready")).write_text(str(os.getpid()))
    while True:
        time.sleep(1)


def emit(event_type, **data):
    print(json.dumps({"type": event_type, "data": data}, ensure_ascii=False), flush=True)


def agent():
    config = json.load(sys.stdin)
    headers = {"Authorization": "Bearer " + config["bridge_token"]}
    with httpx.Client(headers=headers, timeout=120, trust_env=False) as client:
        def tool(name, body, call_id):
            emit("tool.started", name=name, call_id=call_id, arguments=body)
            response = client.post(config["bridge_url"] + name, json=body)
            response.raise_for_status()
            data = response.json()
            assert data["status"] == "ok", data["status"]
            emit("tool.completed", name=name, call_id=call_id, status="ok", elapsed_ms=1,
                degraded=False, evidence_ids=[item["evidence_id"] for item in data.get("evidence", [])],
                reused=data.get("reused", False))
            return data

        if PHASE == "fetch":
            # The real provider adapter requires a URL already authorized by the
            # scoped question. Keep one completed source and one pending source.
            [evidence] = tool("fetch_web_source", {"url": FIRST}, "first")["evidence"]
            tool("update_research_notes", {"entries": [{
                "subquestion": "Duration", "finding": "12 hours", "citations": [evidence["label"]],
            }]}, "note")
            tool("fetch_web_source", {"url": PENDING}, "pending")
            raise AssertionError("Pending provider unexpectedly returned")

        checkpoint = config["checkpoint"]
        [evidence] = checkpoint["evidence"]
        assert checkpoint["notebook"]["version"] == 1
        reused = tool("fetch_web_source", {"url": FIRST}, "reused")
        assert reused["reused"] and reused["evidence"][0]["evidence_id"] == evidence["evidence_id"]
        client.post(config["model_permit_url"]).raise_for_status()
        emit("model.started", model="deepseek-flash", attempt=1, checkpoint_evidence_ids=[evidence["evidence_id"]])
        if PHASE == "model":
            barrier()
        emit("model.completed", model="deepseek-flash", attempt=1, status="ok", elapsed_ms=1, usage=None)
        markdown = "\n\n".join(["# Battery", *(
            f"## {heading}\n\n{body}" for heading, body in zip(REPORT_SECTIONS, [
                "Battery test", "Battery lasted 12 hours. [E1]", "Original samples. [E1]",
                "Second source unavailable.", "The first source reports 12 hours. [E1]", "- [E1] Original",
            ], strict=True)
        )])
        emit("run.completed", answer=markdown, completion="partial", model_attempts=1,
            evidence_ids=[evidence["evidence_id"]])


def library():
    instance = Library(DATA, qdrant_url="http://unused.invalid")
    instance._vectors.add = lambda *_: None
    instance.cleanup_vectors = lambda: None
    return instance


def parser():
    import research_core.library as core_library
    from research_core.__main__ import main

    if PHASE == "parse":
        core_library.parse_snapshot = lambda *_, **__: barrier()
    instance = library()
    # The production CLI creates the library via its class. Retain the real
    # parser and lexical publishing code while bypassing vector I/O only.
    core_library.Library.from_env = classmethod(lambda *_: instance)
    sys.argv = [sys.argv[0], *sys.argv[2:]]
    raise SystemExit(main())


def server(host, port):
    async def provider(request):
        url = json.loads(request.content)["url"]
        with (DATA / "provider-calls.jsonl").open("a") as calls:
            calls.write(json.dumps({"phase": PHASE, "url": url}) + "\n")
        if url == PENDING and PHASE == "fetch":
            (DATA / (PHASE + ".ready")).write_text(str(os.getpid()))
            await asyncio.Future()
        if url == FIRST and PHASE == "fetch":
            return httpx.Response(200, json={"title": "Original", "content": "Battery lasted 12 hours."})
        raise AssertionError("Unexpected upstream fetch")

    web = WebResearch(DATA, DeepSeekWebProvider("offline-test-key", transport=httpx.MockTransport(provider)))
    authority = f"{host}:{port}"
    app = create_stage1_app(library(), env=dict(os.environ), host=authority, serve_web=False, web_research=web)
    worker = app.state.task_worker
    store = app.state.task_store
    launch = worker.run_child

    async def run_child(task_id, command, **kwargs):
        if command[:3] == [sys.executable, "-m", "research_core"]:
            replacement = [sys.executable, "-m", PEER, "parser", *command[3:]]
        else:
            assert command == worker.runner_command("agent")
            replacement = [sys.executable, "-m", PEER, "agent"]
        return await launch(task_id, replacement, **kwargs)

    worker.run_child = run_child
    if PHASE == "report-before":
        original = store._event

        def pause_before_commit(db, task_id, event_type, data):
            original(db, task_id, event_type, data)
            if event_type == "completed":
                barrier()

        store._event = pause_before_commit
    if PHASE == "report-after":
        original = store.finish

        def pause_after_commit(task_id, status, **kwargs):
            result = original(task_id, status, **kwargs)
            if result["status"] == "succeeded" and result["kind"] == "answer":
                barrier()
            return result

        store.finish = pause_after_commit
    uvicorn.run(app, host=host, port=port, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    role = sys.argv[1]
    if role == "parser":
        parser()
    elif role == "agent":
        agent()
    else:
        assert role == "server"
        server(sys.argv[2], int(sys.argv[3]))
