"""Use an isolated Redis database for the cross-process admission protocol."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import TimeoutError

from apps.api.stage1 import create_stage1_app
from apps.api.task_store import TaskStore
from apps.mcp.server import create_http_app
from apps.mcp.service import ResearchService
from apps.rate_limit import RateExceeded, RateLimiter
from research_core import Library


def test_atomic_sliding_window_across_instances(redis_url):
    namespace = uuid4().hex
    config = {"RESEARCH_REDIS_URL": redis_url, "RESEARCH_RATE_QUESTION": "5"}
    with closing(RateLimiter(config, namespace)) as first, closing(RateLimiter(config, namespace)) as second:
        def offer(index):
            try:
                (first, second)[index % 2].check("question", "alice")
            except RateExceeded as error:
                assert 1 <= error.retry_after <= 60
                return False
            return True

        with ThreadPoolExecutor(max_workers=16) as pool:
            assert sum(pool.map(offer, range(64))) == 5
        prefix = f"ra:v2:rate:{namespace}:question:"
        key, = first.redis.scan_iter(match=prefix + "*")
        assert b"alice" not in key and first.redis.zcard(key) == 5
        assert 0 < first.redis.pttl(key) <= 60_000
        # Only the oldest slot falls outside the window.
        member, = first.redis.zrange(key, 0, 0)
        first.redis.zadd(key, {member: 0})
        first.check("question", "alice")
        with pytest.raises(RateExceeded):
            second.check("question", "alice")
        second.check("question", "bob")


def test_timeout_fallback_and_recovery(monkeypatch):
    from apps import rate_limit

    clock = [0.0]
    monkeypatch.setattr(rate_limit, "monotonic", lambda: clock[0])
    with closing(RateLimiter({"RESEARCH_RATE_WRITE": "1", "RESEARCH_REDIS_URL": "redis://unused"}, "test")) as rate:
        attempts = []
        def backend(*_args):
            attempts.append(clock[0])
            if len(attempts) == 1:
                raise TimeoutError()
            return 0
        monkeypatch.setattr(rate.redis, "eval", backend)
        rate.check("write", "alice")
        with pytest.raises(RateExceeded) as refused:
            rate.check("write", "alice")
        assert refused.value.retry_after == 60
        rate.check("write", "bob")
        assert attempts == [0.0]
        clock[0] = 1.01
        rate.check("write", "alice")
        assert attempts == [0.0, 1.01]


def test_workbench_rate_limited_after_authorization(redis_url, tmp_path):
    lib = Library(tmp_path, qdrant_url="http://unused.invalid")
    settings = {
        "RESEARCH_REDIS_URL": redis_url, "RESEARCH_RATE_AUTH": "2",
        "RESEARCH_RATE_WRITE": "2", "RESEARCH_RATE_QUESTION": "2",
    }
    with ExitStack() as stack:
        alice, bob = [
            stack.enter_context(TestClient(create_stage1_app(
                lib, store=TaskStore(tmp_path), env=settings, start_workers=False,
            ))) for _ in range(2)
        ]
        resources = {}
        for name, client in (("alice", alice), ("bob", bob)):
            assert client.post("/api/auth/register", json={"username": name, "password": "fixture-test"}).status_code == 201
            kb = client.post("/api/knowledge-bases", json={"name": name}).json()["id"]
            cid = client.post("/api/conversations", json={"knowledge_base_id": kb}).json()["id"]
            resources[name] = kb, cid
        assert alice.post("/api/auth/login", json={"username": "alice", "password": "fixture-test"}).status_code == 429
        assert alice.post("/api/knowledge-bases", json={"name": "my second"}).status_code == 429
        foreign = alice.post("/api/conversations", json={"knowledge_base_id": resources["bob"][0]})
        assert foreign.status_code == 404
        query = {"document_ids": [], "question": "Which document?", "conversation_id": resources["alice"][1]}
        # Submitting Alice's token at either instance draws from one allowance.
        from apps.api.auth import COOKIE
        headers = {"Authorization": f"Bearer {alice.cookies[COOKIE]}"}
        assert alice.post("/api/questions", json=query).status_code == 202
        assert bob.post("/api/questions", headers=headers, json=query).status_code == 202
        denied = alice.post("/api/questions", json=query)
        assert denied.status_code == 429 and denied.json()["error"]["code"] == "RATE_LIMITED"
        assert 1 <= int(denied.headers["retry-after"]) <= 60
        bob_query = {**query, "conversation_id": resources["bob"][1]}
        assert alice.post("/api/questions", json=bob_query).status_code == 404
        assert bob.post("/api/questions", json=bob_query).status_code == 202


def test_mcp_http_retrieval_rate_limit(redis_url, tmp_path, monkeypatch):
    lib = Library(tmp_path, qdrant_url="http://unused.invalid")
    service = ResearchService(lib, {}, owner_id="reader")
    monkeypatch.setenv("RESEARCH_REDIS_URL", redis_url)
    monkeypatch.setenv("RESEARCH_RATE_MCP", "3")
    host, port, token = "127.0.0.1", 12345, "fixture-for-mcp-authorization-only"
    url = f"http://{host}:{port}"
    with TestClient(create_http_app(service, host=host, port=port, token=token), base_url=url) as client:
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
        greeting = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
                "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"},
            },
        })
        assert greeting.status_code == 200
        headers["Mcp-Session-Id"] = greeting.headers["Mcp-Session-Id"]
        initialized = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert initialized.status_code == 202
        search = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "search_documents", "arguments": {"query": "what", "knowledge_base_id": "unknown"},
        }}
        assert "OUT_OF_SCOPE" in client.post("/mcp", headers=headers, json=search).text
        denied = client.post("/mcp", headers=headers, json={**search, "id": 2})
        assert denied.status_code == 429 and int(denied.headers["retry-after"]) > 0
        assert client.post("/mcp", json=search).status_code == 401
