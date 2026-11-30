import asyncio
import io
import json
import os
import sys

import httpx
import pytest

from apps.api.stage1 import ROOT, UPLOAD_BODY_LIMIT, create_stage1_app
from research_core import Library


async def submit(client, path, payload):
    response = await client.post(path, json=payload)
    assert response.is_success, response.text
    return response.json()


async def upload(client, kb_id, content, name="电池试验.md"):
    response = await client.post(
        "/api/documents", data={"knowledge_base_id": kb_id}, files={"file": (name, content)},
    )
    assert response.is_success, response.text
    return response.json()


def connect(app, base_url="http://testserver"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)


def test_long_research_question_preserves_its_last_condition(library, validators):
    async def scenario():
        app = create_stage1_app(library, serve_web=False, start_workers=False)
        async with connect(app) as client:
            kb = await submit(client, "/api/knowledge-bases", {"name": "Long question"})
            conv = await submit(client, "/api/conversations", {"knowledge_base_id": kb["id"]})
            question = "🔎" * 3985 + "Only on failure"
            assert len(question) == 4000
            payload = {"question": question, "mode": "research", "allow_web": True,
                       "conversation_id": conv["id"], "document_ids": []}
            validators["Stage2BQuestionInput"].validate(payload)
            task = await submit(client, "/api/questions", payload)
            work = (await client.get(f"/api/tasks/{task['task_id']}/research")).json()
            assert work["goal"] == question
            validators["Stage2BResearchWork"].validate(work)
            for mode, text in (("research", question + "!"), ("agent", "x" * 501), ("rag", "x" * 501)):
                invalid = await client.post("/api/questions", json={**payload, "question": text, "mode": mode,
                                                                    "allow_web": mode != "rag"})
                assert invalid.status_code == 422
    asyncio.run(scenario())


@pytest.fixture
def library(tmp_path, monkeypatch):
    library = Library(tmp_path, qdrant_url="http://unused.invalid")
    monkeypatch.setattr(library._vectors, "add", lambda *_: None)
    monkeypatch.setattr(library, "cleanup_vectors", lambda: 0)

    def vector_unavailable(*_):
        raise OSError("test Qdrant unavailable")

    monkeypatch.setattr(library._vectors, "search", vector_unavailable)
    # Retain the real lexical index and degrade before loading model files.
    monkeypatch.setattr(library._embedder, "embed_query", vector_unavailable)
    return library


def test_same_origin_scope_duplicate_and_reopen(library):
    async def scenario():
        app = create_stage1_app(library, host="100.64.1.2:18111", serve_web=False, start_workers=False)
        async with connect(app, "http://100.64.1.2:18111") as client:
            outsider = await client.post(
                "/api/knowledge-bases", json={"name": "外站写入"},
                headers={"Origin": "https://external.invalid"},
            )
            assert outsider.status_code == 403 and outsider.json()["error"]["code"] == "ORIGIN_REJECTED"
            assert (await client.get("/health", headers={"Host": "external.invalid"})).status_code == 403
            local = await client.post(
                "/api/knowledge-bases", json={"name": "试验"},
                headers={"Origin": "http://100.64.1.2:18111"},
            )
            assert local.status_code == 201
            kb = local.json()
            other = await submit(client, "/api/knowledge-bases", {"name": "另一个资料库"})
            document = await upload(client, kb["id"], b"battery 12 hours", r"..\test.md")
            repeated = await upload(client, kb["id"], b"battery 12 hours")
            assert repeated["duplicate"] and repeated["task_id"] == document["task_id"]
            assert repeated["document"]["id"] == document["document"]["id"]
            foreign = await upload(client, other["id"], b"battery 8 hours")
            conversation = await submit(client, "/api/conversations", {"knowledge_base_id": kb["id"]})
            question = {"conversation_id": conversation["id"], "question": "电池续航多久？", "document_ids": []}
            blocked = await client.post(
                "/api/questions", json={**question, "document_ids": [foreign["document"]["id"]]},
            )
            assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "OUT_OF_SCOPE"
            results = await asyncio.gather(*(
                client.post("/api/questions", json=question, headers={"Idempotency-Key": "same-click"})
                for _ in range(2)
            ))
            assert all(result.status_code == 202 for result in results)
            first, second = (result.json() for result in results)
            assert first == second
            changed = await client.post(
                "/api/questions", json={**question, "question": "其他问题"},
                headers={"Idempotency-Key": "same-click"},
            )
            assert changed.status_code == 409

            raw = await client.get(f"/api/documents/{document['document']['id']}/file")
            assert raw.text == "battery 12 hours"
            assert raw.headers["content-type"].startswith("text/plain")
            assert raw.headers["x-content-type-options"] == "nosniff"
            assert "test.md" in raw.headers["content-disposition"]
            removed = await client.delete(f"/api/documents/{document['document']['id']}")
            assert removed.json() == {"status": "deleted"}
            assert (await client.get(f"/api/documents/{document['document']['id']}/file")).status_code == 404

        reopened = create_stage1_app(library, serve_web=False, start_workers=False)
        async with connect(reopened) as client:
            history = (await client.get(f"/api/conversations/{conversation['id']}")).json()
            assert [message["content"] for message in history["messages"]] == [question["question"]]
            assert history["messages"][0]["task_id"] == first["task_id"]
            tasks = (await client.get(f"/api/tasks?knowledge_base_id={kb['id']}")).json()["items"]
            assert {task["id"] for task in tasks} == {first["task_id"], document["task_id"]}

    asyncio.run(scenario())


def test_size_limit_before_form_and_queued_cancellation(library):
    async def scenario():
        app = create_stage1_app(library, serve_web=False, start_workers=False)
        async with connect(app) as client:
            refused = await client.post("/api/documents", headers={"Content-Length": str(UPLOAD_BODY_LIMIT + 1)})
            assert refused.status_code == 413
            async def oversized_form():
                yield (
                    b"--x\r\nContent-Disposition: form-data; name=\"file\"; filename=\"test.txt\"\r\n"
                    b"Content-Type: text/plain\r\n\r\n"
                )
                for _ in range(21):
                    yield b"x" * (1024 * 1024)
                yield b"\r\n--x--\r\n"

            response = await client.post(
                "/api/documents", content=oversized_form(),
                headers={"Content-Type": "multipart/form-data; boundary=x"},
            )
            assert response.status_code == 413
            kb = await submit(client, "/api/knowledge-bases", {"name": "待处理"})
            doc = await upload(client, kb["id"], b"battery evidence")
            task_id = doc["task_id"]
            cancelled = await submit(client, f"/api/tasks/{task_id}/cancel", None)
            assert cancelled["status"] == "cancelled"
            assert library.get_document(doc["document"]["id"]).status == "cancelled"
            assert library.search(kb["id"], "battery evidence").results == []
            new = await submit(client, f"/api/tasks/{task_id}/retry", None)
            assert new["retry_of"] == task_id and new["id"] != task_id
            assert (await submit(client, f"/api/tasks/{task_id}/retry", None))["id"] == new["id"]

    asyncio.run(scenario())


async def wait_task(client, task_id):
    async with asyncio.timeout(10):
        while True:
            task = (await client.get(f"/api/tasks/{task_id}")).json()
            if task["status"] not in {"queued", "running"}:
                return task
            await asyncio.sleep(0.025)


def test_final_answer_refs_scope_and_committed_sse(library, monkeypatch, validators):
    async def scenario():
        kb = library.create_knowledge_base("Battery results")
        doc, _ = library.register_upload(kb.id, "trial.md", io.BytesIO(b"Battery lasted 12 hours."))
        library.ingest(doc.id)

        app = create_stage1_app(library, serve_web=False)
        worker = app.state.task_worker
        calls = []
        streaming = asyncio.Event()
        resume = asyncio.Event()
        deleting = asyncio.Event()
        deleted = asyncio.Event()

        async def fake_child(task_id, command, *, timeout, stdin, on_event=None):
            request = json.loads(stdin)
            validators["Stage1QuestionInput"].validate(request)
            assert request["evidence"] == [{"label": "E1", "text": "Battery lasted 12 hours."}]
            assert "Battery lasted 12 hours." not in command
            calls.append(request)
            answer = "Battery lasted 99 hours. [E3]" if len(calls) == 2 else "Battery lasted 12 hours. [E1]"
            await on_event({"type": "model.started", "data": {"model": "gpt-6-luna", "attempt": 1}})
            await on_event({"type": "text.delta", "data": {"delta": answer}})
            if len(calls) == 1:
                streaming.set()
                await resume.wait()
            if len(calls) == 3:
                deleting.set()
                await deleted.wait()
            usage = {
                "total_tokens": 20, "input_tokens": 15, "output_tokens": 5,
                "cache_read_tokens": None, "cache_write_tokens": None,
            }
            model = {"type": "model.completed", "data": {
                "model": "gpt-6-luna", "usage": usage, "attempt": 1, "status": "ok",
                "http_status": 200, "stop_reason": "stop", "error_code": None,
            }}
            await on_event(model)
            return 0, [model, {"type": "run.completed", "data": {"answer": answer, "model_attempts": 1}}]

        monkeypatch.setattr(worker, "run_child", fake_child)
        async with app.router.lifespan_context(app), connect(app) as client:
            conv = await submit(client, "/api/conversations", {"knowledge_base_id": kb.id})
            body = {"conversation_id": conv["id"], "question": "How long did the battery last?", "document_ids": [doc.id]}
            first = await submit(client, "/api/questions", body)
            await asyncio.wait_for(streaming.wait(), 5)
            draft_history = (await client.get(f"/api/conversations/{conv['id']}")).json()
            assert [msg["role"] for msg in draft_history["messages"]] == ["user"]
            resume.set()

            first_id = first["task_id"]
            result = await wait_task(client, first_id)
            assert result["status"] == "succeeded" and result["result"]["degraded"] is True
            validators["Stage1AnswerResult"].validate(result["result"])
            assert result["result"]["usage"]["total_tokens"] == 20
            assert result["result"]["timings"]["first_token_ms"] is not None
            citations = result["result"]["citations"]
            assert len(citations) == 1 and citations[0]["label"] == "E1"
            evidence = (await client.get(f"/api/evidence/{citations[0]['evidence_id']}")).json()
            assert evidence["text"] == citations[0]["text"]
            assert evidence["file_url"] == citations[0]["file_url"]
            stream = await client.get(f"/api/tasks/{first_id}/events", headers={"Last-Event-ID": "2"})
            events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
            assert events[0]["seq"] == 3 and events[-1]["type"] == "completed"
            assert any(event["type"] == "text.delta" for event in events)
            assert [event["type"] for event in events if event["type"].startswith("model.")] == [
                "model.started", "model.completed",
            ]
            assert [event["seq"] for event in events] == list(range(3, events[-1]["seq"] + 1))
            for event in events:
                validators["Stage1RunEvent"].validate(event)

            invalid = await submit(client, "/api/questions", body)
            bad_task = await wait_task(client, invalid["task_id"])
            assert bad_task["status"] == "failed" and bad_task["error"]["code"] == "INVALID_CITATION"
            history = (await client.get(f"/api/conversations/{conv['id']}")).json()
            assert [msg["role"] for msg in history["messages"]] == ["user", "assistant", "user"]
            assert len(calls) == 2

            interrupted_source = await submit(client, "/api/questions", body)
            await asyncio.wait_for(deleting.wait(), 5)
            await client.delete(f"/api/documents/{doc.id}")
            deleted.set()
            source_failure = await wait_task(client, interrupted_source["task_id"])
            assert source_failure["error"]["code"] == "SOURCE_UNAVAILABLE"
            assert (await client.get(f"/api/evidence/{citations[0]['evidence_id']}")).status_code == 404
            refused = await submit(client, "/api/questions", {**body, "document_ids": []})
            task = await wait_task(client, refused["task_id"])
            assert task["result"]["refused"] and task["result"]["usage"] is None
            assert task["result"]["citations"] == [] and len(calls) == 3
            assert task["result"]["timings"]["first_token_ms"] is None
            validators["Stage1AnswerResult"].validate(task["result"])

    asyncio.run(scenario())


def test_recovery_reconciles_publication_and_never_automatically_sends_questions(library):
    async def scenario():
        kb = library.create_knowledge_base("Recovery")
        published, _ = library.register_upload(kb.id, "ready.txt", io.BytesIO(b"published evidence"))
        queued_doc, _ = library.register_upload(kb.id, "queued.txt", io.BytesIO(b"waiting for first ingest"))
        before = create_stage1_app(library, serve_web=False, start_workers=False)
        store = before.state.task_store
        ingest = store.enqueue_ingest(kb.id, published.id, reindex=False)
        assert store.claim("ingest")["id"] == ingest["id"]
        library.ingest(published.id, attempt_id=ingest["id"])
        conversation = store.create_conversation(kb.id)
        active = store.enqueue_question(conversation["id"], "active", [], request_key=None)
        assert store.claim("answer")["id"] == active["id"]
        queued = store.enqueue_question(conversation["id"], "queued", [], request_key=None)
        awaiting = store.enqueue_ingest(kb.id, queued_doc.id, reindex=False)

        after = create_stage1_app(library, serve_web=False)
        async with after.router.lifespan_context(after), connect(after) as client:
            statuses = {task["id"]: task["status"] for task in (await client.get("/api/tasks")).json()["items"]}
            assert statuses[ingest["id"]] == "succeeded"
            assert [statuses[task["id"]] for task in (active, queued, awaiting)] == ["interrupted"] * 3
            assert library.get_document(queued_doc.id).status == "interrupted"
            history = (await client.get(f"/api/conversations/{conversation['id']}")).json()
            assert [message["role"] for message in history["messages"]] == ["user", "user"]

    asyncio.run(scenario())


def test_cancellation_terminates_running_child(library, tmp_path, monkeypatch):
    async def scenario():
        kb = library.create_knowledge_base("Cancel")
        app = create_stage1_app(library, root=ROOT, serve_web=False)
        pid_file = tmp_path / "pid"
        worker = app.state.task_worker
        real_child = worker.run_child

        async def slow_ingest(task_id, command, **kwargs):
            return await real_child(
                task_id, [sys.executable, "-c",
                          "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)",
                          str(pid_file)],
                **kwargs,
            )

        monkeypatch.setattr(worker, "run_child", slow_ingest)
        async with app.router.lifespan_context(app), connect(app) as client:
            uploaded = await upload(client, kb.id, b"wait for cancelled ingest")
            task_id = uploaded["task_id"]
            async with asyncio.timeout(5):
                while not pid_file.is_file() or not pid_file.stat().st_size:
                    await asyncio.sleep(0.025)
            request = await submit(client, f"/api/tasks/{task_id}/cancel", None)
            assert request["stage"] == "cancel_requested"
            final = await wait_task(client, task_id)
            assert final["status"] == "cancelled" and final["error"]["code"] == "CANCELLED"
            assert library.get_document(uploaded["document"]["id"]).status == "cancelled"
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid_file.read_text()), 0)

    asyncio.run(scenario())


def test_old_ingest_retry_accepts_ready_index_without_reindex(library, monkeypatch):
    async def scenario():
        kb = library.create_knowledge_base("Restored document")
        document, _ = library.register_upload(kb.id, "restored.md", io.BytesIO(b"reusable evidence"))
        app = create_stage1_app(library, serve_web=False)
        store = app.state.task_store
        worker = app.state.task_worker
        original = store.enqueue_ingest(kb.id, document.id, reindex=False)
        store.finish(original["id"], "failed", error={"code": "INGEST_FAILED", "message": "First attempt failed."})
        library.ingest(document.id, attempt_id="independent-recovery")

        async def simulate_child(task_id, _command, **_kwargs):
            await asyncio.to_thread(library.ingest, document.id, attempt_id=task_id)
            assert not library.ingest_published(document.id, task_id)
            return 0, []

        monkeypatch.setattr(worker, "run_child", simulate_child)
        async with app.router.lifespan_context(app), connect(app) as client:
            retry = await submit(client, f"/api/tasks/{original['id']}/retry", None)
            task = await wait_task(client, retry["id"])
            assert task["status"] == "succeeded"
            assert task["result"]["status"] == "ready"

    asyncio.run(scenario())
