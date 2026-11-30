import json
import multiprocessing
import signal
from datetime import UTC, datetime, timedelta
from io import BytesIO

import pytest

from research_core import Library, LibraryError
from research_core import documents as documents_module
from research_core import library as library_module


def ingest_until_boundary(data_dir, document_id, interrupt_after_parse, entered, release):
    library = Library(data_dir, qdrant_url="http://unused.invalid")

    def block(*args, **kwargs):
        entered.set()
        release.wait(timeout=20)

    if interrupt_after_parse:
        library._vectors.add = block
    else:
        library_module.parse_snapshot = block
    library.ingest(document_id, attempt_id="first")


@pytest.mark.parametrize("interrupt_after_parse", [False, True])
def test_parse_cache_boundary_after_killed_ingest(tmp_path, monkeypatch, interrupt_after_parse):
    library = Library(tmp_path, qdrant_url="http://unused.invalid")
    kb = library.create_knowledge_base("Ingest recovery")
    document, _ = library.register_upload(kb.id, "test.txt", BytesIO(b"Parse and index this original."))
    context = multiprocessing.get_context("spawn")
    entered = context.Event()
    release = context.Event()
    parse = library_module.parse_snapshot

    process = context.Process(
        target=ingest_until_boundary,
        args=(tmp_path, document.id, interrupt_after_parse, entered, release),
    )
    process.start()
    try:
        assert entered.wait(timeout=5)
    finally:
        process.kill()
        process.join(timeout=5)
    assert process.exitcode == -signal.SIGKILL
    assert library.get_document(document.id).status == "processing"
    assert not library.ingest_published(document.id, "first")
    library.mark_ingest_stopped(document.id, "interrupted", attempt_id="first")
    assert library.get_document(document.id).status == "interrupted"

    calls = []

    def parse_again(*args, **kwargs):
        calls.append(args[0])
        return parse(*args, **kwargs)

    monkeypatch.setattr(library_module, "parse_snapshot", parse_again)
    monkeypatch.setattr(library._vectors, "add", lambda *_: None)
    assert library.ingest(document.id, attempt_id="retry", reuse_parse=True).status == "ready"
    assert len(calls) == (0 if interrupt_after_parse else 1)
    assert library.ingest_published(document.id, "retry")

    # The parser is called again when a compatible entry has aged out.
    monkeypatch.setattr(library_module, "_now", lambda: (datetime.now(UTC) - timedelta(days=8)).isoformat())
    library.ingest(document.id, attempt_id="explicit-reindex", reindex=True)
    calls.clear()
    library.ingest(document.id, attempt_id="expired-entry", reindex=True, reuse_parse=True)
    assert len(calls) == 1
    assert library.ingest_published(document.id, "expired-entry")


def test_parse_cache_cannot_substitute_for_changed_original(tmp_path, monkeypatch):
    library = Library(tmp_path, qdrant_url="http://unused.invalid")
    monkeypatch.setattr(library._vectors, "add", lambda *_: None)
    kb = library.create_knowledge_base("Ingest recovery")
    document, _ = library.register_upload(kb.id, "test.txt", BytesIO(b"Registered original"))
    library.ingest(document.id, attempt_id="first")
    library.document_file(document.id).write_bytes(b"Changed original")
    with pytest.raises(LibraryError, match="文档解析失败"):
        library.ingest(document.id, attempt_id="retry", reindex=True, reuse_parse=True)
    assert not library.ingest_published(document.id, "retry")


def test_reindex_replaces_legacy_chunk_cache_and_preserves_published_citations(tmp_path, monkeypatch):
    library = Library(tmp_path, qdrant_url="http://unused.invalid")
    generations = []
    monkeypatch.setattr(library._vectors, "add", lambda _, evidence, __: generations.append(evidence))
    kb = library.create_knowledge_base("Historical evidence")
    preface = "The investigators documented " + "all reported readings in small districts " * 4 + "during the survey."
    rate = "Although the equipment was difficult to calibrate, " + "local observations helped " * 3 + "estimate a 27.4% success rate across all eligible residents."
    doc, _ = library.register_upload(kb.id, "survey.txt", BytesIO((preface + " " + rate).encode()))
    cache = library.document_file(doc.id).with_name("parse-cache.json")
    word_split = documents_module._split_text
    with monkeypatch.context() as previous_version:
        previous_version.setattr(library_module, "_PARSE_CACHE_SCHEMA", 1)
        previous_version.setattr(documents_module, "_split_text", lambda text, limit, **_: word_split(text, limit))
        library.ingest(doc.id, attempt_id="legacy")
    assert json.loads(cache.read_bytes())["signature"]["schema"] == 1
    [old] = generations
    assert len(old) == 2 and not any(rate in e.text for e in old)
    library.ingest(doc.id)
    assert len(generations) == 1 and library.get_evidence(old[0].evidence_id).text == old[0].text

    library.ingest(doc.id, attempt_id="upgrade", reindex=True, reuse_parse=True)
    fresh = generations[1]
    assert json.loads(cache.read_bytes())["signature"]["schema"] > 1
    assert any(rate in e.text for e in fresh)
    assert {e.evidence_id for e in old}.isdisjoint(e.evidence_id for e in fresh)
    assert {e.snapshot_id for e in old} == {e.snapshot_id for e in fresh}
    assert all(library.get_evidence(e.evidence_id) == e for e in old)
    assert all(library.get_evidence(e.evidence_id, active_only=True) == e for e in fresh)
