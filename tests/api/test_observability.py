"""Exercise each public scrape boundary and observe the series emitted by real routes."""

import asyncio
import io
import json
import logging
from contextlib import closing
from uuid import UUID, uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from apps.api.event_notifications import EventNotifications
from apps.api.stage1 import create_stage1_app
from apps.api.task_store import TaskStore
from apps.mcp.server import create_http_app
from apps.mcp.service import ResearchService
from research_core import Library, observability


@pytest.fixture
def audit(monkeypatch):
    lines = io.StringIO()
    monkeypatch.setattr(logging.getLogger("research.audit"), "handlers", [logging.StreamHandler(lines)])
    return lines


def counts(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    return {
        (s.labels["route"], s.labels["method"], s.labels["status"]): s.value
        for family in text_string_to_metric_families(response.text)
        for s in family.samples if s.name == "research_http_requests_total"
    }


@pytest.mark.parametrize("worker_only", [True, False])
def test_scrape_has_workbench_boundary_and_private_paths_never_become_labels(tmp_path, worker_only, audit):
    authority = "testserver"
    assets = tmp_path / "dist" / "assets"
    assets.mkdir(parents=True)
    (assets / "private-file-name.js").write_text("ok")
    app = create_stage1_app(Library(tmp_path, qdrant_url="http://unused.invalid"), store=TaskStore(tmp_path),
                            start_workers=False, worker_only=worker_only, host=authority, root=tmp_path,
                            env={"RESEARCH_WEB_DIST": "dist"})

    @app.get("/fail/{identifier}")
    def fail(identifier: str):
        raise ValueError(f"sensitive-body-{identifier}")

    with TestClient(app, raise_server_exceptions=False) as client:
        before = counts(client.get("/metrics"))
        trace = str(uuid4())
        invalid = "sensitive-session-id"
        signals = {"X-Request-ID": invalid, "Authorization": "Bearer private-fixture-token",
                   "Cookie": "research_session=secret-fixture-cookie"}
        assert client.get("/health", headers={"X-Request-ID": trace}).headers["x-request-id"] == trace
        repeated = client.get("/health", headers=[("X-Request-ID", trace), ("X-Request-ID", trace)])
        assert UUID(repeated.headers["x-request-id"]) != UUID(trace)
        assert client.get("/health", headers={"X-Request-ID": trace}).headers["x-request-id"] == trace
        if not worker_only:
            assert client.get("/assets/private-file-name.js").status_code == 200
        uuid_credential = uuid4().hex
        protected = client.get("/health", headers={"X-Request-ID": uuid_credential,
                                                   "Authorization": f"Bearer {uuid_credential}"})
        assert protected.headers["x-request-id"] != uuid_credential
        for response, code in (
            (client.get("/metrics", headers={"Host": "untrusted.invalid", **signals}), 403),
            (client.get("/fail/secret-path", headers=signals), 500),
            (client.request("UNTRUSTED-METHOD", "/secret-path?q=secret-query", headers=signals), 404),
            (client.post("/metrics", headers={"Origin": "https://foreign.invalid", **signals}), 403),
        ):
            assert response.status_code == code
            UUID(response.headers["x-request-id"])
        samples = client.get("/metrics")
        after = counts(samples)
        for key in (("/fail/{identifier}", "GET", "500"), ("unmatched", "OTHER", "404"),
                    ("unmatched", "GET", "403")):
            assert after[key] == before.get(key, 0) + 1
        if worker_only:
            assert client.get("/api/knowledge-bases").status_code == 404
        else:
            key = ("/assets/{path:path}", "GET", "200")
            assert after[key] == before.get(key, 0) + 1
    logs = [json.loads(line) for line in audit.getvalue().splitlines()]
    assert any(row.get("request_id") == trace for row in logs)
    values = audit.getvalue() + samples.text
    assert all(value not in values for value in (
        invalid, "sensitive-body", "secret-path", "secret-query", "UNTRUSTED-METHOD",
        "private-fixture-token", "secret-fixture-cookie", "private-file-name", uuid_credential,
    ))
    for family in text_string_to_metric_families(samples.text):
        if family.name.startswith("research_"):
            for sample in family.samples:
                assert set(sample.labels) <= {"route", "method", "status", "lane", "mode", "backend", "group",
                                              "outcome", "cache", "event", "reason", "state", "kind", "le"}


def test_mcp_scrape_requires_authority_origin_and_bearer(tmp_path):
    token = uuid4().hex
    app = create_http_app(ResearchService(Library(tmp_path, qdrant_url="http://unused.invalid"), {}, owner_id="demo"),
                          host="127.0.0.1", port=12345, token=token)
    with TestClient(app, base_url="http://127.0.0.1:12345") as client:
        auth = {"Authorization": f"Bearer {token}"}
        before = counts(client.get("/metrics", headers=auth))
        for path, code, headers in (
            ("/metrics", 421, {**auth, "Host": "bad.invalid"}),
            ("/metrics", 403, {**auth, "Origin": "https://bad.invalid"}),
            ("/metrics", 401, {}),
            ("/mcp", 401, {}),
        ):
            response = client.get(path, headers=headers)
            assert response.status_code == code
            UUID(response.headers["x-request-id"])
        assert client.post("/metrics", headers=auth).status_code == 405
        after = counts(client.get("/metrics", headers=auth))
        for path in ("/metrics", "/mcp"):
            key = (path, "GET", "401")
            assert after[key] == before.get(key, 0) + 1


def test_audit_field_allowlist_and_library_diagnostics(audit):
    task_id, request_id = uuid4().hex, uuid4().hex
    with observability.context(request_id=request_id, task_id=task_id, lane="fast", cookie="secret-cookie"):
        observability.event("cache.lookup", cache="retrieval", outcome="secret-query", password="secret-password")
        observability.event("secret-name")
        assert observability.request_id() == request_id
        # Included library messages/exceptions can carry entire HTTP URLs, MCP session IDs or DSNs.
        with observability.service_logging():
            logger = logging.getLogger("mcp.server")
            try:
                raise ValueError("secret-session")
            except ValueError as exc:
                info = (type(exc), exc, exc.__traceback__)
                record = logger.makeRecord(logger.name, logging.ERROR, "", 0, "failed: %s", ("secret-key",), info)
            diagnostic = logging.Formatter().format(record)
    assert observability.request_id() is None
    payload = json.loads(audit.getvalue())
    assert payload["task_id"] == task_id and payload["lane"] == "fast" and payload["cache"] == "retrieval"
    assert "secret" not in audit.getvalue() + diagnostic
    assert json.loads(diagnostic)["request_id"] == request_id


def test_sse_connection_gauge_and_timeout_repair():
    notifications = EventNotifications(None, "isolated")

    async def listen():
        from prometheus_client import REGISTRY
        sample_name = "research_sse_connections"
        baseline = REGISTRY.get_sample_value(sample_name)
        with notifications.watch("task") as wake:
            assert REGISTRY.get_sample_value(sample_name) == baseline + 1
            assert await notifications.wait(wake, .001) == "poll"
            notifications._wake_all()
            assert await notifications.wait(wake, 1) == "reconnect"
        assert REGISTRY.get_sample_value(sample_name) == baseline

    asyncio.run(listen())


def test_pg_scrape_uses_local_pool_and_durable_queue(postgres_dsn, tmp_path, monkeypatch):
    with closing(TaskStore.postgres(postgres_dsn, pool_size=2)) as store:
        lib = Library(tmp_path, qdrant_url="http://unused.invalid")
        store.enqueue_ingest("kb", "doc", reindex=False)
        app = create_stage1_app(lib, store=store, env={}, start_workers=False)
        with TestClient(app) as client, store.connection():
            response = client.get("/metrics")
            assert response.status_code == 200
            samples = {
                (s.name, tuple(sorted(s.labels.items()))): s.value
                for family in text_string_to_metric_families(response.text) for s in family.samples
            }
            assert samples["research_queue_scrape_success", ()] == 1
            assert samples["research_tasks", (("lane", "ingest"), ("status", "queued"))] == 1
            assert samples["research_pg_pool_connections", (("state", "in_use"),)] >= 1
            assert samples["research_pg_pool_connections", (("state", "max"),)] == 2

            def unavailable():
                raise psycopg.OperationalError("private-connection-info")

            monkeypatch.setattr(store, "queue_counts", unavailable)
            response = client.get("/metrics")
            assert response.status_code == 200
            assert "research_queue_scrape_success 0.0" in response.text
            assert "research_tasks{" not in response.text and "private-connection-info" not in response.text
