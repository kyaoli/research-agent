"""Redis integration tests. Only keys under the temporary library namespace are removed."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import httpx
import numpy as np
import pytest
from redis.exceptions import TimeoutError as RedisTimeout

from research_core import DeepSeekWebProvider, Library, LibraryError, WebError, WebResearch, WebScope


class CountingEmbedder:
    model_name = "test-counting-model"

    def __init__(self):
        self.calls = 0

    def embed_query(self, query):
        self.calls += 1
        time.sleep(0.08)
        return np.array([1.0])


class LexicalOnlyVectors:
    """Deterministic empty vector result. The real FTS5/RRF path still runs."""

    def add(self, generation, evidence, embedder):
        pass

    def search(self, generations, vector, limit):
        return []


class CountingReranker:
    def __init__(self):
        self.calls = 0

    def score(self, query, passages):
        self.calls += 1
        return list(range(len(passages)))


@pytest.fixture
def libraries(tmp_path, redis_url):
    def open_library():
        library = Library(tmp_path, qdrant_url="http://unused", redis_url=redis_url,
                          embedder=CountingEmbedder(), reranker=CountingReranker())
        library._vectors = LexicalOnlyVectors()
        return library

    first, second = open_library(), open_library()
    try:
        yield first, second
    finally:
        cache = first.cache
        keys = list(cache.client.scan_iter(match=cache.prefix + ":*"))
        if keys:
            cache.client.delete(*keys)
        first.cache.client.close()
        second.cache.client.close()


def ingest(library, kb, text):
    doc, _ = library.register_upload(kb.id, "source.txt", BytesIO(text.encode()))
    library.ingest(doc.id)
    return doc.id


def test_cross_instance_singleflight_rerank_scope_and_generation(libraries):
    first, second = libraries
    kb = first.create_knowledge_base("private", owner_id="a")
    doc = ingest(first, kb, "voltage one\n\nvoltage two")
    barrier = threading.Barrier(8)

    def request(i):
        barrier.wait(5)
        return libraries[i % 2].search(kb.id, "voltage", [doc], owner_id="a")

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(request, range(8)))
    assert all(row == results[0] for row in results)
    assert sum(lib._embedder.calls for lib in libraries) == sum(lib._reranker.calls for lib in libraries) == 1

    with pytest.raises(LibraryError) as denied:
        second.search(kb.id, "voltage", [doc], owner_id="b")
    assert denied.value.code == "NOT_FOUND"
    with pytest.raises(LibraryError) as denied:
        second.search(kb.id, "voltage", [doc], authorized_document_ids=set(), owner_id="a")
    assert denied.value.code == "OUT_OF_SCOPE"

    first.ingest(doc, reindex=True)
    after = second.search(kb.id, "voltage", [doc], owner_id="a")
    assert after.results[0].evidence_id != results[0].results[0].evidence_id
    assert sum(lib._embedder.calls for lib in libraries) == sum(lib._reranker.calls for lib in libraries) == 2
    assert len(list(first.cache.client.scan_iter(match=first.cache.prefix + f":search:{kb.id}:*"))) == 2
    other_kb = second.create_knowledge_base("another private library", owner_id="b")
    other_doc = ingest(second, other_kb, "voltage private B")
    for lib in libraries:
        private = lib.search(other_kb.id, "voltage", owner_id="b")
        assert [item.document_id for item in private.results] == [other_doc]
        assert {item.document_id for item in lib.search(kb.id, "voltage", owner_id="a").results} == {doc}
    first.delete_document(doc)
    assert second.search(kb.id, "voltage", owner_id="a").results == []


def test_public_demo_requester_and_model_settings_partition_cache(libraries):
    first, second = libraries
    kb = first.ensure_demo_knowledge_base()
    doc = ingest(first, kb, "voltage one\n\nvoltage two")
    result = first.search(kb.id, "voltage", [doc], owner_id="a")
    assert second.search(kb.id, "voltage", [doc], owner_id="a") == result
    assert second._embedder.calls == 0
    assert second.search(kb.id, "voltage", [doc], owner_id="b") == result
    assert second._embedder.calls == 1
    second._rerank_depth = 1
    assert second.search(kb.id, "voltage", [doc], owner_id="b").results != result.results
    assert second._embedder.calls == 2
    assert len(list(first.cache.client.scan_iter(match=first.cache.prefix + ":search:*"))) == 3


def test_timeout_bypasses_cache_then_returns_to_shared_hits(libraries, monkeypatch):
    lib, other = libraries
    kb = lib.create_knowledge_base("private")
    ingest(lib, kb, "voltage")
    expected = lib.search(kb.id, "voltage")
    with monkeypatch.context() as patch:
        def timeout(*args):
            raise RedisTimeout()
        patch.setattr(other.cache.client, "eval", timeout)
        assert other.search(kb.id, "voltage") == expected
        assert other._embedder.calls == 1
    time.sleep(1.05)
    assert other.search(kb.id, "voltage") == expected
    assert other._embedder.calls == 1


def test_web_cache_normalization_scope_tenants_and_task_evidence(libraries):
    first, second = libraries
    calls = []
    async def page(request):
        calls.append(request.url.path)
        await asyncio.sleep(0.08)
        return httpx.Response(200, json={"title": "Sensors", "content": f"measurement {len(calls)}"})

    provider = DeepSeekWebProvider("test", transport=httpx.MockTransport(page))
    stores = [WebResearch(lib.data_dir, provider, cache=lib.cache) for lib in (first, second)]
    urls = ("https://EXAMPLE.org:443/sensor#result", "https://example.org/sensor")

    async def check():
        scope = WebScope(["example.org"])
        tasks = [
            stores[i % 2].fetch(f"task-{i}", scope=scope, url=urls[i % 2], explicit_urls=urls,
                                owner_id="a") for i in range(6)
        ]
        result = await asyncio.gather(*tasks)
        passages = [row.evidence[0] for row in result]
        assert len(calls) == len({row.fetched_at for row in passages}) == 1
        assert len({row.evidence_id for row in passages}) == 6
        with pytest.raises(WebError):
            stores[1].get_evidence(passages[0].evidence_id, task_id="task-1")
        with pytest.raises(WebError, match="未经本次任务授权"):
            await stores[1].fetch("task-1", scope=scope, url=urls[0], owner_id="a")
        other = await stores[1].fetch("other", scope=scope, url=urls[1], explicit_urls=urls, owner_id="b")
        assert other.evidence[0].text == "measurement 2"
        broad = await stores[1].fetch("broad", scope=WebScope(), url=urls[1], explicit_urls=urls, owner_id="a")
        assert broad.evidence[0].text == "measurement 3"
    asyncio.run(check())


def test_expired_loader_cannot_overwrite_new_result(libraries):
    first, second = libraries
    key = first.cache.prefix + ":test:fencing"
    with first.cache.slot(key, ttl=5) as stale:
        assert stale.owns_lock
        first.cache.client.pexpire(key + ":lock", 1)
        time.sleep(0.02)
        with second.cache.slot(key, ttl=5) as live:
            assert live.owns_lock
            live.publish = "current"
        stale.publish = "expired"
    assert first.cache.client.get(key) == b"current"


def test_cache_events_measure_effective_hits_waiters_and_redis_fallback(libraries, monkeypatch):
    from prometheus_client import REGISTRY

    def samples():
        return {outcome: REGISTRY.get_sample_value("research_cache_events_total",
                                                   {"cache": "retrieval", "event": outcome}) or 0
                for outcome in ("hit", "miss", "degraded", "wait")}

    first, second = libraries
    kb = first.create_knowledge_base("private")
    ingest(first, kb, "voltage one\n\nvoltage two")
    # Hold the loader inside embedding until the other process observes its Redis lock.
    entered, release, contended = threading.Event(), threading.Event(), threading.Event()
    embed = first._embedder.embed_query
    claim = second.cache._claim

    def pause_embedding(query):
        entered.set()
        assert release.wait(5)
        return embed(query)

    def signal_waiter(*args):
        result = claim(*args)
        if not result:
            contended.set()
        return result

    baseline = samples()
    with monkeypatch.context() as patch, ThreadPoolExecutor(2) as pool:
        patch.setattr(first._embedder, "embed_query", pause_embedding)
        patch.setattr(second.cache, "_claim", signal_waiter)
        cold = pool.submit(first.search, kb.id, "voltage")
        assert entered.wait(5)
        waiter = pool.submit(second.search, kb.id, "voltage")
        try:
            assert contended.wait(5)
        finally:
            release.set()
        assert cold.result() == waiter.result()

    first.search(kb.id, "voltage")

    def unavailable(*args):
        raise RedisTimeout()

    monkeypatch.setattr(second.cache.client, "eval", unavailable)
    second.search(kb.id, "voltage")
    assert {key: value - baseline[key] for key, value in samples().items()} == {
        "miss": 2, "hit": 2, "wait": 1, "degraded": 1,
    }
