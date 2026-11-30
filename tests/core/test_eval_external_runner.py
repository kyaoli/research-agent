import json
from pathlib import Path

import httpx
import pytest


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import eval_external
    return eval_external


@pytest.fixture
def cases(tmp_path):
    source = tmp_path / "report.md"
    source.write_text("# Official report\n\nStudies found 18 entries.")
    file_case = {"id": "file-1", "track": "documents", "split": "diagnostic", "question": "How many entries were found?",
                 "documents": [str(source)], "web_urls": [], "web_domains": []}
    web_case = {"id": "web-2", "track": "web", "split": "diagnostic", "question": "What does the report cover?",
                "documents": [], "web_urls": ["https://source.example/guide"], "web_domains": ["source.example"]}
    manifest = tmp_path / "cases.json"
    manifest.write_text(json.dumps([file_case, web_case, {**web_case, "id": "held", "split": "holdout"}]))
    return manifest


def options(cases, tmp_path, *extra):
    return ["--base-url", "http://workbench.test", "--cases", str(cases), "--output", str(tmp_path / "runs"),
            "--run-label", "baseline", "--split", "diagnostic", "--service-revision", "deployed-commit", *extra]


class Workbench:
    """Model the HTTP routes and drop the first *response* after a paid task is accepted."""

    def __init__(self):
        self.requests = []
        self.libraries = {}
        self.documents = {}
        self.conversations = {}
        self.receipts = {}
        self.questions = {}
        self.lose_response = True
        self.failed_tasks = False
        self.posts = 0

    def __call__(self, req):
        path = req.url.path
        self.requests.append((req.method, path))
        params = req.url.params
        if path == "/api/knowledge-bases":
            if req.method == "GET":
                return httpx.Response(200, json={"items": list(self.libraries.values())})
            name = json.loads(req.content)["name"]
            kb_id = f"kb-{len(self.libraries)}"
            self.libraries[kb_id] = {"id": kb_id, "name": name}
            return httpx.Response(201, json=self.libraries[kb_id])
        if path == "/api/documents":
            if req.method == "GET":
                return httpx.Response(200, json={"items": self.documents.get(params["knowledge_base_id"], [])})
            assert b"name=\"file\"" in req.content and b"Studies found 18 entries" in req.content
            kb_id = next(k for k in self.libraries if k.encode() in req.content)
            doc = {"id": "doc-" + kb_id, "status": "ready"}
            self.documents[kb_id] = [doc]
            return httpx.Response(201, json={"document": doc, "task_id": None})
        if path == "/api/conversations":
            if req.method == "GET":
                return httpx.Response(200, json={"items": self.conversations.get(params["knowledge_base_id"], [])})
            kb_id = json.loads(req.content)["knowledge_base_id"]
            conv = {"id": "conv-" + kb_id}
            self.conversations[kb_id] = [conv]
            return httpx.Response(201, json=conv)
        if path == "/api/questions/receipt":
            key = (params["conversation_id"], req.headers["Idempotency-Key"])
            return httpx.Response(200, json=self.receipts[key]) if key in self.receipts else httpx.Response(404)
        if path == "/api/questions":
            self.posts += 1
            payload = json.loads(req.content)
            key = (payload["conversation_id"], req.headers["Idempotency-Key"])
            assert key not in self.receipts, "A recovered task was submitted again"
            task = "task-" + str(len(self.receipts))
            self.receipts[key] = {"task_id": task, "conversation_id": key[0]}
            self.questions[task] = payload
            if self.lose_response:
                self.lose_response = False
                raise httpx.ReadTimeout("lost accepted response", request=req)
            return httpx.Response(202, json=self.receipts[key])
        if path.startswith("/api/evidence/"):
            return httpx.Response(200, json=self.doc_citation())
        if path.startswith("/api/tasks/"):
            task = path.split("/")[3]
            payload = self.questions[task]
            labels = [self.doc_citation()] if payload["document_ids"] else []
            report = {"markdown": "Evidence [E1]" if labels else "Insufficient evidence", "citations": labels,
                      "completion": "complete" if labels else "partial"}
            if path.endswith("/usage"):
                return httpx.Response(200, json={"calls": [], "elapsed_ms": 100})
            if path.endswith("/trace"):
                events = [{"type": "tool.started", "data": {"call_id": "lookup", "name": "search_documents"}},
                          {"type": "tool.completed", "data": {"call_id": "lookup", "status": "ok",
                                                               "evidence_ids": [c["evidence_id"] for c in labels]}},
                          {"type": "model.started", "data": {}}]
                return httpx.Response(200, json={"items": events})
            if path.endswith("/research"):
                return httpx.Response(200, json={"notes": [], "report": report})
            if self.failed_tasks:
                return httpx.Response(200, json={"id": task, "status": "failed", "result": None,
                                                 "error": {"message": "Provider unavailable"}})
            return httpx.Response(200, json={"id": task, "status": "succeeded", "result": {"report": report, "citations": labels}})
        raise AssertionError(f"Unexpected request {req.method} {path}")

    @staticmethod
    def doc_citation():
        return {"evidence_id": "ev:a", "source_id": "doc-kb-0", "source_kind": "document",
                "snapshot_id": "sha256:abc", "label": "E1", "document_id": "doc-kb-0",
                "file_url": "/api/documents/doc-kb-0/file", "locators": [{"paragraph": 2}], "text": "18 entries"}


def test_preview_keeps_original_question_and_validates_before_any_upload(runner, cases, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runner.httpx, "Client", lambda **kwargs: pytest.fail("Preview must stay offline"))
    assert runner.main(options(cases, tmp_path)) == 0
    assert json.loads(capsys.readouterr().out)["selected_cases"] == ["file-1", "web-2"]
    assert not (tmp_path / "runs").exists()
    rows = json.loads(cases.read_bytes())
    rows[1]["question"] = "X" * 490
    cases.write_text(json.dumps(rows))
    with pytest.raises(SystemExit):
        runner.main(options(cases, tmp_path, "--execute"))
    assert "web-2" in capsys.readouterr().err
    assert not (tmp_path / "runs").exists()


def test_lost_paid_submission_is_collected_via_receipt_and_cases_remain_isolated(runner, cases, tmp_path, monkeypatch):
    api = Workbench()
    client_type = httpx.Client
    monkeypatch.setattr(runner.httpx, "Client", lambda **kwargs: client_type(transport=httpx.MockTransport(api), **kwargs))
    args = options(cases, tmp_path)
    directory = tmp_path / "runs/baseline/diagnostic"
    assert runner.main([*args, "--case", "file-1", "--execute"]) == 1
    before = len(api.requests)
    assert runner.main(args) == 0
    assert all(method == "GET" for method, _ in api.requests[before:])
    stored = json.loads((directory / "file-1.json").read_bytes())
    assert stored["task_id"] == "task-0" and stored["status"] == "succeeded"
    assert stored["report"]["markdown"] == stored["research_work"]["report"]["markdown"]
    [check] = stored["citation_checks"]
    assert check["endpoint_status"] == 200
    assert all(check[key] for key in ("in_scope", "delivered_to_model", "locator_matches", "excerpt_occurs_in_snapshot"))
    assert stored["case"]["question"] == stored["request"]["question"]
    assert not (directory / "web-2.json").exists()
    assert runner.main([*args, "--execute"]) == 0
    assert runner.main([*args, "--execute"]) == 0
    assert api.posts == 2 and len(api.libraries) == 2 and len(api.conversations) == 2
    web = json.loads((directory / "web-2.json").read_bytes())
    assert web["request"]["question"] == web["case"]["question"] + "\n\nSources:\nhttps://source.example/guide"
    assert web["request"]["document_ids"] == [] and web["request"]["web_domains"] == ["source.example"]
    assert stored["request"]["mode"] == web["request"]["mode"] == "research"
    assert stored["conversation_id"] != web["conversation_id"] and stored["idempotency_key"] != web["idempotency_key"]
    assert not (directory / "held.json").exists()
    meta = json.loads((directory / "run.json").read_bytes())
    assert meta["service_revision"] == "deployed-commit" and meta["runner_head"] and meta["dataset_sha256"]
    with pytest.raises(SystemExit):
        runner.main([*args, "--service-revision", "different", "--execute"])
    rows = json.loads(cases.read_bytes())
    rows[0]["question"] += " Changed."
    cases.write_text(json.dumps(rows))
    with pytest.raises(SystemExit):
        runner.main([*args, "--execute"])
    assert api.posts == 2


def test_failed_run_keeps_placeholder_separate_and_new_deployment_uses_fresh_context(runner, cases, tmp_path, monkeypatch):
    api = Workbench()
    api.lose_response = False
    api.failed_tasks = True
    client_type = httpx.Client
    monkeypatch.setattr(runner.httpx, "Client", lambda **kwargs: client_type(transport=httpx.MockTransport(api), **kwargs))
    args = options(cases, tmp_path, "--case", "web-2", "--execute")
    assert runner.main(args) == 0
    state = json.loads((tmp_path / "runs/baseline/diagnostic/web-2.json").read_bytes())
    assert state["status"] == "failed" and state["result"] is None and state["report"] is None
    assert state["research_work"]["report"]["completion"] == "partial" and state["error"]["message"]
    assert runner.main([*args, "--output", str(tmp_path / "separate"), "--service-revision", "new-deployment"]) == 0
    new_state = json.loads((tmp_path / "separate/baseline/diagnostic/web-2.json").read_bytes())
    assert new_state["conversation_id"] != state["conversation_id"]
    assert new_state["idempotency_key"] != state["idempotency_key"]
    assert api.posts == 2
