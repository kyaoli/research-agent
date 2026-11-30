"""Authenticated HTTP access matrix, run on SQLite and on an isolated PostgreSQL schema."""

import asyncio
from contextlib import ExitStack
from io import BytesIO
from time import monotonic

import httpx
import numpy as np
import pymupdf
import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient, models

from apps.api.auth import COOKIE
from apps.api.stage1 import create_stage1_app
from apps.api.task_store import TaskStore
from research_core import DeepSeekWebProvider, Library, WebResearch, WebScope
from research_core.contracts import BoundingBox, Evidence, Locator
from research_core.documents import ParsedDocument


class IdenticalVectors:
    def embed_query(self, query):
        return np.array([1.0, 0.0], dtype=np.float32)

    def embed_passages(self, texts):
        return np.tile(self.embed_query(""), (len(texts), 1))


@pytest.fixture(params=["sqlite", "postgres"])
def tenant_app(request, tmp_path):
    library = Library(tmp_path, qdrant_url="http://unused.invalid", embedder=IdenticalVectors())
    vectors = QdrantClient(":memory:")
    vectors.create_collection(library._vectors.collection, vectors_config=models.VectorParams(
        size=2, distance=models.Distance.COSINE,
    ))
    library._vectors.client = vectors
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"title": "reference", "content": "web passage"}))
    web = WebResearch(tmp_path, DeepSeekWebProvider("fixture", transport=transport))
    kwargs = ({"env": {"RESEARCH_DATABASE_URL": request.getfixturevalue("postgres_dsn")}}
              if request.param == "postgres" else {"store": TaskStore(tmp_path)})
    app = create_stage1_app(library, serve_web=False, start_workers=False, web_research=web, **kwargs)
    try:
        yield app, library, web
    finally:
        vectors.close()


def register(client, name):
    credentials = {"username": name, "password": "password-for-tests"}
    response = client.post("/api/auth/register", json=credentials)
    assert response.status_code == 201, response.text
    assert response.json()["user"] == client.get("/api/auth/me").json()["user"]
    return credentials


def create(client, path, body):
    response = client.post(path, json=body)
    assert response.is_success, response.text
    return response.json()


def test_account_lifecycle(tenant_app):
    app, _, _ = tenant_app
    with TestClient(app) as client:
        assert client.get("/api/auth/me").status_code == 401
        credentials = register(client, "alice")
        first_token = client.cookies[COOKIE]
        me = client.get("/api/auth/me").json()
        assert me["user"]["is_demo"] is False
        assert client.post("/api/auth/register", json=credentials).status_code == 409
        assert client.post("/api/auth/logout", headers={"Origin": "http://external.invalid"}).status_code == 403
        assert client.post("/api/auth/logout").status_code == 204
        assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {first_token}"}).status_code == 401
        assert client.post("/api/auth/login", json={**credentials, "password": "incorrect"}).status_code == 401
        assert client.post("/api/auth/login", json=credentials).json() == me
        assert client.cookies[COOKIE] != first_token


def test_private_resource_matrix(tenant_app, monkeypatch):
    app, library, web = tenant_app
    store = app.state.task_store
    with ExitStack() as stack:
        alice, bob, anonymous = (stack.enter_context(TestClient(app)) for _ in range(3))
        register(alice, "alice")
        register(bob, "bob")
        kb = create(alice, "/api/knowledge-bases", {"name": "confidential"})["id"]
        bob_kb = create(bob, "/api/knowledge-bases", {"name": "other"})["id"]
        assert [row["id"] for row in bob.get("/api/knowledge-bases").json()["items"]] == [bob_kb]
        with pymupdf.open() as pdf:
            pdf.new_page().insert_text((40, 40), "private passage")
            content = pdf.tobytes()
        upload = {"data": {"knowledge_base_id": kb}, "files": {"file": ("private.pdf", content)}}
        uploaded = alice.post("/api/documents", **upload).json()
        doc_id = uploaded["document"]["id"]
        # Exercise real index publication, stored locators and PDF highlighting without downloading a parser model.
        evidence = Evidence(
            evidence_id="chunk", document_id=doc_id, source_id=doc_id, snapshot_id="snap", title="private",
            text="private passage", retrieval_text="private passage", locators=[
                Locator(page_number=1, coord_origin="TOPLEFT", bbox=BoundingBox(l=39, t=27, r=120, b=42)),
            ],
        )
        with monkeypatch.context() as parser:
            parser.setattr(library, "_parse_document", lambda *a, **kw: ParsedDocument([evidence], {"format": "pdf"}))
            library.ingest(doc_id)
        eid = library.search(kb, "private").results[0].evidence_id
        assert not library.search(bob_kb, "private").results
        cid = create(alice, "/api/conversations", {"knowledge_base_id": kb})["id"]
        bob_cid = create(bob, "/api/conversations", {"knowledge_base_id": bob_kb})["id"]
        payload = {"conversation_id": cid, "document_ids": [doc_id], "question": "private question", "mode": "research"}
        receipt_key = {"Idempotency-Key": "key1"}
        task = alice.post("/api/questions", json=payload, headers=receipt_key).json()["task_id"]
        url = "https://example.org/reference"
        result = asyncio.run(web.fetch(task, url=url, explicit_urls=[url], scope=WebScope()))
        web_eid = result.evidence[0].evidence_id
        report = {"completion": "complete", "markdown": "# Findings\nPrivate conclusion.", "citations": []}
        store.finish(task, "succeeded", result={"report": report, "answer": report["markdown"], "citations": []})

        base = f"/api/tasks/{task}"
        kb_query = {"params": {"knowledge_base_id": kb}}
        kb_url = f"/api/knowledge-bases/{kb}"
        assert alice.get(kb_url).json()["id"] == kb
        for method in ("PUT", "PATCH", "DELETE"):
            response = alice.request(method, kb_url)
            assert response.status_code == 405 and response.headers["Allow"] == "GET"
            assert alice.request(method, "/api/knowledge-bases/nonexistent").status_code == 404
        routes = [
            *((method, kb_url, {}) for method in ("GET", "PUT", "PATCH", "DELETE")),
            ("GET", "/api/documents", kb_query),
            ("POST", "/api/documents", upload),
            ("GET", f"/api/documents/{doc_id}/file", {}),
            ("HEAD", f"/api/documents/{doc_id}/file", {}),
            ("DELETE", f"/api/documents/{doc_id}", {}),
            ("POST", f"/api/documents/{doc_id}/reindex", {}),
            ("GET", f"/api/evidence/{eid}", {}),
            ("GET", f"/api/evidence/{eid}/highlight", {}),
            ("GET", f"/api/evidence/{web_eid}", {}),
            ("GET", "/api/conversations", kb_query),
            ("POST", "/api/conversations", {"json": {"knowledge_base_id": kb}}),
            ("GET", f"/api/conversations/{cid}", {}),
            ("POST", "/api/questions", {"json": payload}),
            ("POST", "/api/questions", {"json": {**payload, "conversation_id": bob_cid}}),
            ("GET", "/api/questions/receipt", {"params": {"conversation_id": cid}, "headers": receipt_key}),
            ("GET", "/api/tasks", kb_query),
            *(("GET", base + suffix, {}) for suffix in (
                "", "/trace", "/research", "/resume", "/events", "/history", "/usage",
                "/report-review", "/report.pdf", "/report.docx",
            )),
            *(("POST", base + suffix, {}) for suffix in ("/cancel", "/retry", "/resume", "/regenerate")),
        ]
        missing = bob.get("/api/tasks/nonexistent").json()
        for method, path, kwargs in routes:
            hidden = bob.request(method, path, **kwargs)
            assert hidden.status_code == 404, (method, path, hidden.text)
            if method != "HEAD":
                assert hidden.json() == missing
            assert anonymous.request(method, path, **kwargs).status_code == 401, (method, path)
        assert bob.get("/api/tasks").json()["items"] == []
        assert alice.get(f"/api/documents/{doc_id}/file").content == content
        preview = alice.get(f"/api/evidence/{eid}/highlight")
        assert preview.status_code == 200 and preview.headers["x-preview-status"] == "highlight"
        assert alice.get(f"/api/evidence/{web_eid}").json()["text"] == "web passage"
        assert "completed" in alice.get(base + "/events", headers={"Last-Event-ID": "1"}).text
        assert alice.get(base + "/report.pdf").content.startswith(b"%PDF")
        assert alice.get(base + "/report.docx").content.startswith(b"PK")
        assert alice.get("/api/questions/receipt", params={"conversation_id": cid}, headers=receipt_key).json()["task_id"] == task
        assert len(alice.get(base + "/history").json()["attempts"]) == 1
        for path in (f"/internal/tasks/{task}/model-permit", f"/internal/tasks/{task}/tools/search_documents"):
            assert alice.post(path, headers={"Authorization": f"Bearer {alice.cookies[COOKIE]}"}).status_code == 401



def test_two_tenant_hybrid_retrieval_through_agent_http(tenant_app):
    app, library, _ = tenant_app
    store = app.state.task_store
    owners = {}
    with ExitStack() as stack:
        for name in ("alice", "bob"):
            client = stack.enter_context(TestClient(app))
            register(client, name)
            kb_id = create(client, "/api/knowledge-bases", {"name": name})["id"]
            body = f"sharedtopic classified-{name}"
            upload = client.post("/api/documents", data={"knowledge_base_id": kb_id},
                                 files={"file": ("study.txt", body.encode())})
            doc_id = upload.json()["document"]["id"]
            library.ingest(doc_id)
            cid = create(client, "/api/conversations", {"knowledge_base_id": kb_id})["id"]
            task = create(client, "/api/questions", {
                "conversation_id": cid, "question": "What is sharedtopic?", "document_ids": [], "mode": "agent",
            })["task_id"]
            owners[task] = client, doc_id, body
        for _ in owners:
            claimed = store.claim("answer")
            task_id = claimed["id"]
            client, doc_id, body = owners[task_id]
            with app.state.agent_tools.open_session(claimed, [doc_id], monotonic() + 20) as grant:
                headers = {"Authorization": f"Bearer {grant.token}"}
                url = f"/internal/tasks/{task_id}/tools/search_documents"
                # First query matches both lexical and semantic indexes, second only semantic.
                for query in ("sharedtopic", "unrelated-vocabulary"):
                    out = client.post(url, headers=headers, json={"query": query}).json()
                    assert out["status"] == "ok" and out["degraded"] is False
                    assert [(e["document_id"], e["text"]) for e in out["evidence"]] == [(doc_id, body)]
                other = next(tid for tid in owners if tid != task_id)
                _, other_doc, _ = owners[other]
                denied = client.post(f"/internal/tasks/{task_id}/tools/read_source", headers=headers,
                                     json={"source_id": other_doc}).json()
                assert denied["evidence"] == [] and denied["status"] == "error"
                assert client.post(f"/internal/tasks/{other}/tools/search_documents", headers=headers,
                                   json={"query": "sharedtopic"}).status_code == 401


def test_demo_reads_shared_sources_but_owns_its_questions(tenant_app):
    app, library, _ = tenant_app
    with TestClient(app) as first, TestClient(app) as second:
        a = first.post("/api/auth/demo").json()["user"]
        b = second.post("/api/auth/demo").json()["user"]
        assert a["is_demo"] and b["is_demo"] and a["id"] != b["id"]
        bases = first.get("/api/knowledge-bases").json()["items"]
        assert len(bases) == 1 and bases[0]["visibility"] == "public_demo"
        kb = bases[0]["id"]
        doc, _ = library.register_upload(kb, "public.txt", BytesIO(b"shared source"))
        for client in (first, second):
            kb_url = f"/api/knowledge-bases/{kb}"
            assert client.get(kb_url).json() == bases[0]
            for method in ("PUT", "PATCH", "DELETE"):
                assert client.request(method, kb_url).status_code == 403
            assert client.get(f"/api/documents/{doc.id}/file").content == b"shared source"
            assert client.delete(f"/api/documents/{doc.id}").status_code == 403
            assert client.post(f"/api/documents/{doc.id}/reindex").status_code == 403
            new = client.post("/api/documents", data={"knowledge_base_id": kb}, files={"file": ("new.txt", b"new")})
            assert new.status_code == 403
        # An imported upload task can belong to a user whose old library is now publicly read-only.
        store = app.state.task_store
        historical = store.enqueue_ingest(kb, doc.id, reindex=False, owner_id=a["id"])["id"]
        assert first.post(f"/api/tasks/{historical}/cancel").status_code == 403
        store.finish(historical, "interrupted")
        assert first.post(f"/api/tasks/{historical}/retry").status_code == 403
        conversation = create(first, "/api/conversations", {"knowledge_base_id": kb})["id"]
        task = create(first, "/api/questions", {
            "conversation_id": conversation, "document_ids": [doc.id], "question": "personal question",
        })["task_id"]
        assert second.get("/api/conversations", params={"knowledge_base_id": kb}).json()["items"] == []
        assert second.get("/api/tasks", params={"knowledge_base_id": kb}).json()["items"] == []
        assert second.get(f"/api/conversations/{conversation}").status_code == 404
        assert second.get(f"/api/tasks/{task}/events").status_code == 404
        private = create(first, "/api/knowledge-bases", {"name": "My draft"})
        assert private["visibility"] == "private"
        assert second.get("/api/documents", params={"knowledge_base_id": private["id"]}).status_code == 404


def test_enqueue_failure_preserves_file_and_duplicate_retry(tenant_app, monkeypatch):
    import psycopg

    app, library, _ = tenant_app
    with TestClient(app) as client:
        register(client, "reader")
        kb = create(client, "/api/knowledge-bases", {"name": "private"})["id"]
        upload = {"data": {"knowledge_base_id": kb}, "files": {"file": ("record.txt", b"published once")}}

        def interrupted(*args, **kwargs):
            raise psycopg.OperationalError("lost connection")

        with monkeypatch.context() as failure:
            failure.setattr(app.state.task_store, "enqueue_ingest", interrupted)
            assert client.post("/api/documents", **upload).status_code == 503
        doc, = library.list_documents(kb)
        assert doc.status == "interrupted" and library.document_file(doc.id).read_bytes() == b"published once"
        result = client.post("/api/documents", **upload).json()
        assert result["duplicate"] and result["document"]["id"] == doc.id
        assert client.get(f"/api/tasks/{result['task_id']}").json()["status"] == "queued"


def test_main_requires_explicit_legacy_import(tmp_path, monkeypatch, capsys):
    from apps.api import stage1

    legacy = tmp_path / "application.sqlite"
    legacy.touch()
    monkeypatch.setenv("RESEARCH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RESEARCH_BIND_HOST", "100.64.0.1")
    monkeypatch.setattr(stage1, "tailscale_host", lambda: "100.64.0.1")
    assert stage1.main() == 1
    assert "migrate_application.py" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == [legacy]
