import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import httpx
import numpy as np
import pytest

from apps.api import CORPUS_DOCUMENT_IDS, MAX_REQUEST_BYTES, SEARCH_PATH, create_app
from research_core import Evidence, LocalDocumentSearch, Locator, SearchRequest, SearchResult


ROOT = Path(__file__).resolve().parents[2]
TOKEN = "test-capability-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
REQUEST = {"query": "电池续航", "document_ids": []}


class UnitEmbedder:
    def embed_passages(self, texts):
        return np.ones((len(texts), 2), dtype=np.float32)

    def embed_query(self, query):
        return np.ones(2, dtype=np.float32)


class LocalClient:
    def __init__(self, app):
        self.app = app

    def request(self, method, path, **kwargs):
        async def send():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url="http://testserver"
            ) as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(send())


def evidence(document_id):
    return Evidence(
        evidence_id=f"evidence:{document_id}", source_id="source", snapshot_id="snapshot",
        document_id=document_id, title="合成资料", text="电池续航为 12 小时。",
        retrieval_text="试验报告：设备 A 电池续航为 12 小时。", locators=[Locator(page_number=2)],
    )


@pytest.fixture
def client():
    search = LocalDocumentSearch([evidence(item) for item in (*CORPUS_DOCUMENT_IDS, "private")], UnitEmbedder())
    return LocalClient(create_app(search.search, service_token=TOKEN))


def test_health_and_auth(client, validators):
    assert client.request("GET", "/health").json() == {"status": "ok"}
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {TOKEN}"}):
        response = client.request("POST", SEARCH_PATH, content="malformed query", headers=headers)
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
        assert response.json()["error"]["code"] == "UNAUTHORIZED"
        validators["CapabilityError"].validate(response.json())


def test_direct_python_and_http_use_same_contract_and_scope(client, validators):
    validators["SearchRequest"].validate(REQUEST)
    request = SearchRequest.model_validate(REQUEST)
    assert request.limit == 5

    scoped = {**REQUEST, "document_ids": [CORPUS_DOCUMENT_IDS[0]], "limit": 1}
    response = client.request("POST", SEARCH_PATH, json=scoped, headers=HEADERS)
    assert response.status_code == 200
    payload = response.json()
    direct = LocalDocumentSearch([evidence(CORPUS_DOCUMENT_IDS[0])], UnitEmbedder())
    result = direct.search(SearchRequest.model_validate(scoped))
    assert payload == result.model_dump(mode="json", exclude_none=True)
    validators["SearchResult"].validate(payload)
    assert payload["results"][0]["locators"] == [{"page_number": 2}]

    response = client.request("POST", SEARCH_PATH, json=REQUEST, headers=HEADERS)
    assert {item["document_id"] for item in response.json()["results"]} == set(CORPUS_DOCUMENT_IDS)

    response = client.request("POST", SEARCH_PATH, json={**REQUEST, "limit": 1}, headers=HEADERS)
    assert len(response.json()["results"]) == 1 and response.json()["truncated"] is True

    for invalid_ids in (["private"], [CORPUS_DOCUMENT_IDS[0], "private"], ["unknown"]):
        response = client.request("POST", SEARCH_PATH, json={**REQUEST, "document_ids": invalid_ids}, headers=HEADERS)
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "OUT_OF_SCOPE"
        validators["CapabilityError"].validate(response.json())


@pytest.mark.parametrize("payload", [
    {"query": "电池"},
    {**REQUEST, "query": 123},
    {**REQUEST, "query": " \t"},
    {**REQUEST, "query": "啊" * 501},
    {**REQUEST, "document_ids": ["x"] * 21},
    {**REQUEST, "document_ids": ["x" * 129]},
    {**REQUEST, "document_ids": "all"},
    {**REQUEST, "limit": 0},
    {**REQUEST, "limit": 9},
    {**REQUEST, "limit": True},
    {**REQUEST, "limit": "2"},
    {**REQUEST, "path": "another-corpus"},
])
def test_rejects_invalid_parameters(client, validators, payload):
    response = client.request("POST", SEARCH_PATH, json=payload, headers=HEADERS)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_ARGUMENT"
    validators["CapabilityError"].validate(response.json())
    assert not validators["SearchRequest"].is_valid(payload)


def test_protocol_limits(client, validators):
    requests = [
        ({"content": "x"}, 415, "INVALID_ARGUMENT"),
        ({"content": "{"}, 400, "INVALID_ARGUMENT"),
        ({"content": " " * (MAX_REQUEST_BYTES + 1)}, 413, "INVALID_ARGUMENT"),
        ({"json": REQUEST, "deadline": "invalid"}, 400, "INVALID_ARGUMENT"),
        ({"json": REQUEST, "deadline": "1"}, 408, "TIMEOUT"),
    ]
    for kwargs, status, code in requests:
        headers = {**HEADERS, "Content-Type": "application/json"}
        if deadline := kwargs.pop("deadline", None):
            headers["X-Research-Deadline-Ms"] = deadline
        if status == 415:
            headers.pop("Content-Type")
        response = client.request("POST", SEARCH_PATH, headers=headers, **kwargs)
        assert response.status_code == status
        assert response.json()["error"]["code"] == code
        validators["CapabilityError"].validate(response.json())


def test_never_forwards_out_of_scope_results(validators):
    def bad_search(request):
        return SearchResult(query=request.query, results=[evidence("private")], truncated=False)

    client = LocalClient(create_app(bad_search, service_token=TOKEN))
    response = client.request("POST", SEARCH_PATH, json=REQUEST, headers=HEADERS)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SOURCE_UNAVAILABLE"
    validators["CapabilityError"].validate(response.json())


def test_runner_accepts_real_python_http_response(client):
    runner = ROOT / "apps" / "agent-runner"
    if not shutil.which("node") or not (runner / "node_modules" / "typebox").is_dir():
        pytest.skip("Node.js runner dependencies are not installed")
    payload = {**REQUEST, "limit": 1}
    response = client.request("POST", SEARCH_PATH, json=payload, headers=HEADERS)
    script = """
        import { readFileSync } from 'node:fs';
        import { createSearchDocuments } from './src/search.ts';
        const response = readFileSync(0, 'utf8');
        const search = createSearchDocuments({
            apiUrl: 'http://example.invalid', serviceToken: 'test-token',
            fetch: async () => new Response(response, { status: 200 }),
        });
        const result = await search({ query: '电池续航', document_ids: [], limit: 1 },
            Date.now() + 1000, new AbortController().signal);
        process.stdout.write(JSON.stringify(result));
    """
    result = subprocess.run(
        ["node", "--disable-warning=ExperimentalWarning", "--input-type=module", "-e", script],
        cwd=runner, input=response.text, capture_output=True, text=True, check=True, timeout=15,
    )
    assert json.loads(result.stdout) == response.json()
