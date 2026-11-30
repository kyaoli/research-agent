"""Offline round trips through the public MCP clients and both server transports."""

import asyncio
import json
import os
import secrets
import socket
import sys
from contextlib import asynccontextmanager
from datetime import date
from io import BytesIO
from pathlib import Path

import httpx
import pytest
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError

from research_core import DeepSeekWebProvider, Library, WebResearch, WebScope
from research_core.library_index import QdrantIndex
from research_core.search import BGE_ZH


ROOT = Path(__file__).resolve().parents[2]
TOOLS = {"list_knowledge_bases", "list_documents", "search_documents", "read_source", "search_web", "fetch_web_source"}


def upload(library, kb, filename, body):
    doc, _ = library.register_upload(kb, filename, BytesIO(body.encode()))
    return doc.id


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    library = Library(tmp_path / "data", qdrant_url="http://127.0.0.1:1")
    allowed = library.create_knowledge_base("Public", owner_id="reader").id
    foreign = library.create_knowledge_base("Restricted", owner_id="another-user").id
    wildcard = library.create_knowledge_base("Frozen", owner_id="demo", visibility="public_demo").id
    evidence = {}

    # Keep the real parser, SQLite generations and FTS index. No vector service or weights are needed.
    def record_passages(index, generation, passages, embedder):
        evidence[passages[0].document_id] = passages[0].evidence_id

    monkeypatch.setattr(QdrantIndex, "add", record_passages)
    visible = upload(library, allowed, "sensor.txt", "Temperature is 17 degrees.\n\nPressure is 94 kPa.")
    hidden = upload(library, allowed, "hidden.txt", "Temperature is classified.")
    other = upload(library, foreign, "other.txt", "Temperature is restricted.")
    for document in (visible, hidden, other):
        library.ingest(document)
    return library, allowed, foreign, wildcard, visible, hidden, other, evidence


def server_env(tmp_path, scope, token):
    return {
        "PATH": os.defpath,
        "PYTHONPATH": str(ROOT),
        "RESEARCH_MCP_OWNER_ID": "reader",
        "RESEARCH_MCP_SCOPE": json.dumps(scope),
        "RESEARCH_MCP_TOKEN": token,
        "RESEARCH_MCP_ALLOW_WEB": "",
        "RESEARCH_MCP_HOST": "127.0.0.1",
        "RESEARCH_DATA_DIR": str(tmp_path / "data"),
        "RESEARCH_QDRANT_URL": "http://127.0.0.1:1",
        "RESEARCH_QDRANT_API_KEY": "",
        "RESEARCH_EMBED_MODEL": BGE_ZH,
        "RESEARCH_EMBED_MODEL_PATH": str(tmp_path / "no-weights"),
        "RESEARCH_EMBED_CACHE_DIR": str(tmp_path / "models"),
        "RESEARCH_RERANK_ENABLED": "false",
        "DEEPSEEK_API_KEY": "unused-test-key",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
    }


@asynccontextmanager
async def http_cli(env, cwd):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    url = f"http://127.0.0.1:{port}/mcp"
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "apps.mcp", "--transport", "streamable-http", cwd=cwd,
        env={**env, "RESEARCH_MCP_PORT": str(port)},
    )
    try:
        async with asyncio.timeout(30), httpx.AsyncClient(trust_env=False) as probe:
            while process.returncode is None:
                try:
                    await probe.post(url)
                    break
                except httpx.ConnectError:
                    await asyncio.sleep(0.05)
            else:
                pytest.fail(f"MCP HTTP server exited before accepting connections ({process.returncode})")
        yield url
    finally:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=10)
            except TimeoutError:
                process.kill()
                await process.wait()


@asynccontextmanager
async def http_session(url, token, response_hook=None):
    hooks = {"response": [response_hook]} if response_hook else {}
    async with (
        httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False, event_hooks=hooks) as http,
        streamable_http_client(url, http_client=http) as (read, write, session_id),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        assert session_id()
        yield session, session_id()


async def call(session, name, args, *, error=None):
    result = await session.call_tool(name, args)
    payload = result.structuredContent
    assert result.isError is bool(error)
    assert isinstance(payload, dict)
    [text] = result.content
    assert text.type == "text" and json.loads(text.text) == payload
    assert len(text.text.encode()) <= 32_000
    if error:
        assert payload["status"] == "error"
        assert payload["error"]["code"] in error
        assert isinstance(payload["error"]["retryable"], bool)
        assert payload["error"]["message"]
    return payload


async def check_tools(session, corpus):
    library, allowed, foreign, wildcard, visible, hidden, other, evidence = corpus
    discovered = await session.list_tools()
    assert {tool.name for tool in discovered.tools} == TOOLS
    assert all(tool.inputSchema["additionalProperties"] is False for tool in discovered.tools)
    with pytest.raises(McpError) as unknown:
        await session.call_tool("upload_document", {})
    assert unknown.value.error.code == -32602

    kbs = (await call(session, "list_knowledge_bases", {}))["knowledge_bases"]
    assert {row["id"] for row in kbs} == {allowed, wildcard}
    [doc] = (await call(session, "list_documents", {"knowledge_base_id": allowed}))["documents"]
    assert doc["id"] == visible and doc["filename"] == "sensor.txt"

    # '*' freezes membership when the server starts, even when the initial collection is empty.
    late = upload(library, wildcard, "late.txt", "Temperature was updated after startup.")
    library.ingest(late)
    assert (await call(session, "list_documents", {"knowledge_base_id": wildcard}))["documents"] == []
    assert (await call(session, "search_documents", {"knowledge_base_id": wildcard, "query": "Temperature"}))["evidence"] == []

    args = {"knowledge_base_id": allowed, "query": "Temperature"}
    hits = await call(session, "search_documents", args)
    [hit] = hits["evidence"]
    assert hit["document_id"] == visible and hit["evidence_id"] == evidence[visible]
    assert hit["locators"][0]["paragraph"] == 1
    assert hits["degraded"]  # Missing vectors fall back to the indexed local source.

    anchor = {"knowledge_base_id": allowed, "source_id": hit["source_id"], "limit": 1}
    first = await call(session, "read_source", anchor)
    assert first["evidence"][0]["evidence_id"] == hit["evidence_id"] and first["next_cursor"] == 1
    second = await call(session, "read_source", {**anchor, "source_id": hit["evidence_id"], "cursor": 1})
    [next_hit] = second["evidence"]
    assert next_hit["text"] == "Pressure is 94 kPa." and next_hit["snapshot_id"] == hit["snapshot_id"]
    assert next_hit["locators"][0]["paragraph"] == 2 and second["next_cursor"] is None

    for tool, params in (
        ("list_documents", {"knowledge_base_id": foreign}),
        ("search_documents", {**args, "document_ids": [visible, hidden]}),
        ("search_documents", {**args, "document_ids": [other]}),
        ("read_source", {**anchor, "source_id": evidence[hidden]}),
        ("read_source", {**anchor, "source_id": evidence[other]}),
    ):
        denied = await call(session, tool, params, error={"OUT_OF_SCOPE", "NOT_FOUND"})
        assert "classified" not in str(denied) and "restricted" not in str(denied).lower()
    private_path = str(library.data_dir / "private-test-credential")
    bad_path = await call(session, "list_documents", {"path": private_path}, error={"INVALID_ARGUMENT"})
    assert private_path not in json.dumps(bad_path)
    for bad in ({"limit": True}, {"document_ids": "all"}, {"allow_web": True}, {"query": " "}, {"limit": 999}):
        await call(session, "search_documents", {**args, **bad}, error={"INVALID_ARGUMENT"})
    for tool, params in (("search_web", {"query": "temperature"}), ("fetch_web_source", {"url": "https://example.org"})):
        await call(session, tool, params, error={"WEB_DISABLED"})


@pytest.mark.parametrize("transport", ["stdio", "streamable-http"])
def test_protocol_tools_and_scope(transport, tmp_path, corpus):
    _, allowed, _, wildcard, visible, *_ = corpus
    token = secrets.token_urlsafe(32)
    env = server_env(tmp_path, {allowed: [visible], wildcard: "*"}, token)

    async def exercise():
        if transport == "stdio":
            params = StdioServerParameters(
                command=sys.executable, args=["-m", "apps.mcp", "--transport", "stdio"], cwd=tmp_path, env=env,
            )
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                await check_tools(session, corpus)
            return

        responses = []

        async def record(response):
            responses.append((response.request.method, response.status_code, response.headers.get("content-type", "")))

        async with http_cli(env, tmp_path) as url, httpx.AsyncClient(trust_env=False) as raw:
            async with http_session(url, token, record) as (session, sid):
                await check_tools(session, corpus)
                # Possession of a session ID grants no access; this also covers the event stream and termination.
                headers = {"MCP-Session-Id": sid, "Accept": "application/json, text/event-stream"}
                for method in ("POST", "GET", "DELETE"):
                    denied = await raw.request(method, url, headers=headers)
                    assert denied.status_code == 401
                wrong_token = await raw.post(url, headers={**headers, "Authorization": "Bearer unrelated-token"})
                assert wrong_token.status_code == 401 and "Bearer" in wrong_token.headers["WWW-Authenticate"]
                headers["Authorization"] = f"Bearer {token}"
                for header, value, status in (("Origin", "https://foreign.example", 403), ("Host", "foreign.example", 421)):
                    rejected = await raw.post(url, headers={**headers, header: value})
                    assert rejected.status_code == status
            assert any(method == "POST" and media.startswith("text/event-stream") for method, _, media in responses)
            assert any(method == "DELETE" and 200 <= status < 300 for method, status, _ in responses)
            stale = await raw.post(url, headers=headers, json={"jsonrpc": "2.0", "id": 9, "method": "tools/list"})
            assert stale.status_code == 404

    asyncio.run(exercise())


@asynccontextmanager
async def serve_test_service(service, token):
    from apps.mcp.server import create_http_app

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        app = create_http_app(service, host=host, port=port, token=token)
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=2))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        pytest.fail("MCP HTTP test service failed to start")
                    await asyncio.sleep(0.02)
            yield f"http://{host}:{port}/mcp"
        finally:
            server.should_exit = True
            await task


def test_web_candidate_and_snapshot_are_session_scoped(tmp_path):
    from apps.mcp.service import ResearchService

    requests = []
    target = "https://reports.example.org/sensors"

    def provider(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/search"):
            rows = [
                (target, "2026-11-10"), ("https://reports.example.org/old", "2020-01-01"),
                ("https://unapproved.org/data", "2026-11-10"), ("http://127.0.0.1/private", "2026-11-10"),
            ]
            query = json.loads(request.content)["query"]
            if "throttle" in query:
                return httpx.Response(429, text="private upstream diagnostics")
            if "oversized" in query:
                rows = [(target + "/" + str(i) + "x" * 7900, "2026-11-10") for i in range(5)]
            return httpx.Response(200, json={"results": [
                {"url": url, "date": day + "T00:00:00Z", "title": "Report", "snippet": "Summary"}
                for url, day in rows
            ]})
        assert json.loads(request.content)["url"] == target
        return httpx.Response(200, json={"title": "Field report", "content": "Meter reads 94 kPa.\n\nRecorded at noon."})

    library = Library(tmp_path, qdrant_url="http://127.0.0.1:1")
    web = WebResearch(tmp_path, DeepSeekWebProvider("fixture-only", transport=httpx.MockTransport(provider)))
    scope = WebScope(("example.org",), date_from=date(2026, 1, 1))
    service = ResearchService(library, {}, owner_id="reader", web=web, web_scope=scope)
    token = secrets.token_urlsafe(32)

    async def exercise():
        async with (
            serve_test_service(service, token) as url,
            http_session(url, token) as (first, first_id),
            http_session(url, token) as (second, second_id),
        ):
            assert first_id != second_id
            await call(first, "search_web", {"query": "oversized"}, error={"RESPONSE_TOO_LARGE"})
            limited = await call(first, "search_web", {"query": "throttle"}, error={"RATE_LIMITED"})
            assert limited["error"]["retryable"] is True and "private upstream" not in str(limited)
            candidates = await call(first, "search_web", {"query": "sensor"})
            [candidate] = candidates["candidates"]
            assert candidate["url"] == target
            source = {"candidate_id": candidate["candidate_id"]}
            await call(second, "fetch_web_source", source, error={"OUT_OF_SCOPE", "NOT_FOUND"})
            fetched = await call(first, "fetch_web_source", source)
            hit = fetched["evidence"][0]
            assert hit["url"] == target and hit["text"] == "Meter reads 94 kPa."
            assert hit["locators"][0]["paragraph"] == 1
            page = await call(first, "read_source", {"source_id": hit["source_id"], "cursor": 1})
            assert page["evidence"][0]["text"] == "Recorded at noon."
            for key in ("source_id", "evidence_id", "snapshot_id"):
                await call(second, "read_source", {"source_id": hit[key]}, error={"OUT_OF_SCOPE", "NOT_FOUND"})
            await call(first, "fetch_web_source", {"url": "http://127.0.0.1/private"}, error={"OUT_OF_SCOPE", "INVALID_ARGUMENT"})
            await call(first, "fetch_web_source", {"url": "https://example.org/ungranted"}, error={"OUT_OF_SCOPE"})

    asyncio.run(exercise())
    assert requests == ["/v1/tools/search"] * 3 + ["/v1/tools/fetch"]


@pytest.mark.parametrize(("host", "token"), [
    ("0.0.0.0", "valid"), ("::", "valid"), ("192.168.1.1", "valid"), ("127.0.0.1", ""), ("100.64.0.1", "short"),
])
def test_http_rejects_unsafe_configuration(tmp_path, host, token):
    from apps.mcp.server import create_http_app
    from apps.mcp.service import ResearchService

    library = Library(tmp_path, qdrant_url="http://127.0.0.1:1")
    service = ResearchService(library, {}, owner_id="reader")
    bearer = secrets.token_urlsafe(32) if token == "valid" else token
    with pytest.raises(ValueError):
        create_http_app(service, host=host, port=18127, token=bearer)
