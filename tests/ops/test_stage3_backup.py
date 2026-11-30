from contextlib import closing
import fcntl
from io import BytesIO
import json
import sqlite3

import numpy as np
import pytest
from qdrant_client import QdrantClient, models

from apps.api.stage1 import create_stage1_app
from apps.api.task_store import TaskStore
from research_core import Library
from research_core.library_index import QdrantIndex
from research_core.search import BGE_ZH, MULTILINGUAL_MINILM, BgeSmallZhEmbedder, CpuTextEmbedder
from scripts.stage3_backup import (
    BackupError, MANIFEST, RESTORE_MARKER, backup, rebuild, restore, sqlite_read,
)


@pytest.fixture
def seeded(tmp_path, monkeypatch):
    root = tmp_path / "state"
    library = Library(root, qdrant_url="http://unused.invalid")
    monkeypatch.setattr(library._vectors, "add", lambda *_: None)
    kb = library.create_knowledge_base("恢复演练")
    active, _ = library.register_upload(kb.id, "可用.md", BytesIO("测试电池续航 12 小时。".encode()))
    deleted, _ = library.register_upload(kb.id, "已删除.md", BytesIO("另一份资料。".encode()))
    library.ingest(active.id)
    library.ingest(active.id, reindex=True)
    library.ingest(deleted.id)
    library.delete_document(deleted.id)
    store = create_stage1_app(library, store=TaskStore(root), serve_web=False, start_workers=False, env={}).state.task_store
    conversation = store.create_conversation(kb.id)
    task = store.enqueue_question(
        conversation["id"], "电池续航", [], request_key="question", options={"mode": "research"},
    )
    store.claim("answer")
    report = {"completion": "complete", "markdown": "# 报告\n测试电池续航 12 小时", "citations": []}
    store.finish(task["id"], "succeeded", result={"report": report, "answer": report["markdown"], "citations": []})
    return root, active.id, deleted.id, task["id"], report


def test_backup_restores_sqlite_files_and_forbids_active_worker(tmp_path, seeded):
    root, active, deleted, task_id, report = seeded
    ignored = root / "uploads"
    ignored.mkdir(exist_ok=True)
    (ignored / "upload.tmp").write_text("incomplete")
    (root / ".env").write_text("SECRET=synthetic")
    (root / "documents" / active / "tmp-dead").write_text("incomplete")
    saved, recovered = tmp_path / "saved", tmp_path / "recovered"

    with (root / ".workbench.lock").open("a") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        with pytest.raises(BackupError, match="正在运行"):
            backup(root, saved)
    assert not saved.exists()
    manifest = backup(root, saved)
    assert not any("tmp" in name or ".env" in name or name.endswith("-wal") for name in manifest["files"])
    assert (saved / "documents" / active / "parse-cache.json").is_file()
    assert (saved / "documents" / deleted / "original.md").is_file()
    assert len(list((saved / "documents" / active / "generations").glob("*/parsed.json"))) == 2

    restored = restore(saved, recovered)
    assert restored == manifest
    assert (recovered / RESTORE_MARKER).is_file()
    with closing(sqlite_read(recovered / "application.sqlite")) as db:
        result = db.execute("SELECT result FROM tasks WHERE id=?", (task_id,)).fetchone()[0]
        assert json.loads(result)["report"] == report
    with pytest.raises(BackupError, match="不存在"):
        restore(saved, recovered)


@pytest.mark.parametrize("problem", ["hash", "traversal", "symlink"])
def test_failed_restore_does_not_create_target(tmp_path, seeded, problem):
    root, active, _, _, _ = seeded
    saved, recovered = tmp_path / "saved", tmp_path / "recovered"
    manifest = backup(root, saved)
    original = saved / "documents" / active / "original.md"
    if problem == "hash":
        original.write_text("altered")
    elif problem == "traversal":
        manifest["files"]["../outside"] = manifest["files"]["web.sqlite"]
        (saved / MANIFEST).write_text(json.dumps(manifest))
    else:
        source = root / original.relative_to(saved)
        original.unlink()
        original.symlink_to(source)
    with pytest.raises(BackupError):
        restore(saved, recovered)
    assert not recovered.exists()
    assert not list(tmp_path.glob(".stage3-*"))


def test_rebuild_uses_only_active_generation_and_preserves_ids(tmp_path, seeded, monkeypatch):
    root, active, _, _, _ = seeded
    saved, recovered = tmp_path / "saved", tmp_path / "recovered"
    backup(root, saved)
    restore(saved, recovered)
    weights = tmp_path / "weights"
    weights.mkdir()
    (weights / "model_optimized.onnx").touch()
    client = QdrantClient(":memory:")
    monkeypatch.setattr(QdrantIndex, "client", property(lambda _: client))
    monkeypatch.setattr(client, "close", lambda: None)
    monkeypatch.setattr(BgeSmallZhEmbedder, "embed_passages", lambda _, batch: np.ones((len(batch), 2)))

    config = {"RESEARCH_DATA_DIR": str(root), "RESEARCH_QDRANT_COLLECTION": "daily"}
    qdrant = "http://unused.invalid"
    with pytest.raises(BackupError, match="独立恢复目录"):
        rebuild(root, "fresh", qdrant, config, weights)
    with pytest.raises(BackupError, match="独立于主配置"):
        rebuild(recovered, "daily", qdrant, config, weights)

    with pytest.warns(UserWarning, match="Payload indexes"):
        count = rebuild(recovered, "fresh", qdrant, config, weights)
    with closing(sqlite_read(recovered / "metadata.sqlite")) as db:
        generation = db.execute("SELECT active_generation FROM core_documents WHERE id=?", (active,)).fetchone()[0]
        expected = {row[0] for row in db.execute("SELECT id FROM core_evidence WHERE generation_id=?", (generation,))}
    points, _ = client.scroll("fresh", with_payload=True)
    assert count == len(expected) == len(points)
    assert {point.payload["evidence_id"] for point in points} == expected
    assert {point.payload["generation"] for point in points} == {generation}
    with pytest.raises(BackupError, match="已存在"):
        rebuild(recovered, "fresh", qdrant, config, weights)


def test_stage3_backup_requires_migrated_checkpoint_table(tmp_path, seeded):
    root, _, _, _, _ = seeded
    with closing(sqlite3.connect(root / "application.sqlite")) as db:
        db.execute("DROP TABLE research_checkpoints")
        db.commit()
    output = tmp_path / "missing-checkpoints"
    with pytest.raises(BackupError, match="缺少应用表"):
        backup(root, output)
    assert not output.exists()


def test_restore_migrates_legacy_profile_only_after_count_verification(tmp_path, seeded, monkeypatch):
    root, *_ = seeded
    with closing(sqlite3.connect(root / "metadata.sqlite")) as db, db:
        db.execute("ALTER TABLE core_library DROP COLUMN embedding_model")
    saved, recovered = tmp_path / "saved", tmp_path / "restored"
    backup(root, saved)
    restore(saved, recovered)
    weights = tmp_path / "multilingual"
    weights.mkdir()
    (weights / "model_optimized.onnx").touch()
    client = QdrantClient(":memory:")
    monkeypatch.setattr(QdrantIndex, "client", property(lambda _: client))
    monkeypatch.setattr(client, "close", lambda: None)
    models_used = set()

    def encode(model, batch):
        models_used.add(model.model_name)
        return np.ones((len(batch), 3))

    monkeypatch.setattr(CpuTextEmbedder, "embed_passages", encode)
    config = {"RESEARCH_DATA_DIR": str(root), "RESEARCH_EMBED_MODEL": BGE_ZH}
    with monkeypatch.context() as patch:
        patch.setattr(client, "count", lambda *a, **kw: models.CountResult(count=0))
        with pytest.raises(BackupError, match="数量"):
            rebuild(recovered, "failed", "http://unused.invalid", config, weights, embed_model=MULTILINGUAL_MINILM)
    with closing(sqlite_read(recovered / "metadata.sqlite")) as db:
        old_profile = db.execute("SELECT * FROM core_library").fetchone()
        assert "embedding_model" not in old_profile.keys()
    assert rebuild(recovered, "fresh", "http://unused.invalid", config, weights, embed_model=MULTILINGUAL_MINILM)
    with closing(sqlite_read(recovered / "metadata.sqlite")) as db:
        new_profile = db.execute("SELECT * FROM core_library").fetchone()
        assert new_profile["embedding_model"] == MULTILINGUAL_MINILM
        assert new_profile["namespace"] != old_profile["namespace"]
    points, _ = client.scroll("fresh", with_payload=True)
    assert {p.payload["namespace"] for p in points} == {new_profile["namespace"]}
    assert models_used == {MULTILINGUAL_MINILM}
