import asyncio
import io
import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from apps.api.agent_tools import document_citation
from apps.api.stage1 import create_stage1_app
from apps.api.task_store import TaskError, TaskStore
from apps.api.worker import received_evidence
from research_core import DeepSeekWebProvider, Library, WebResearch
from research_core.research import REPORT_SECTIONS


@pytest.fixture
def library(tmp_path, monkeypatch):
    library = Library(tmp_path, qdrant_url="http://unused.invalid")
    monkeypatch.setattr(library._vectors, "add", lambda *_: None)

    def offline(*_):
        raise OSError("No embedding service in this test")

    monkeypatch.setattr(library._embedder, "embed_query", offline)
    return library


def enqueue_research(store, kb_id, question, *, allow_web=False):
    conversation = store.create_conversation(kb_id)
    return store.enqueue_question(
        conversation["id"], question, [], request_key=None, options={"mode": "research", "allow_web": allow_web},
    )


def test_web_resume_after_interrupted_fetch_and_report_commit(library, monkeypatch, validators):
    async def scenario():
        first_url, pending_url = "https://example.com/first", "https://example.com/pending"
        calls = []
        fetch_started = asyncio.Event()
        fetch_stopped = asyncio.Event()

        async def provider(request):
            url = json.loads(request.content)["url"]
            calls.append(url)
            if url == pending_url:
                fetch_started.set()
                try:
                    await asyncio.Future()
                finally:
                    fetch_stopped.set()
            return httpx.Response(200, json={"title": "Original", "content": "Battery lasted 12 hours."})

        web = WebResearch(library.data_dir, DeepSeekWebProvider("test-key", transport=httpx.MockTransport(provider)))
        original = create_stage1_app(library, serve_web=False, start_workers=False, web_research=web)
        store = original.state.task_store
        tools = original.state.agent_tools
        kb = library.create_knowledge_base("Interrupted research")
        task = enqueue_research(store, kb.id, f"Compare {first_url} and {pending_url}", allow_web=True)
        running = store.claim("answer")
        store.bind_agent_scope(task["id"], [])
        store.reserve_model_permit(task["id"], time.monotonic() + 30)
        with tools.open_session(running, [], time.monotonic() + 30) as session:
            response = await tools.execute(session, "fetch_web_source", {"url": first_url})
            [evidence] = response["evidence"]
            note = await tools.execute(session, "update_research_notes", {"entries": [{
                "subquestion": "Duration", "finding": "12 hours", "citations": [evidence["label"]],
            }]})
            assert note["notebook"]["version"] == 1
            fetch = asyncio.create_task(tools.execute(session, "fetch_web_source", {"url": pending_url}))
            await asyncio.wait_for(fetch_started.wait(), timeout=1)
            fetch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await fetch
            assert fetch_stopped.is_set()

        reopened = create_stage1_app(
            library, host="testserver", serve_web=False, start_workers=False, web_research=web,
        )
        reopened.state.task_worker.recover()
        store = reopened.state.task_store
        tools = reopened.state.agent_tools
        worker = reopened.state.task_worker
        assert store.get_task(task["id"])["status"] == "interrupted"
        assert store.research_work(task["id"])["evidence"][0]["evidence_id"] == evidence["evidence_id"]

        late, _ = library.register_upload(kb.id, "late.txt", io.BytesIO(b"Unrelated evidence"))
        library.ingest(late.id)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=reopened), base_url="http://testserver") as client:
            endpoint = f"/api/tasks/{task['id']}/resume"
            metadata = (await client.get(endpoint)).json()
            assert metadata["eligible"] and metadata["checkpoint"]["stage"] == "notes_saved"
            assert metadata["checkpoint"]["note_count"] == metadata["checkpoint"]["evidence_count"] == 1
            a, b = await asyncio.gather(client.post(endpoint), client.post(endpoint))
            assert a.status_code == b.status_code == 202
            assert a.json() == b.json()
            first_resume = a.json()
            assert first_resume["retry_of"] == first_resume["resume_of"] == task["id"]
            assert (await client.post(f"/api/tasks/{task['id']}/retry")).status_code == 409

        model_id = evidence["evidence_id"]
        markdown = "\n\n".join(["# Battery", *(
            f"## {heading}\n\n{body}" for heading, body in zip(REPORT_SECTIONS, [
                "Battery test", "Battery lasted 12 hours. [E1]", "Original samples. [E1]",
                "Second source unavailable.", "The first source reports 12 hours. [E1]", "- [E1] Original",
            ], strict=True)
        )])

        async def child(task_id, _command, *, stdin, on_event, **_):
            model_input = json.loads(stdin)
            assert model_input["scope"]["document_count"] == 0
            assert model_input["checkpoint"]["evidence"][0]["text"] == evidence["text"]
            assert model_input["checkpoint"]["notebook"]["notes"][0]["evidence_ids"] == [model_id]
            assert "model_permits" not in store.task_payload(task_id)
            permit = model_input["model_permit_url"].split("/internal/")[1]
            client = httpx.ASGITransport(app=reopened)
            async with httpx.AsyncClient(transport=client, base_url="http://testserver") as api:
                authorization = {"Authorization": f"Bearer {model_input['bridge_token']}"}
                assert (await api.post(f"/internal/{permit}", headers=authorization)).status_code == 200
            session = tools.sessions[task_id]
            response = await tools.execute(session, "fetch_web_source", {"url": first_url})
            assert response["reused"] and response["evidence"][0]["evidence_id"] == model_id
            assert not session.fetch_urls
            events = [
                {"type": "model.started", "data": {
                    "attempt": 1, "model": "deepseek-flash", "checkpoint_evidence_ids": [model_id],
                }},
                {"type": "model.completed", "data": {
                    "attempt": 1, "model": "deepseek-flash", "status": "ok", "elapsed_ms": 1,
                    "usage": None, "http_status": 200, "stop_reason": "stop", "error_code": None,
                }},
                {"type": "run.completed", "data": {
                    "answer": markdown, "model_attempts": 1, "completion": "partial", "evidence_ids": [model_id],
                }},
            ]
            for event in events[:-1]:
                await on_event(event)
            return 0, events

        monkeypatch.setattr(worker, "run_child", child)
        insert_event = store._event

        def fail_report_transaction(db, task_id, event_type, data):
            if event_type == "completed":
                raise OSError("failure after updating result and inserting message")
            insert_event(db, task_id, event_type, data)

        with monkeypatch.context() as patch:
            patch.setattr(store, "_event", fail_report_transaction)
            with pytest.raises(OSError, match="inserting message"):
                await worker.research(store.claim("answer"))
        assert store.get_task(first_resume["id"])["stage"] == "publishing"
        assert store.get_task(first_resume["id"])["result"] is None
        worker.recover()
        assert store.get_task(first_resume["id"])["status"] == "interrupted"
        assert not any(message["role"] == "assistant" for message in store.get_conversation(
            task["conversation_id"], messages=True,
        )["messages"])
        tools.resume_checkpoint(first_resume["id"])
        second_resume = store.resume(first_resume["id"])
        await worker.research(store.claim("answer"))
        report_task = store.get_task(second_resume["id"])
        assert report_task["status"] == "succeeded"
        assert report_task["result"]["citations"][0]["evidence_id"] == model_id
        assert report_task["result"]["model_requests"] == 1 and report_task["result"]["tool_calls"] == 0
        assert calls == [first_url, pending_url]
        assert [item["id"] for item in store.attempts(first_resume["id"])] == [
            task["id"], first_resume["id"], second_resume["id"],
        ]
        store.finish(second_resume["id"], "failed")
        worker.recover()
        assert store.get_task(second_resume["id"]) == report_task
        assert sum(message["role"] == "assistant" for message in store.get_conversation(
            task["conversation_id"], messages=True,
        )["messages"]) == 1
        events, _ = store.events_after(second_resume["id"], 0)
        for event in events:
            validators["Stage2BRunEvent"].validate(event)
        assert len([event for event in events if event["type"] == "completed"]) == 1

        stale = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        with sqlite3.connect(web.db_path) as db:
            db.execute("UPDATE web_reads SET fetched_at=?", (stale,))
        with pytest.raises(TaskError, match="过期"):
            tools.resume_checkpoint(first_resume["id"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=reopened), base_url="http://testserver") as client:
            receipt = await client.post(f"/api/tasks/{first_resume['id']}/resume")
            assert receipt.status_code == 202 and receipt.json()["id"] == second_resume["id"]

    asyncio.run(scenario())


def test_resume_rejects_deleted_document_or_incompatible_checkpoint(library):
    app = create_stage1_app(library, serve_web=False, start_workers=False)
    store, tools = app.state.task_store, app.state.agent_tools
    kb = library.create_knowledge_base("Research")
    document, _ = library.register_upload(kb.id, "scope.txt", io.BytesIO(b"Document in the original scope"))
    library.ingest(document.id)
    task = enqueue_research(store, kb.id, "Research scope")
    store.claim("answer")
    store.bind_agent_scope(task["id"], [document.id])
    item = library.search(kb.id, "original scope").results[0]
    grant = document_citation(item, document, label="E1", text=item.text)
    store.research_work(
        task["id"], entries=[{"subquestion": "Scope", "evidence_ids": [item.evidence_id]}], evidence=[grant],
    )
    store.finish(task["id"], "cancelled")
    assert tools.resume_checkpoint(task["id"])["document_ids"] == [document.id]
    with store.connection(write=True) as db:
        db.execute("UPDATE research_checkpoints SET schema_version=999")
    with pytest.raises(TaskError, match="没有兼容"):
        tools.resume_checkpoint(task["id"])
    with store.connection(write=True) as db:
        db.execute("UPDATE research_checkpoints SET schema_version=1")
    library.ingest(document.id, reindex=True)
    assert library.get_evidence(item.evidence_id).evidence_id == item.evidence_id
    with pytest.raises(TaskError, match="不兼容"):
        tools.resume_checkpoint(task["id"])
    library.delete_document(document.id)
    with pytest.raises(TaskError, match="范围内的文档"):
        tools.resume_checkpoint(task["id"])
    fresh = store.retry(task["id"])
    assert fresh["resume_of"] is None
    assert "frozen_document_ids" not in store.task_payload(fresh["id"])
    assert store.research_work(fresh["id"])["notes"] == []


def test_checkpoint_delivery_requires_actual_successful_model_request():
    attempt = {"type": "model.started", "data": {"attempt": 1, "checkpoint_evidence_ids": ["saved", "forged"]}}
    assert received_evidence([], {"saved"}) == set()
    assert received_evidence([attempt], {"saved"}) == set()
    finished = {"type": "model.completed", "data": {"attempt": 1, "status": "ok"}}
    assert received_evidence([attempt, finished], {"saved"}) == {"saved"}


def test_legacy_tasks_migrate_and_keep_retry_available(tmp_path):
    store = TaskStore(tmp_path)
    task = enqueue_research(store, "test-library", "Old research")
    store.claim("answer")
    store.finish(task["id"], "interrupted")
    with store.connection(write=True) as db:
        db.execute("DROP TABLE research_checkpoints")
        db.execute("ALTER TABLE tasks DROP COLUMN resume_of")

    migrated = TaskStore(tmp_path)
    assert migrated.get_task(task["id"])["resume_of"] is None
    with pytest.raises(TaskError, match="没有兼容"):
        migrated.resume_checkpoint(task["id"])
    child = migrated.retry(task["id"])
    assert child["retry_of"] == task["id"]
    assert [item["id"] for item in migrated.attempts(child["id"])] == [task["id"], child["id"]]


def test_resume_reuses_scoped_dated_snapshot_without_new_search_or_fetch(library):
    async def scenario():
        saved_url, new_url = "https://example.com/saved", "https://example.com/new"
        requested = []

        async def provider(request):
            requested.append(request.url.path)
            if request.url.path.endswith("/search"):
                return httpx.Response(200, json={"results": [{
                    "title": "Published report", "url": saved_url, "snippet": "Metadata",
                    "date": "2026-11-18T00:00:00Z",
                }]})
            return httpx.Response(200, json={"title": "Published report", "content": "Battery lasted 12 hours."})

        web = WebResearch(library.data_dir, DeepSeekWebProvider("test-key", transport=httpx.MockTransport(provider)))
        app = create_stage1_app(library, serve_web=False, start_workers=False, web_research=web)
        store, tools = app.state.task_store, app.state.agent_tools
        kb = library.create_knowledge_base("Publication dates")
        conversation = store.create_conversation(kb.id)
        parent = store.enqueue_question(
            conversation["id"], f"Compare {saved_url} and {new_url}", [], request_key=None,
            options={
                "mode": "research", "allow_web": True, "web_domains": ["example.com"],
                "web_date_from": "2026-11-18", "web_date_to": "2026-11-18",
            },
        )
        running = store.claim("answer")
        store.bind_agent_scope(parent["id"], [])
        with tools.open_session(running, [], time.monotonic() + 30) as session:
            undated = await tools.execute(session, "fetch_web_source", {"url": saved_url})
            assert undated["error"]["code"] == "OUT_OF_SCOPE" and not requested
            await tools.execute(session, "search_web", {"query": "battery"})
            saved = await tools.execute(session, "fetch_web_source", {"url": saved_url})
            [evidence] = saved["evidence"]
        store.finish(parent["id"], "interrupted")
        checkpoint = tools.resume_checkpoint(parent["id"])
        child = store.resume(parent["id"])
        with tools.open_session(store.claim("answer"), [], time.monotonic() + 30) as session:
            assert session.task_id == child["id"]
            tools.restore_checkpoint(session, checkpoint["work"])
            restored = await tools.execute(session, "fetch_web_source", {"url": saved_url})
            assert restored["reused"] and restored["evidence"] == [evidence]
            unknown = await tools.execute(session, "fetch_web_source", {"url": new_url})
            assert unknown["error"]["code"] == "OUT_OF_SCOPE"
            assert session.fetch_urls == set()
        assert [path.rsplit("/", 1)[-1] for path in requested] == ["search", "fetch"]

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["research", "agent"])
def test_plain_retry_reuses_only_actively_authorized_fresh_lineage_snapshot(library, mode, validators):
    async def scenario():
        saved_url = "https://example.com/retry"
        requests = []

        async def provider(request):
            requests.append(request.url.path)
            if request.url.path.endswith("/search"):
                return httpx.Response(200, json={"results": [{
                    "title": "Archived report", "url": saved_url, "snippet": "Candidate only",
                }]})
            return httpx.Response(200, json={"title": "Report", "content": f"Web body {len(requests)}."})

        web = WebResearch(library.data_dir, DeepSeekWebProvider("test-key", transport=httpx.MockTransport(provider)))
        app = create_stage1_app(library, serve_web=False, start_workers=False, web_research=web)
        store, tools = app.state.task_store, app.state.agent_tools
        kb = library.create_knowledge_base("Retry isolation")

        def initial():
            conversation = store.create_conversation(kb.id)
            return store.enqueue_question(
                conversation["id"], f"Check {saved_url}", [], request_key=None,
                options={"mode": mode, "allow_web": True},
            )

        parent = initial()
        deadline = time.monotonic() + 30
        with tools.open_session(store.claim("answer"), [], deadline) as previous:
            store.bind_agent_scope(parent["id"], [])
            leads = await tools.execute(previous, "search_web", {"query": "report"})
            candidate = leads["candidates"][0]["candidate_id"]
            first = await tools.execute(previous, "fetch_web_source", {"candidate_id": candidate})
            [evidence] = first["evidence"]
            if mode == "research":
                await tools.execute(previous, "update_research_notes", {"entries": [{"subquestion": "Saved note"}]})
        store.finish(parent["id"], "interrupted")

        retry = store.retry(parent["id"])
        with tools.open_session(store.claim("answer"), [], deadline) as fresh:
            assert fresh.task_id == retry["id"] and not fresh.ledger
            if mode == "research":
                assert store.research_work(retry["id"])["notes"] == []
            guessed = await tools.execute(fresh, "read_source", {"source_id": evidence["evidence_id"]})
            assert guessed["error"]["code"] == "OUT_OF_SCOPE"
            prior_candidate = await tools.execute(fresh, "fetch_web_source", {"candidate_id": candidate})
            assert prior_candidate["error"]["code"] == "OUT_OF_SCOPE"
            reused = await tools.execute(fresh, "fetch_web_source", {"url": saved_url})
            assert reused["reused"] and fresh.calls == 3 and not fresh.fetch_urls
            validators["Stage2AToolObservation"].validate(reused)
            [granted] = reused["evidence"]
            assert granted["snapshot_id"] == evidence["snapshot_id"]
            assert granted["fetched_at"] == evidence["fetched_at"]
            assert granted["evidence_id"] != evidence["evidence_id"]
            assert web.get_evidence(granted["evidence_id"], task_id=retry["id"]).text == evidence["text"]
            reopened = await tools.execute(fresh, "read_source", {"source_id": granted["evidence_id"]})
            assert reopened["evidence"] == [granted]
            fresh_leads = await tools.execute(fresh, "search_web", {"query": "report"})
            fresh_candidate = fresh_leads["candidates"][0]["candidate_id"]
            repeat = await tools.execute(fresh, "fetch_web_source", {"candidate_id": fresh_candidate})
            assert repeat["reused"] and repeat["evidence"] == [granted]
        store.finish(retry["id"], "failed")
        assert [path.rsplit("/", 1)[-1] for path in requests] == ["search", "fetch", "search"]

        unrelated = initial()
        with tools.open_session(store.claim("answer"), [], deadline) as other:
            assert other.task_id == unrelated["id"]
            isolation = await tools.execute(other, "fetch_web_source", {"url": saved_url})
            assert not isolation.get("reused")
            assert isolation["evidence"][0]["snapshot_id"] != evidence["snapshot_id"]
        store.finish(unrelated["id"], "succeeded", result={"answer": "completed", "citations": []})

        if mode == "research":
            regenerated = store.retry(unrelated["id"], regenerate=True)
            with tools.open_session(store.claim("answer"), [], deadline) as new_version:
                live = await tools.execute(new_version, "fetch_web_source", {"url": saved_url})
                assert not live.get("reused")
            store.finish(regenerated["id"], "failed")

        stale = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        with sqlite3.connect(web.db_path) as db:
            db.execute("UPDATE web_reads SET fetched_at=? WHERE task_id IN (?, ?)", (stale, parent["id"], retry["id"]))
        before = len(requests)
        store.retry(retry["id"])
        with tools.open_session(store.claim("answer"), [], deadline) as later:
            refreshed = await tools.execute(later, "fetch_web_source", {"url": saved_url})
            assert not refreshed.get("reused")
            assert refreshed["evidence"][0]["snapshot_id"] != evidence["snapshot_id"]
        assert len(requests) == before + 1

    asyncio.run(scenario())
