from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha256
from io import BytesIO
import json
import os
import subprocess
import sys
import sqlite3

import pytest

from apps.api.task_store import TaskError, TaskStore
from research_core import Library
from scripts.migrate_application import ROOT, TABLES, migrate
from scripts.stage3_backup import BackupError


def race(call, count=6):
    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(lambda _: call(), range(count)))


def test_concurrent_task_transitions_and_sessions(postgres_dsn):
    store = TaskStore.postgres(postgres_dsn)
    alice = store.register_user("Alice", "password-alice")
    bob = store.register_user("Bob", "password-bob")
    user, token = store.login_user("ALICE", "password-alice")
    assert user == store.session_user(token) == alice
    with store.connection() as db:
        row = db.execute("SELECT password_hash FROM users WHERE id=?", (alice["id"],)).fetchone()
        assert row["password_hash"].startswith("scrypt-") and "password-alice" not in row["password_hash"]
        assert db.execute("SELECT token_hash FROM sessions").fetchone()["token_hash"] == sha256(token.encode()).hexdigest()
    store.revoke_session(token)
    with pytest.raises(TaskError, match="登录"):
        store.session_user(token)
    with pytest.raises(TaskError):
        store.login_user("alice", "wrong-password")
    guest, guest_token = store.demo_session()
    assert store.session_user(guest_token) == guest and guest["is_demo"]
    assert store.demo_session()[0]["id"] != guest["id"]

    conv = store.create_conversation("kb", owner_id=alice["id"])
    def enqueue():
        return store.enqueue_question(conv["id"], "研究主题", [], request_key="key", options={"mode": "research"})
    tasks = race(enqueue)
    task_id = tasks[0]["id"]
    assert {t["id"] for t in tasks} == {task_id} and store.question_receipt(conv["id"], "key") == task_id
    with pytest.raises(TaskError, match="标识"):
        store.enqueue_question(conv["id"], "另一个问题", [], request_key="key")
    assert [r["id"] for r in race(lambda: store.claim("answer")) if r] == [task_id]
    assert len(store.get_conversation(conv["id"], messages=True)["messages"]) == 1
    with pytest.raises(TaskError) as error:
        store.get_task(task_id, owner_id=bob["id"])
    assert error.value.code == "NOT_FOUND"
    assert store.list_tasks(None, owner_id=bob["id"]) == store.list_conversations("kb", owner_id=bob["id"]) == []
    store.bind_agent_scope(task_id, [])
    def note(index):
        store.research_work(task_id, entries=[{"subquestion": f"主题{index}", "finding": "结果", "evidence_ids": []}])
        store.record(task_id, "graph.decision", {"i": index})
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(note, range(4)))
    assert store.research_work(task_id)["version"] == 4
    assert len(store.research_work(task_id)["notes"]) == 4
    store.finish(task_id, "interrupted")
    events, terminal = store.events_after(task_id, 1)
    assert terminal and [e["seq"] for e in events] == list(range(2, 2 + len(events)))
    assert [e["type"] for e in events].count("graph.decision") == 4

    children = race(lambda: store.resume(task_id))
    child = children[0]["id"]
    assert {t["id"] for t in children} == {child}
    assert store.get_task(child, owner_id=alice["id"])["resume_of"] == task_id
    assert store.research_work(child)["notes"] == store.research_work(task_id)["notes"]
    assert store.request_cancel(child)["status"] == "cancelled"
    assert len({t["id"] for t in race(lambda: store.retry(child))}) == 1
    assert len(store.attempts(child)) == 3
    assert len({t["id"] for t in race(lambda: store.enqueue_ingest("kb", "doc", owner_id=alice["id"], reindex=False))}) == 1

    store.bind_library("namespace-a")
    store.bind_library("namespace-a")
    with pytest.raises(TaskError, match="其他资料目录"):
        store.bind_library("namespace-b")


def legacy_snapshot(root):
    # Build real retrieval metadata + originals, then materialize the original single-user SQL columns.
    library = Library(root, qdrant_url="http://unused.invalid")
    kb = library.create_knowledge_base("旧库")
    doc, _ = library.register_upload(kb.id, "legacy.md", BytesIO("原始资料".encode()))
    with closing(sqlite3.connect(library.db_path)) as db, db:
        db.execute("DROP INDEX core_kb_owner")
        db.execute("DROP INDEX core_kb_visibility")
        db.execute("ALTER TABLE core_knowledge_bases DROP COLUMN owner_id")
        db.execute("ALTER TABLE core_knowledge_bases DROP COLUMN visibility")
    store = TaskStore(root / "fixture")
    conv = store.create_conversation(kb.id)
    task = store.enqueue_question(conv["id"], "恢复问题", [doc.id], request_key="old-key", options={"mode": "research"})
    store.claim("answer")
    store.bind_agent_scope(task["id"], [doc.id])
    store.research_work(task["id"], entries=[{"subquestion": "子问题", "finding": "旧笔记"}])
    store.finish(task["id"], "interrupted")
    child = store.resume(task["id"])
    store.claim("answer")
    store.finish(child["id"], "succeeded", result={"answer": "已完成", "citations": []})
    with closing(sqlite3.connect(root / "application.sqlite")) as db, db:
        db.execute("ATTACH DATABASE ? AS fixture", (str(store.path),))
        for table, fields in TABLES.items():
            db.execute(f"CREATE TABLE {table} AS SELECT {', '.join(fields.split())} FROM fixture.{table} ORDER BY rowid")
        db.execute("UPDATE run_events SET seq=seq+? WHERE task_id=?", (2**31, task["id"]))
    return kb.id, doc.id, conv["id"], task["id"], child["id"]


@pytest.mark.parametrize("public", [False, True])
def test_lossless_sqlite_migration(postgres_dsn, tmp_path, public):
    source, target = tmp_path / "old", tmp_path / "imported"
    kb, doc, conv, parent, child = legacy_snapshot(source)
    store = TaskStore.postgres(postgres_dsn)
    owner = store.register_user("owner", "password-test")["id"]
    original_app = (source / "application.sqlite").read_bytes()
    command = [sys.executable, str(ROOT / "scripts/migrate_application.py"),
               "--source", str(source), "--target", str(target), "--owner", "owner"]
    if public:
        command.append("--public-demo")
    output = subprocess.run(command, check=True, capture_output=True, text=True,
                            env={**os.environ, "RESEARCH_DATABASE_URL": postgres_dsn})
    counts = json.loads(output.stdout)
    assert (source / "application.sqlite").read_bytes() == original_app
    assert not (target / "application.sqlite").exists()
    with closing(sqlite3.connect(source / "application.sqlite")) as old, store.connection() as new:
        for table, fields in TABLES.items():
            keys = fields.split()
            query = f"SELECT {', '.join(keys)} FROM {table} ORDER BY {', '.join(keys[:2])}"
            rows = old.execute(query).fetchall()
            assert rows and len(rows) == counts[table]
            assert rows == [tuple(row[k] for k in keys) for row in new.execute(query)]
    imported = Library(target, qdrant_url="http://unused.invalid")
    assert imported.document_file(doc).read_text() == "原始资料"
    record = imported.get_knowledge_base(kb)
    assert (record.owner_id, record.visibility) == (("demo", "public_demo") if public else (owner, "private"))
    assert store.get_conversation(conv, owner_id=owner, messages=True)["messages"][-1]["content"] == "已完成"
    assert store.question_receipt(conv, "old-key") == parent
    assert store.events_after(parent, 2**31)[0][0]["seq"] == 2**31 + 1
    assert store.resume(parent)["id"] == child
    assert store.research_work(child)["notes"][0]["finding"] == "旧笔记"
    with pytest.raises(BackupError):
        migrate(source, tmp_path / "wrong", postgres_dsn, username="owner")
    assert not (tmp_path / "wrong").exists()


def test_failed_migration_rolls_back_business_rows(postgres_dsn, tmp_path):
    source, target = tmp_path / "old", tmp_path / "new"
    legacy_snapshot(source)
    store = TaskStore.postgres(postgres_dsn)
    store.register_user("owner", "password-test")
    store.bind_library("different-library")
    with pytest.raises(TaskError, match="其他资料目录"):
        migrate(source, target, postgres_dsn, username="owner")
    with store.connection() as db:
        assert db.execute("SELECT COUNT(*) AS n FROM conversations").fetchone()["n"] == 0
    assert not target.exists()


def test_resume_directory_publication_after_pg_commit(postgres_dsn, tmp_path, monkeypatch):
    from scripts import migrate_application

    source, target = tmp_path / "old", tmp_path / "new"
    legacy_snapshot(source)
    store = TaskStore.postgres(postgres_dsn)
    owner = store.register_user("owner", "password-test")["id"]
    real_directory = migrate_application.new_directory

    @contextmanager
    def fail_publication(destination):
        with real_directory(destination) as pending:
            yield pending
            raise OSError("simulated publication failure")

    with monkeypatch.context() as patch:
        patch.setattr(migrate_application, "new_directory", fail_publication)
        with pytest.raises(OSError, match="publication failure"):
            migrate(source, target, postgres_dsn, username="owner")
    assert not target.exists()
    assert len(store.list_tasks(None, owner_id=owner)) == 2
    counts = migrate(source, target, postgres_dsn, username="owner")
    assert counts["tasks"] == 2 and len(store.list_tasks(None, owner_id=owner)) == 2
    assert (target / "metadata.sqlite").exists()


def test_resume_receipt_after_directory_is_already_published(postgres_dsn, tmp_path, monkeypatch):
    from scripts import migrate_application

    source, target = tmp_path / "old", tmp_path / "new"
    legacy_snapshot(source)
    store = TaskStore.postgres(postgres_dsn)
    store.register_user("owner", "password-test")

    def unavailable(*args, **kwargs):
        raise OSError("simulated disconnect")

    with monkeypatch.context() as patch:
        patch.setattr(migrate_application, "finish_publication", unavailable)
        with pytest.raises(OSError, match="disconnect"):
            migrate(source, target, postgres_dsn, username="owner")
    assert target.exists()
    unexpected = target / "changed.txt"
    unexpected.write_text("modified after publication")
    with pytest.raises(BackupError, match="文件校验"):
        migrate(source, target, postgres_dsn, username="owner")
    assert unexpected.read_text() == "modified after publication"
    unexpected.unlink()
    counts = migrate(source, target, postgres_dsn, username="owner")
    assert counts["tasks"] == 2
    with pytest.raises(BackupError, match="已完成"):
        migrate(source, target, postgres_dsn, username="owner")


def test_cli_connection_error_does_not_print_connection_string(tmp_path):
    sentinel = "synthetic-sensitive-marker"
    source = tmp_path / "old"
    source.mkdir()
    command = [sys.executable, str(ROOT / "scripts/migrate_application.py"),
               "--source", str(source), "--target", str(tmp_path / "new"), "--owner", "owner"]
    output = subprocess.run(command, capture_output=True, text=True,
                            env={**os.environ, "RESEARCH_DATABASE_URL": f"malformed-{sentinel}"})
    assert output.returncode == 1 and "迁移未完成" in output.stderr
    assert sentinel not in output.stderr + output.stdout
