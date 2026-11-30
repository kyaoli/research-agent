import asyncio
import io
import json
import time

import httpx
import pytest

from apps.api.agent_tools import MAX_TOOL_CALLS
from apps.api.stage1 import create_stage1_app
from apps.api.task_store import TaskError, TaskStore
from apps.api.worker import TaskWorker, received_evidence
from research_core import DeepSeekWebProvider, Library, WebResearch
from research_core.research import REPORT_SECTIONS, RESEARCH_FETCH_URLS, RESEARCH_TOOLS


@pytest.fixture
def library(tmp_path, monkeypatch):
    library = Library(tmp_path, qdrant_url="http://unused.invalid")
    monkeypatch.setattr(library._vectors, "add", lambda *_: None)

    def offline(*_):
        raise OSError("No embedding service in this test")

    monkeypatch.setattr(library._embedder, "embed_query", offline)
    return library


def claim_agent(app, kb_id, question="Battery endurance?", *, allow_web=False):
    store = app.state.task_store
    convo = store.create_conversation(kb_id)
    task = store.enqueue_question(
        convo["id"], question, [], request_key=None, options={"mode": "agent", "allow_web": allow_web},
    )
    claimed = store.claim("answer")
    assert claimed["id"] == task["id"]
    return claimed


async def call(client, session, name, payload, *, token=None):
    response = await client.post(
        f"/internal/tasks/{session.task_id}/tools/{name}",
        json=payload, headers={"Authorization": f"Bearer {token or session.token}"},
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(("target", "options", "first"), [
    ("source_id", {"limit": 5}, 0),
    ("source_id", {"query": "eligibilitymarker", "limit": 1}, 1),
    ("source_id", {"query": "outsideronly", "limit": 1}, 12),
    ("evidence_id", {"query": "eligibilitymarker", "limit": 1}, 11),
    ("evidence_id", {"limit": 1}, 11),
    ("source_id", {"cursor": 3, "limit": 1}, 3),
    ("evidence_id", {"cursor": 3, "limit": 1}, 3),
])
def test_document_read_origin_and_focus(library, target, options, first):
    async def scenario():
        kb = library.create_knowledge_base("Source order")
        paragraphs = ["Opening conditions.", "The eligibilitymarker is in the original request.",
                      *(f"Supporting paragraph {n}." for n in range(2, 11)), "Later resolutionmarker."]
        doc, _ = library.register_upload(kb.id, "discussion.txt", io.BytesIO("\n\n".join(paragraphs).encode()))
        library.ingest(doc.id)
        other, _ = library.register_upload(kb.id, "other.txt", io.BytesIO(b"eligibilitymarker outsideronly"))
        library.ingest(other.id)
        app = create_stage1_app(library, serve_web=False, start_workers=False)
        tools = app.state.agent_tools
        task = claim_agent(app, kb.id)
        with tools.open_session(task, [doc.id], time.monotonic() + 20) as session:
            found = await tools.execute(session, "search_documents", {"query": "resolutionmarker", "limit": 1})
            hit = found["evidence"][0]
            assert hit["text"] == paragraphs[-1]
            result = await tools.execute(session, "read_source", {"source_id": hit[target], **options})
            assert [item["text"] for item in result["evidence"]] == paragraphs[first:first + options["limit"]]
            assert all(item["document_id"] == doc.id for item in result["evidence"])
            end = first + options["limit"]
            assert result["next_cursor"] == (end if end < len(paragraphs) else None)
            assert (await tools.execute(session, "read_source", {"source_id": other.id, "query": "eligibilitymarker"}))[
                "error"
            ]["code"] == "OUT_OF_SCOPE"

    asyncio.run(scenario())


def test_document_source_permission_remains_bound_to_an_active_generation(library):
    async def scenario():
        kb = library.create_knowledge_base("Reindexed document")
        doc, _ = library.register_upload(kb.id, "source.txt", io.BytesIO(b"Original paragraph."))
        library.ingest(doc.id)
        app = create_stage1_app(library, serve_web=False, start_workers=False)
        tools = app.state.agent_tools
        task = claim_agent(app, kb.id)
        with tools.open_session(task, [doc.id], time.monotonic() + 20) as session:
            found = await tools.execute(session, "search_documents", {"query": "original"})
            old = found["evidence"][0]
            library.ingest(doc.id, reindex=True)
            for key in ("source_id", "evidence_id"):
                expired = await tools.execute(session, "read_source", {"source_id": old[key], "query": "original"})
                assert expired["error"]["code"] == "NOT_FOUND"
            assert library.get_evidence(old["evidence_id"]).text == old["text"]
            refreshed = await tools.execute(session, "search_documents", {"query": "original"})
            current = refreshed["evidence"][0]
            assert current["evidence_id"] != old["evidence_id"]
            read = await tools.execute(session, "read_source", {"source_id": doc.id})
            assert [item["evidence_id"] for item in read["evidence"]] == [current["evidence_id"]]

    asyncio.run(scenario())


def test_web_source_starts_at_opening_and_keeps_observed_snapshot(library):
    async def scenario():
        url = "https://example.org/discussion"
        paragraphs = ["Opening conditions.", "One detail.", "Another detail.", "Final resolutionmarker."]

        async def provider(_request):
            return httpx.Response(200, json={"title": "Discussion", "content": "\n\n".join(paragraphs)})

        web = WebResearch(library.data_dir, DeepSeekWebProvider("test", transport=httpx.MockTransport(provider)))
        app = create_stage1_app(library, serve_web=False, start_workers=False, web_research=web)
        tools = app.state.agent_tools
        kb = library.create_knowledge_base("Web context")
        task = claim_agent(app, kb.id, question=url, allow_web=True)
        other = claim_agent(app, kb.id, question=url, allow_web=True)
        deadline = time.monotonic() + 20
        with tools.open_session(task, [], deadline) as session, tools.open_session(other, [], deadline) as stranger:
            fetched = await tools.execute(session, "fetch_web_source", {"url": url, "query": "resolutionmarker"})
            tail = fetched["evidence"][0]
            assert tail["text"] == paragraphs[-1]
            denied = await tools.execute(stranger, "read_source", {"source_id": tail["source_id"]})
            assert denied["error"]["code"] == "OUT_OF_SCOPE"
            opening = await tools.execute(session, "read_source", {"source_id": tail["source_id"], "limit": 1})
            assert opening["evidence"][0]["text"] == paragraphs[0]
            assert opening["next_cursor"] == 1

            paragraphs[0] = "Updated opening conditions."
            fresh = await tools.execute(session, "fetch_web_source", {"url": url})
            assert fresh["evidence"][0]["snapshot_id"] != tail["snapshot_id"]
            ambiguous = await tools.execute(session, "read_source", {"source_id": tail["source_id"]})
            assert ambiguous["error"]["code"] == "INVALID_ARGUMENT"
            old_tail = await tools.execute(session, "read_source", {"source_id": tail["evidence_id"], "limit": 1})
            assert old_tail["evidence"][0]["text"] == paragraphs[-1]
            old_start = await tools.execute(session, "read_source", {"source_id": tail["evidence_id"], "cursor": 0, "limit": 1})
            assert old_start["evidence"][0]["text"] == "Opening conditions."
            assert old_start["evidence"][0]["snapshot_id"] == tail["snapshot_id"]

    asyncio.run(scenario())


def test_tool_bridge_auth_scope_consent_and_hard_limit(library):
    async def scenario():
        local = library.create_knowledge_base("Local documents")
        first, _ = library.register_upload(local.id, "first.txt", io.BytesIO(b"Battery lasts 12 hours."))
        library.ingest(first.id)
        app = create_stage1_app(library, serve_web=False, start_workers=False)
        tools = app.state.agent_tools
        task = claim_agent(app, local.id)
        second, _ = library.register_upload(local.id, "new.txt", io.BytesIO(b"Battery lasts 20 hours."))
        library.ingest(second.id)
        with tools.open_session(task, [first.id], time.monotonic() + 20) as session:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                response = await client.post(
                    f"/internal/tasks/{task['id']}/tools/search_documents", json={"query": "battery"},
                )
                assert response.status_code == 401
                assert (await call(client, session, "search_web", {"query": "battery"}))["error"]["code"] == "TOOL_NOT_ALLOWED"
                assert (await call(client, session, "search_documents", {
                    "query": "battery", "document_ids": [second.id],
                }))["error"]["code"] == "OUT_OF_SCOPE"
                assert (await call(client, session, "read_source", {
                    "source_id": first.id,
                }))["error"]["code"] == "OUT_OF_SCOPE"

                scoped = await call(client, session, "search_documents", {"query": "battery"})
                assert [item["document_id"] for item in scoped["evidence"]] == [first.id]
                assert scoped["evidence"][0]["label"] == "E1"
                nearby = await call(client, session, "read_source", {"source_id": first.id})
                assert [item["label"] for item in nearby["evidence"]] == ["E1"]
                for _ in range(MAX_TOOL_CALLS - session.calls):
                    await call(client, session, "read_source", {"source_id": "other task"})
                assert (await call(client, session, "search_documents", {
                    "query": "battery",
                }))["error"]["code"] == "BUDGET_EXCEEDED"
                task_data = (await client.get(f"/api/tasks/{task['id']}")).json()
                assert task_data["mode"] == "agent" and not task_data["allow_web"]
                assert session.token not in json.dumps(task_data)

            stale = session.token
        assert tools.authorize(task["id"], f"Bearer {stale}") is None

    asyncio.run(scenario())


def test_research_notes_are_atomic_task_scoped_and_survive_cancellation(library, monkeypatch):
    async def scenario():
        kb = library.create_knowledge_base("Research")
        doc, _ = library.register_upload(kb.id, "facts.txt", io.BytesIO(b"Battery lasts 12 hours."))
        library.ingest(doc.id)
        app = create_stage1_app(library, serve_web=False, start_workers=False)
        store = app.state.task_store
        tools = app.state.agent_tools
        convo = store.create_conversation(kb.id)["id"]

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            async def new_task():
                response = await client.post("/api/questions", json={
                    "conversation_id": convo, "question": "How long does the battery last?",
                    "document_ids": [doc.id], "mode": "research",
                })
                assert response.status_code == 202
                task = store.claim("answer")
                assert task["id"] == response.json()["task_id"]
                return task

            task = await new_task()
            url = f"/api/tasks/{task['id']}/research"
            with tools.open_session(task, [doc.id], time.monotonic() + 20) as session:
                found = await call(client, session, "search_documents", {"query": "battery"})
                evidence_id = found["evidence"][0]["evidence_id"]
                payload = {"entries": [{"subquestion": "Endurance", "finding": "12 hours", "citations": ["E1"]}]}
                note = await call(client, session, "update_research_notes", payload)
                assert note["notebook"]["notes"][0]["evidence_ids"] == [evidence_id]
                assert note["notebook"]["notes"][0]["citations"] == ["E1"]
                oversized = await call(client, session, "update_research_notes", {"entries": [
                    {"subquestion": f"Long {index}", "finding": "研" * 1000, "gap": "究" * 600,
                     "conflict": "证" * 600, "citations": ["E1"]}
                    for index in range(6)
                ]})
                assert oversized["error"]["code"] == "INVALID_ARGUMENT"
                assert (await call(client, session, "read_research_notes", {}))["notebook"] == note["notebook"]
                bad = await call(client, session, "update_research_notes", {
                    "entries": [{"subquestion": "Endurance", "gap": "unpublished"}, {
                        "subquestion": "Wrong", "citations": ["E63"],
                    }],
                })
                assert bad["error"]["code"] == "INVALID_CITATION"

                with monkeypatch.context() as patch:
                    def unable_to_save(*args, **kwargs):
                        raise OSError("simulated write failure")
                    patch.setattr(store, "research_work", unable_to_save)
                    failed = await call(client, session, "update_research_notes", payload)
                    assert failed["error"]["code"] == "TOOL_UNAVAILABLE"

                assert (await client.get(url)).json()["version"] == 1
                assert (await client.post(f"/api/tasks/{task['id']}/cancel")).status_code == 200
                cancelled = await tools.execute(session, "update_research_notes", payload)
                assert cancelled["error"]["code"] == "CANCELLED"

            store.finish(task["id"], "cancelled")
            reopened = TaskStore(store.path.parent).research_work(task["id"])
            assert reopened["report"] is None
            assert reopened["notes"][0]["gap"] == ""
            assert reopened["evidence"][0]["evidence_id"] == evidence_id

            other = await new_task()
            with tools.open_session(other, [doc.id], time.monotonic() + 20) as session:
                assert (await call(client, session, "update_research_notes", payload))["error"]["code"] == "INVALID_CITATION"
                for _ in range(RESEARCH_TOOLS - session.calls):
                    read = await call(client, session, "read_research_notes", {})
                    assert read["notebook"]["notes"] == []
                assert (await call(client, session, "read_research_notes", {}))["error"]["code"] == "BUDGET_EXCEEDED"
            store.finish(other["id"], "interrupted")
            assert TaskStore(store.path.parent).research_work(other["id"])["report"]["completion"] == "partial"

    asyncio.run(scenario())


@pytest.mark.parametrize("error_code", ["INVALID_REPORT", "INVALID_CITATION"])
@pytest.mark.parametrize("explicit_documents", [False, True])
def test_worker_preserves_web_snapshot_and_notes_when_report_fails(library, monkeypatch, error_code, explicit_documents):
    async def scenario():
        url = "https://example.com/report"

        async def provider(_request):
            return httpx.Response(200, json={"title": "Original", "content": "Original snapshot: 12 hours."})

        web = WebResearch(library.data_dir, DeepSeekWebProvider("test-key", transport=httpx.MockTransport(provider)))
        app = create_stage1_app(library, host="testserver", serve_web=False, web_research=web)
        worker = app.state.task_worker
        kb = library.create_knowledge_base("Research library")
        doc, _ = library.register_upload(kb.id, "pending.txt", io.BytesIO(b"Not indexed yet."))

        async def child(task_id, _command, *, stdin, on_event, **_kwargs):
            model_input = json.loads(stdin)
            assert model_input["mode"] == "research"
            assert model_input["scope"]["explicit_documents"] is explicit_documents
            assert model_input["scope"]["document_count"] == 0
            tools = app.state.agent_tools
            session = tools.sessions[task_id]
            fetched = await tools.execute(session, "fetch_web_source", {"url": url})
            evidence = fetched["evidence"][0]
            saved = await tools.execute(session, "update_research_notes", {"entries": [{
                "subquestion": "Duration", "finding": "12 hours", "citations": [evidence["label"]],
            }]})
            assert saved["notebook"]["notes"][0]["evidence_ids"] == [evidence["evidence_id"]]
            await on_event({"type": "text.delta", "data": {"delta": "UNVERIFIED DRAFT"}})
            return 1, [{"type": "run.failed", "data": {"code": error_code}}]

        monkeypatch.setattr(worker, "run_child", child)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            conversation = (await client.post("/api/conversations", json={"knowledge_base_id": kb.id})).json()
            queued = await client.post("/api/questions", json={
                "conversation_id": conversation["id"], "question": f"Review {url}",
                "document_ids": [doc.id] if explicit_documents else [], "mode": "research", "allow_web": True,
            })
            task_url = f"/api/tasks/{queued.json()['task_id']}"
            async with asyncio.timeout(4):
                while (task := (await client.get(task_url)).json())["status"] not in {"failed", "succeeded"}:
                    await asyncio.sleep(0.02)
            assert task["status"] == "failed" and task["error"]["code"] == error_code

        reopened = create_stage1_app(library, serve_web=False, start_workers=False, web_research=web)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=reopened), base_url="http://testserver") as client:
            work = (await client.get(f"{task_url}/research")).json()
            assert work["report"]["completion"] == "partial" and not work["report"]["citations"]
            assert work["report"]["reason"] == task["error"]["message"]
            assert "Review" in work["report"]["markdown"] and "联网已获授权" in work["report"]["markdown"]
            evidence_id = work["notes"][0]["evidence_ids"][0]
            assert work["evidence"][0]["evidence_id"] == evidence_id
            original = await client.get(f"/api/evidence/{evidence_id}")
            assert original.status_code == 200 and "Original snapshot" in original.json()["text"]
            assert "UNVERIFIED DRAFT" not in work["report"]["markdown"]
            events, _ = reopened.state.task_store.events_after(task["id"], 0)
            assert not any(event["type"] == "text.delta" for event in events)

    asyncio.run(scenario())


def test_model_permits_are_authenticated_and_stop_at_cancel_deadline_and_budget(library):
    async def scenario():
        app = create_stage1_app(library, serve_web=False, start_workers=False)
        tools = app.state.agent_tools
        store = app.state.task_store
        kb = library.create_knowledge_base("Model permits")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            def claim(deadline):
                conversation = store.create_conversation(kb.id)
                store.enqueue_question(conversation["id"], "Example", [], request_key=None, options={"mode": "research"})
                return tools.open_session(store.claim("answer"), [], deadline)

            async def permit(session, token=None):
                return await client.post(f"/internal/tasks/{session.task_id}/model-permit", headers={
                    "Authorization": f"Bearer {token or session.token}",
                })

            with claim(time.monotonic() + 10) as session:
                assert (await permit(session, "wrong")).status_code == 401
                results = await asyncio.gather(*(permit(session) for _ in range(17)))
                assert sum(result.status_code == 200 and result.json() == {"ok": True} for result in results) == 16
                assert [result.json()["error"]["code"] for result in results if result.status_code != 200] == [
                    "BUDGET_EXCEEDED",
                ]
            with claim(time.monotonic() + 10) as session:
                assert (await permit(session)).json() == {"ok": True}
                assert (await client.post(f"/api/tasks/{session.task_id}/cancel")).status_code == 200
                assert (await permit(session)).json()["error"]["code"] == "CANCELLED"
            with claim(time.monotonic() - 1) as session:
                assert (await permit(session)).json()["error"]["code"] == "DEADLINE_EXCEEDED"

    asyncio.run(scenario())


def test_source_free_research_finishes_without_model_or_tools(library, monkeypatch, validators):
    async def scenario():
        app = create_stage1_app(library, serve_web=False, start_workers=False)
        worker = app.state.task_worker
        store = app.state.task_store
        kb = library.create_knowledge_base("Empty library")
        conversation = store.create_conversation(kb.id)
        goal = "Check a claim with no available sources"

        async def unexpected(*args, **kwargs):
            pytest.fail("Source-free research must not start the runner")

        monkeypatch.setattr(worker, "run_child", unexpected)
        queued = store.enqueue_question(conversation["id"], goal, [], request_key=None, options={"mode": "research"})
        task = store.claim("answer")
        assert task["id"] == queued["id"]
        await worker.research(task)
        task = store.get_task(task["id"])
        assert task["status"] == "succeeded"
        result = task["result"]
        assert result["model_requests"] == result["tool_calls"] == 0 and result["usage"] is None
        assert result["timings"]["generation_ms"] == 0 and result["timings"]["first_token_ms"] is None
        work = store.research_work(task["id"])
        validators["Stage2BResearchWork"].validate(work)
        assert work["goal"] == goal and work["scope"]["document_ids"] == [] and not work["scope"]["allow_web"]
        assert work["notes"] == work["evidence"] == []
        assert work["report"]["completion"] == "partial" and work["report"]["reason"] == "没有可查文档且未开启联网"
        assert store.get_conversation(conversation["id"], messages=True)["messages"][-1]["content"] == result["answer"]
        assert [event["type"] for event in store.trace(task["id"])] == ["completed"]

    asyncio.run(scenario())


def test_research_report_publishes_only_checked_references_and_marks_open_gaps():
    class CitationChecker:
        @staticmethod
        def check_citations(session, received, answer):
            assert session is None
            if "[E1]" in answer and "evidence:1" not in received:
                raise TaskError("INVALID_CITATION", "Not delivered")
            return [
                {"evidence_id": f"evidence:{number}", "label": f"E{number}"}
                for number in (1, 2) if f"[E{number}]" in answer
            ]

    notes = [
        {"subquestion": "First", "finding": "Supported", "gap": "", "conflict": "", "evidence_ids": ["evidence:1"]},
        {"subquestion": "Second", "finding": "Also supported", "gap": "", "conflict": "", "evidence_ids": ["evidence:1"]},
    ]
    body = "# Report\n" + "\n".join(f"## {section}\nText [E1]" for section in REPORT_SECTIONS)
    second = "- Second：Also supported [E1]"
    body = body.replace("主要发现\nText [E1]", f"主要发现\n- First：Supported [E1]\n{second}")

    def check(answer, received):
        return TaskWorker.checked_report(CitationChecker(), None, received, answer, "complete", {"notes": notes}, False)

    assert check(body, {"evidence:1"})["completion"] == "complete"
    assert check(body.replace(second, ""), {"evidence:1"})["completion"] == "partial"
    assert check(body.replace(second, "- Second：Also supported"), {"evidence:1"})["completion"] == "partial"
    moved = body.replace(second, "").replace("逐项分析\nText [E1]", f"逐项分析\n{second}\n{second}")
    assert check(moved, {"evidence:1"})["completion"] == "partial"
    assert check(body.replace(second, f"{second}\n{second}"), {"evidence:1"})["completion"] == "partial"
    mixed = body.replace(second, f"{second}[E2]").replace("引用来源\nText [E1]", "引用来源\nText [E1][E2]")
    notes[0]["evidence_ids"].append("evidence:2")
    assert check(mixed, {"evidence:1", "evidence:2"})["completion"] == "partial"
    notes[0]["conflict"] = "Unresolved disagreement"
    assert check(body, {"evidence:1"})["completion"] == "partial"
    notes[0]["conflict"] = ""
    assert not check(body, set())["citations"]
    assert not check(body.removesuffix("[E1]") + "[E2]", {"evidence:1"})["citations"]
    notes[0]["gap"] = "Missing independent confirmation"
    assert check(body, {"evidence:1"})["completion"] == "partial"
    assert check(body, {"evidence:1"})["citations"]
    empty = TaskWorker.checked_report(None, None, set(), "", "partial", {
        "goal": "Check the original figure", "scope": {"document_ids": [], "allow_web": False},
    }, True)
    assert "Check the original figure" in empty["markdown"]
    assert "没有可查文档且未开启联网" in empty["markdown"]


def test_research_fetch_budget_counts_canonical_urls_before_provider(library):
    async def scenario():
        kb = library.create_knowledge_base("Web budget")
        calls = []

        async def provider(request):
            calls.append(request)
            return httpx.Response(503)

        web = WebResearch(library.data_dir, DeepSeekWebProvider("test", transport=httpx.MockTransport(provider)))
        app = create_stage1_app(library, serve_web=False, start_workers=False)
        tools = app.state.agent_tools
        tools.web = web
        links = [f"https://example.com/{number}" for number in range(RESEARCH_FETCH_URLS + 1)]
        store = app.state.task_store
        convo = store.create_conversation(kb.id)
        store.enqueue_question(convo["id"], " ".join(links), [], request_key=None, options={
            "mode": "research", "allow_web": True,
        })
        task = store.claim("answer")
        with tools.open_session(task, [], time.monotonic() + 20) as session:
            assert (await tools.execute(session, "fetch_web_source", {"url": "https://example.com/other"}))[
                "error"
            ]["code"] == "OUT_OF_SCOPE"
            for link in links[:-1]:
                await tools.execute(session, "fetch_web_source", {"url": link})
            assert len(calls) == RESEARCH_FETCH_URLS
            await tools.execute(session, "fetch_web_source", {"url": links[0] + "#repeat"})
            assert len(calls) == RESEARCH_FETCH_URLS + 1
            blocked = await tools.execute(session, "fetch_web_source", {"url": links[-1]})
            assert blocked["error"]["code"] == "BUDGET_EXCEEDED"
            assert len(calls) == RESEARCH_FETCH_URLS + 1

    asyncio.run(scenario())


def test_web_candidates_do_not_grant_citations_and_snapshots_are_task_scoped(library, validators):
    async def scenario():
        fetched_content = "Archived public figure: 12 hours."
        async def provider(request: httpx.Request):
            body = json.loads(request.content)
            if request.url.path.endswith("/search"):
                assert body["need_content"] is False
                return httpx.Response(200, json={"results": [{
                    "title": "Public test report", "url": "https://example.com/report",
                    "snippet": "Snippet alone claims 99 hours.", "date": "2026-06-05T00:00:00Z",
                }]})
            assert body == {"url": "https://example.com/report"}
            return httpx.Response(200, json={"title": "Public test report", "content": fetched_content})

        web = WebResearch(library.data_dir, DeepSeekWebProvider("test-key", transport=httpx.MockTransport(provider)))
        app = create_stage1_app(library, serve_web=False, start_workers=False, web_research=web)
        tools = app.state.agent_tools
        kb = library.create_knowledge_base("Empty web research library")
        first = claim_agent(app, kb.id, allow_web=True)
        another = claim_agent(app, kb.id, allow_web=True)
        deadline = time.monotonic() + 20
        with tools.open_session(first, [], deadline) as a, tools.open_session(another, [], deadline) as b:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                decision = await call(client, a, "search_web", {"query": "battery"})
                validators["Stage2AToolObservation"].validate(decision)
                assert decision["evidence"] == [] and len(decision["candidates"]) == 1
                assert a.ledger == {}
                candidate = decision["candidates"][0]["candidate_id"]
                cross = await call(client, b, "fetch_web_source", {"candidate_id": candidate})
                assert cross["error"]["code"] == "OUT_OF_SCOPE"
                guess = await call(client, a, "fetch_web_source", {"url": "https://example.com/report"})
                assert guess["error"]["code"] == "OUT_OF_SCOPE"
                fetched = await call(client, a, "fetch_web_source", {"candidate_id": candidate})
                validators["Stage2AToolObservation"].validate(fetched)
                item = fetched["evidence"][0]
                assert item["label"] == "E1" and item["source_kind"] == "web"
                assert item["text"] == "Archived public figure: 12 hours."
                assert (await call(client, b, "read_source", {
                    "source_id": item["source_id"],
                }))["error"]["code"] == "OUT_OF_SCOPE"
                with pytest.raises(TaskError, match="有效引用"):
                    tools.check_citations(a, set(), "12 hours. [E1]")
                evidence_id = item["evidence_id"]
                prefix = [{"type": "tool.completed", "data": {"status": "ok", "evidence_ids": [evidence_id]}}]
                assert received_evidence(prefix) == set()
                delivered = received_evidence([*prefix, {"type": "model.started", "data": {"attempt": 2}}])
                assert tools.check_citations(a, delivered, "12 hours. [E1]")[0]["url"] == "https://example.com/report"

                fetched_content = "Updated public figure: 14 hours."
                latest = await call(client, a, "fetch_web_source", {"candidate_id": candidate})
                assert latest["evidence"][0]["snapshot_id"] != item["snapshot_id"]
                old = (await client.get(f"/api/evidence/{evidence_id}")).json()
                assert old["text"] == "Archived public figure: 12 hours."
                assert old["published_at"] is not None
                assert [loc["paragraph"] for loc in old["locators"]] == [1]

    asyncio.run(scenario())


def test_unverified_model_text_is_replaced_with_a_persisted_refusal(library, monkeypatch, validators):
    async def scenario():
        app = create_stage1_app(library, host="testserver", serve_web=False)
        worker = app.state.task_worker
        kb = library.create_knowledge_base("No indexed documents")

        async def child(_task_id, _command, *, stdin, on_event, **_kwargs):
            model_input = json.loads(stdin)
            assert model_input["scope"]["document_count"] == 0
            assert "explicit_documents" not in model_input["scope"]
            assert model_input["allow_web"] is False
            handle = {"model": "deepseek-flash", "attempt": 1}
            draft = "The new model allows 500 candidates. [E1]"
            events = [
                {"type": "model.started", "data": handle},
                {"type": "text.delta", "data": {"delta": draft}},
                {"type": "model.completed", "data": {
                    **handle, "status": "ok", "http_status": 200, "stop_reason": "stop", "usage": None,
                    "error_code": None, "elapsed_ms": 15,
                }},
            ]
            for event in events:
                await on_event(event)
            return 0, [*events, {"type": "run.completed", "data": {
                "answer": draft, "evidence_ids": [], "model_attempts": 1,
            }}]

        monkeypatch.setattr(worker, "run_child", child)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver",
        ) as client:
            conv = (await client.post("/api/conversations", json={"knowledge_base_id": kb.id})).json()
            response = await client.post("/api/questions", json={
                "conversation_id": conv["id"], "question": "Find the current candidate limit.",
                "document_ids": [], "mode": "agent",
            })
            assert response.status_code == 202
            task_id = response.json()["task_id"]
            async with asyncio.timeout(4):
                while True:
                    task = (await client.get(f"/api/tasks/{task_id}")).json()
                    if task["status"] not in {"queued", "running"}:
                        break
                    await asyncio.sleep(0.02)
            assert task["status"] == "succeeded" and task["result"]["refused"]
            assert task["result"]["citations"] == [] and "联网未开启" in task["result"]["answer"]
            validators["Stage2AAnswerResult"].validate(task["result"])
            events = (await client.get(f"/api/tasks/{task_id}/trace")).json()["items"]
            assert [value["type"] for value in events] == ["model.started", "model.completed", "completed"]
            for event in events:
                validators["Stage2ARunEvent"].validate(event)
            stream = (await client.get(f"/api/tasks/{task_id}/events")).text
            assert "500 candidates" not in stream
            history = (await client.get(f"/api/conversations/{conv['id']}")).json()["messages"]
            assert history[-1]["content"] == task["result"]["answer"]

    asyncio.run(scenario())


def test_cancelling_a_running_task_aborts_the_web_provider(library):
    async def scenario():
        entered, stopped = asyncio.Event(), asyncio.Event()

        async def provider(_request: httpx.Request):
            entered.set()
            try:
                await asyncio.sleep(10)
            finally:
                stopped.set()

        web = WebResearch(library.data_dir, DeepSeekWebProvider("test-key", transport=httpx.MockTransport(provider)))
        app = create_stage1_app(library, serve_web=False, start_workers=False, web_research=web)
        tools = app.state.agent_tools
        kb = library.create_knowledge_base("Cancelled web task")
        task = claim_agent(app, kb.id, allow_web=True)
        with tools.open_session(task, [], time.monotonic() + 20) as session:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                searching = asyncio.create_task(call(client, session, "search_web", {"query": "battery"}))
                await asyncio.wait_for(entered.wait(), 3)
                cancel = await client.post(f"/api/tasks/{task['id']}/cancel")
                assert cancel.json()["stage"] == "cancel_requested"
                outcome = await asyncio.wait_for(searching, 3)
                assert outcome["error"]["code"] == "CANCELLED"
                assert stopped.is_set() and session.ledger == {}

    asyncio.run(scenario())
