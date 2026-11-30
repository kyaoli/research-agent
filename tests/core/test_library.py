import sqlite3
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Event

import numpy as np
import pytest

from research_core import Library, LibraryError


class TestEmbedder:
    __test__ = False

    def embed_query(self, query):
        return np.array([1.0, 0.0], dtype=np.float32)


class MemoryVectors:
    def __init__(self):
        self.entries = {}
        self.fail_add = False
        self.fail_search = False
        self.on_add = None
        self.on_search = None

    def add(self, generation, evidence, embedder):
        self.entries[generation] = [item.evidence_id for item in evidence]
        if self.on_add:
            self.on_add()
        if self.fail_add:
            raise RuntimeError("simulated lost remote acknowledgement after write")

    def search(self, generations, vector, limit):
        if self.fail_search:
            raise RuntimeError("simulated vector index outage")
        if self.on_search:
            self.on_search()
        # Return stale and foreign candidates to exercise SQLite's last check.
        return [item for values in self.entries.values() for item in values][:limit]

    def remove(self, generation):
        self.entries.pop(generation, None)


@pytest.fixture
def library(tmp_path):
    app = Library(tmp_path, qdrant_url="http://127.0.0.1:1", embedder=TestEmbedder())
    app._vectors = MemoryVectors()
    return app


def upload(library, kb, text, filename="measurements.txt"):
    return library.register_upload(kb.id, filename, BytesIO(text.encode("utf-8")))


def test_deduplication_is_scoped_and_evidence_survives_reopen(library):
    scoped = library.create_knowledge_base("实验室")
    archive = library.create_knowledge_base("归档")
    doc, duplicate = upload(library, scoped, "传感器目标压力设为 78 帕。")
    assert not duplicate
    same, duplicate = upload(library, scoped, "传感器目标压力设为 78 帕。", "copy.txt")
    assert duplicate and same == doc
    archived, duplicate = upload(library, archive, "传感器目标压力设为 78 帕。")
    assert not duplicate and archived.id != doc.id
    library.ingest(doc.id)
    library.ingest(archived.id)
    reopened = Library(library.data_dir, qdrant_url="http://127.0.0.1:1", embedder=TestEmbedder())
    assert reopened.document_file(doc.id).read_text(encoding="utf-8") == "传感器目标压力设为 78 帕。"
    result = reopened.search(scoped.id, "传感器目标压力是多少？")
    assert result.degraded is True
    [item] = result.results
    assert item.document_id == doc.id
    assert reopened.get_evidence(item.evidence_id).snapshot_id == item.snapshot_id
    assert item.locators[0].paragraph == 1
    with pytest.raises(LibraryError) as rejected:
        reopened.search(scoped.id, "传感器目标压力是多少？", [archived.id])
    assert rejected.value.code == "OUT_OF_SCOPE"


def test_reindex_failure_never_publishes_and_old_citation_resolves(library):
    kb = library.create_knowledge_base("实验室")
    doc, _ = upload(library, kb, "绝缘电阻实测为 82 兆欧。")
    library.ingest(doc.id, attempt_id="first")
    [old] = library.search(kb.id, "绝缘电阻实测值").results
    library._vectors.fail_add = True
    with pytest.raises(LibraryError) as failure:
        library.ingest(doc.id, reindex=True, attempt_id="fail")
    assert failure.value.code == "INGEST_FAILED"
    assert library.get_document(doc.id).status == "ready"
    assert library.get_document(doc.id).error
    assert not library.ingest_published(doc.id, "fail")
    assert library.search(kb.id, "绝缘电阻实测值").results == [old]

    library._vectors.fail_add = False
    library.ingest(doc.id, reindex=True, attempt_id="retry")
    [new] = library.search(kb.id, "绝缘电阻实测值").results
    assert new.evidence_id != old.evidence_id and new.snapshot_id == old.snapshot_id
    assert library.get_evidence(old.evidence_id).text == old.text
    assert library.ingest_published(doc.id, "retry")
    assert library.mark_ingest_stopped(doc.id, "cancelled", attempt_id="retry").status == "ready"
    assert library.cleanup_vectors() == 2
    assert len(library._vectors.entries) == 1


def test_cancel_after_vector_write_blocks_publish_and_retry_can_commit(library):
    kb = library.create_knowledge_base("实验室")
    doc, _ = upload(library, kb, "工作频率为 433 兆赫。")
    vector_written, finish = Event(), Event()

    def pause_after_write():
        vector_written.set()
        assert finish.wait(5)

    library._vectors.on_add = pause_after_write
    with ThreadPoolExecutor(max_workers=1) as executor:
        ingest = executor.submit(library.ingest, doc.id, attempt_id="cancelled-attempt")
        try:
            assert vector_written.wait(5)
            assert not library.search(kb.id, "工作频率").results
            cancelled = library.mark_ingest_stopped(doc.id, "cancelled", attempt_id="cancelled-attempt")
            assert cancelled.status == "cancelled"
        finally:
            finish.set()
        with pytest.raises(LibraryError) as failure:
            ingest.result(timeout=5)
        assert failure.value.code == "CONFLICT"

    assert not library.ingest_published(doc.id, "cancelled-attempt")
    assert library.search(kb.id, "工作频率").results == []
    assert library.cleanup_vectors() == 1
    library._vectors.on_add = None
    assert library.ingest(doc.id, attempt_id="new-attempt").status == "ready"


def test_deletion_after_candidate_fetch_cannot_return_or_open_evidence(library):
    kb = library.create_knowledge_base("实验室")
    doc, _ = upload(library, kb, "电池循环寿命为 560 次。")
    library.ingest(doc.id)
    [item] = library.search(kb.id, "电池循环寿命").results
    library._vectors.on_search = lambda: library.delete_document(doc.id)
    assert library.search(kb.id, "电池循环寿命").results == []
    assert library.list_documents(kb.id) == []
    with pytest.raises(LibraryError) as file_missing:
        library.document_file(doc.id)
    with pytest.raises(LibraryError) as evidence_missing:
        library.get_evidence(item.evidence_id)
    assert file_missing.value.code == evidence_missing.value.code == "NOT_FOUND"
    assert library.cleanup_vectors() == 1


def test_failed_first_ingest_can_be_retried_and_stores_structured_paragraphs(library):
    kb = library.create_knowledge_base("实验室")
    doc, _ = upload(library, kb, "# 泵站\r\n\r\n## 压力\r\n\r\n管道压力为 68 帕。", "pump.markdown")
    library._vectors.fail_add = True
    with pytest.raises(LibraryError):
        library.ingest(doc.id, attempt_id="fail")
    assert library.get_document(doc.id).status == "failed"
    assert not library.search(kb.id, "管道压力").results
    library._vectors.fail_add = False
    library.ingest(doc.id, attempt_id="retry")
    evidence = next(item for item in library.search(kb.id, "管道压力").results if "68 帕" in item.text)
    assert evidence.retrieval_text.endswith(evidence.text)
    assert evidence.locators[0].section == "泵站 / 压力"
    assert evidence.locators[0].paragraph == 3
    with sqlite3.connect(library.db_path) as db:
        generation = db.execute("SELECT active_generation FROM core_documents WHERE id = ?", (doc.id,)).fetchone()[0]
    parsed = Path(library.data_dir) / "documents" / doc.id / "generations" / generation / "parsed.json"
    assert parsed.is_file()


def test_search_and_document_reader_use_frozen_scope_and_current_generation(library):
    kb = library.create_knowledge_base("实验室")
    paragraphs = ["第一段，说明测量环境。", "第二段，测量目标压力。", "第三段，实际压力 78 帕。", "第四段，结束记录。"]
    document, _ = upload(library, kb, "\n\n".join(paragraphs))
    late, _ = upload(library, kb, "最新补充中的实际压力 88 帕。", "late.txt")
    library.ingest(document.id)
    library.ingest(late.id)
    eligible = {document.id} | {f"earlier-authorized-{i}" for i in range(25)}
    results = library.search(kb.id, "实际压力", authorized_document_ids=eligible)
    assert all(item.document_id == document.id for item in results.results)
    assert not library.search(kb.id, "实际压力", authorized_document_ids=set()).results
    anchor = next(item for item in results.results if item.text == paragraphs[1])

    page = library.read_source(kb.id, anchor.evidence_id, authorized_document_ids=eligible)
    assert [item.text for item in page.evidence] == paragraphs[:3]
    assert [item.locators[0].paragraph for item in page.evidence] == [1, 2, 3]
    assert page.next_cursor == 3
    tail = library.read_source(kb.id, anchor.evidence_id, authorized_document_ids=eligible, cursor=page.next_cursor)
    assert [item.text for item in tail.evidence] == paragraphs[3:]
    assert tail.next_cursor is None
    with pytest.raises(LibraryError) as rejected:
        library.read_source(kb.id, anchor.evidence_id, authorized_document_ids={late.id})
    assert rejected.value.code == "OUT_OF_SCOPE"

    library.ingest(document.id, reindex=True)
    assert library.get_evidence(anchor.evidence_id).text == paragraphs[1]
    with pytest.raises(LibraryError) as rejected:
        library.read_source(kb.id, anchor.evidence_id, authorized_document_ids=eligible)
    assert rejected.value.code == "NOT_FOUND"


def test_reranker_only_sees_scoped_rrf_head_and_preserves_tail(library):
    kb = library.create_knowledge_base("Test")
    document, _ = upload(library, kb, "alpha one.\n\nalpha two.\n\nalpha three.")
    hidden, _ = upload(library, kb, "alpha private.")
    library.ingest(hidden.id)
    library.ingest(document.id)
    query = "alpha"
    baseline = library.search(kb.id, query, [document.id]).results
    assert len(baseline) == 3

    class Reranker:
        def score(self, question, passages):
            assert (question, passages) == (query, [item.retrieval_text for item in baseline[:2]])
            return [0, 10]

    library._reranker = Reranker()
    library._rerank_depth = 2
    result = library.search(kb.id, query, [document.id])
    assert not result.degraded
    assert result.results == [baseline[1], baseline[0], baseline[2]]
    # A malformed model response leaves the entire RRF order intact.
    library._reranker.score = lambda *_: [float("nan")]
    result = library.search(kb.id, query, [document.id], limit=2)
    assert result.degraded and result.truncated and result.results == baseline[:2]

    def delete_during_inference(*_):
        library.delete_document(document.id)
        return [0, 1]

    library._reranker.score = delete_during_inference
    assert library.search(kb.id, query, [document.id]).results == []


def test_from_env_persists_model_and_old_namespace_is_adopted(tmp_path, monkeypatch):
    from research_core.search import BGE_ZH, MULTILINGUAL_MINILM

    for key in ("RESEARCH_DATA_DIR", "RESEARCH_EMBED_MODEL", "RESEARCH_EMBED_MODEL_PATH",
                "RESEARCH_QDRANT_URL", "RESEARCH_RERANK_ENABLED", "RESEARCH_RERANK_MODEL_PATH",
                "RESEARCH_RERANK_DEPTH", "RESEARCH_VECTOR_SCORE_THRESHOLD", "RESEARCH_RETRIEVAL_THREADS"):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / ".env").write_text(
        f"RESEARCH_EMBED_MODEL={MULTILINGUAL_MINILM}\n"
        "RESEARCH_QDRANT_URL=http://unused.invalid\nRESEARCH_DATA_DIR=library\n"
        "RESEARCH_RERANK_ENABLED=true\nRESEARCH_RERANK_DEPTH=8\nRESEARCH_RERANK_MODEL_PATH=reranker\n"
        "RESEARCH_VECTOR_SCORE_THRESHOLD=none\nRESEARCH_RETRIEVAL_THREADS=1\n"
    )
    app = Library.from_env(tmp_path)
    assert app._embedder.model_name == MULTILINGUAL_MINILM and app._embedder.threads == 1
    assert app._vectors.score_threshold is None
    assert app._reranker.model_path == tmp_path / "reranker" and app._rerank_depth == 8
    with pytest.raises(LibraryError, match="RESEARCH_DATA_DIR") as error:
        Library(app.data_dir, qdrant_url="http://unused.invalid")
    assert error.value.code == "INDEX_MODEL_MISMATCH"

    previous = tmp_path / "previous"
    previous.mkdir()
    with sqlite3.connect(previous / "metadata.sqlite") as db:
        db.execute("CREATE TABLE core_library (singleton INTEGER PRIMARY KEY DEFAULT 1, namespace TEXT NOT NULL)")
        db.execute("INSERT INTO core_library VALUES (1, 'old-namespace')")
    monkeypatch.setenv("RESEARCH_DATA_DIR", str(previous))
    with pytest.raises(LibraryError, match=BGE_ZH):
        Library.from_env(tmp_path)
    monkeypatch.setenv("RESEARCH_EMBED_MODEL", BGE_ZH)
    opened = Library.from_env(tmp_path)
    assert opened._vectors.namespace == "old-namespace"


def test_qdrant_applies_configured_cosine_threshold():
    from qdrant_client import QdrantClient, models
    from research_core.library_index import QdrantIndex

    index = QdrantIndex("http://unused.invalid", None, "docs", "scope", score_threshold=None)
    index.client = QdrantClient(":memory:")
    index.client.create_collection("docs", vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE))
    index.client.upsert("docs", [
        models.PointStruct(id=i, vector=vector, payload={"generation": "g", "namespace": "scope", "evidence_id": name})
        for i, (name, vector) in enumerate([("strong", [1., 0.]), ("weak", [0., 1.])])
    ])
    assert index.search(["g"], [1., 0.], 8) == ["strong", "weak"]
    index.score_threshold = 0.55
    assert index.search(["g"], [1., 0.], 8) == ["strong"]
    index.client.close()


def test_legacy_catalog_adopts_demo_once_and_preserves_index_identity(tmp_path):
    from research_core.library_tenancy import upgrade_legacy_ownership

    metadata = tmp_path / "metadata.sqlite"
    with sqlite3.connect(metadata) as db:
        db.execute("CREATE TABLE core_knowledge_bases (id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at TEXT NOT NULL)")
        db.execute("INSERT INTO core_knowledge_bases VALUES ('legacy', 'Archive', '2020-01-01')")
    library = Library(tmp_path, qdrant_url="http://127.0.0.1:1", embedder=TestEmbedder())
    old = library.get_knowledge_base("legacy")
    assert (old.name, old.created_at, old.owner_id, old.visibility) == ("Archive", "2020-01-01", "demo", "public_demo")
    assert library.ensure_demo_knowledge_base() == old
    private = library.create_knowledge_base("Alice personal", owner_id="alice")
    assert private.visibility == "private"
    with sqlite3.connect(metadata) as db:
        db.execute("BEGIN IMMEDIATE")
        upgrade_legacy_ownership(db, owner_id="bob", visibility="private")
    assert library.get_knowledge_base(private.id) == private
    assert library.get_knowledge_base("legacy") == old
    assert library.list_knowledge_bases(owner_id="bob") == [old]
    assert {kb.id for kb in library.list_knowledge_bases(owner_id="alice")} == {"legacy", private.id}


def test_document_and_historical_evidence_inherit_library_visibility(library):
    bob = library.create_knowledge_base("Bob", owner_id="bob")
    sample = library.ensure_demo_knowledge_base()
    assert library.ensure_demo_knowledge_base() == sample
    with pytest.raises(LibraryError) as denied:
        library.require_knowledge_base(sample.id, sample.owner_id, write=True)
    assert denied.value.code == "FORBIDDEN"
    private, _ = upload(library, bob, "Restricted passage with locators.")
    public, _ = upload(library, sample, "Public passage with locators.")
    library.ingest(private.id)
    library.ingest(public.id)
    [first] = library.search(bob.id, "passage").results
    [example] = library.search(sample.id, "passage").results
    library.ingest(private.id, reindex=True)
    assert library.get_evidence(first.evidence_id, owner_id="bob").document_id == private.id
    assert library.get_evidence(example.evidence_id, owner_id="alice").document_id == public.id
    with pytest.raises(LibraryError) as hidden:
        library.get_evidence(first.evidence_id, owner_id="alice")
    with pytest.raises(LibraryError) as missing:
        library.get_evidence("missing", owner_id="alice")
    assert hidden.value.code == missing.value.code == "NOT_FOUND"
    assert str(hidden.value) == str(missing.value)
    with pytest.raises(LibraryError) as hidden:
        library.require_document(private.id, "alice", write=True)
    with pytest.raises(LibraryError) as missing:
        library.require_document("missing", "alice", write=True)
    assert hidden.value.code == missing.value.code == "NOT_FOUND"
    assert str(hidden.value) == str(missing.value)
    with pytest.raises(LibraryError) as denied:
        library.require_document(public.id, "alice", write=True)
    assert denied.value.code == "FORBIDDEN"


def test_qdrant_degradations_only_count_vector_origin_failure(library, monkeypatch):
    from prometheus_client import REGISTRY

    kb = library.create_knowledge_base("metrics")
    doc, _ = upload(library, kb, "voltage one\n\nvoltage two")
    library.ingest(doc.id)
    baseline = REGISTRY.get_sample_value("research_qdrant_degradations_total")
    origins = REGISTRY.get_sample_value("research_hybrid_search_seconds_count")
    library._vectors.fail_search = True
    assert library.search(kb.id, "voltage").degraded

    def unavailable(query):
        raise RuntimeError()

    monkeypatch.setattr(library._embedder, "embed_query", unavailable)
    assert library.search(kb.id, "voltage").degraded
    assert REGISTRY.get_sample_value("research_qdrant_degradations_total") == baseline + 1
    assert REGISTRY.get_sample_value("research_hybrid_search_seconds_count") == origins + 2
