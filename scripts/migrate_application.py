"""Import a stopped single-user workbench into PostgreSQL and a new library directory."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

import psycopg
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from apps.api.task_store import TaskError, TaskStore
from research_core.library_tenancy import upgrade_legacy_ownership
from scripts.stage3_backup import (
    BackupError, DATABASES, DOCUMENT_PATH, copy_db, digest, document_files, file_if_present,
    new_directory, required_file, sqlite_read, validate_db, workbench_lock,
)


TABLES = {
    "conversations": "id knowledge_base_id title created_at",
    "tasks": "id knowledge_base_id kind status stage created_at error result payload conversation_id document_id request_key retry_of cancel_requested resume_of",
    "messages": "id conversation_id role content created_at task_id citations status",
    "run_events": "task_id seq type data created_at",
    "research_work": "task_id data",
    "research_checkpoints": "task_id schema_version created_at data",
}


def snapshot(source, target):
    files = {}
    for name, tables in DATABASES.items():
        if name == "web.sqlite" and file_if_present(source, name) is None:
            continue
        saved = target / name
        copy_db(required_file(source, name), saved)
        validate_db(saved, tables)
        files[name] = digest(saved)["sha256"]
    with closing(sqlite_read(target / "metadata.sqlite")) as db:
        if "owner_id" in {row["name"] for row in db.execute("PRAGMA table_info(core_knowledge_bases)")}:
            raise BackupError("这个资料库已经有租户归属，不能作为单用户源导入。")
        for path, required, expected in document_files(db):
            if not DOCUMENT_PATH.fullmatch(path):
                raise BackupError("资料文件路径无效。")
            original = file_if_present(source, path)
            if original is None and not required:
                continue
            if original is None:
                raise BackupError(f"缺少资料文件 {path}。")
            saved = target / path
            saved.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original, saved)
            files[path] = digest(saved)["sha256"]
            if expected and expected != files[path]:
                raise BackupError(f"原始文件校验失败 {path}。")
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def import_rows(source, db, owner_id):
    available = {r["name"] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if available - set(TABLES) - {"sqlite_sequence"}:
        raise BackupError("应用库包含未识别的表或已启用多租户，不能作为单用户源导入。")
    counts = {}
    for table, fields in TABLES.items():
        if table == "research_checkpoints" and table not in available:
            continue  # Early versions had no checkpoint support.
        columns = fields.split()
        actual = {row["name"] for row in source.execute(f"PRAGMA table_info({table})")}
        if table == "tasks" and "resume_of" not in actual:
            columns.remove("resume_of")
        if actual != set(columns):
            raise BackupError(f"不支持的旧表结构 {table}。")
        values = ", ".join("?" for _ in columns)
        names = ", ".join(columns)
        owned = table in {"tasks", "conversations"}
        dest_names = names + (", owner_id" if owned else "")
        params = values + (", ?" if owned else "")
        counts[table] = 0
        # SQLite rowid preserves insertion order for same-timestamp messages.
        for row in source.execute(f"SELECT {names} FROM {table} ORDER BY rowid"):
            db.execute(f"INSERT INTO {table} ({dest_names}) VALUES ({params})", tuple(row) + ((owner_id,) if owned else ()))
            counts[table] += 1
        if counts[table] != db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]:
            raise BackupError(f"迁移行数不一致 {table}。")
    return counts


def directory_fingerprint(root: Path) -> str:
    if root.is_symlink() or not root.is_dir():
        raise BackupError("目标不是独立的普通目录。")
    files = {}
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise BackupError("目标不应包含符号链接或特殊文件。")
        if path.is_file():
            files[str(path.relative_to(root))] = digest(path)["sha256"]
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def finish_publication(store, source, target, username, public_demo, *, verify: bool):
    with store.connection(write=True) as db:
        if not db.execute("SELECT to_regclass('legacy_import') AS ledger").fetchone()["ledger"]:
            raise BackupError("目标已存在，且没有匹配的迁移记录。")
        receipt = db.execute("""SELECT i.*, u.username FROM legacy_import i JOIN users u ON u.id=i.owner_id
                                WHERE i.singleton=1 FOR UPDATE OF i""").fetchone()
        if not receipt or (receipt["source"], receipt["target"], receipt["username"], receipt["public_demo"]) != (
                str(source), str(target), username.strip().lower(), int(public_demo)):
            raise BackupError("目标与迁移记录不一致。")
        if receipt["published"]:
            raise BackupError("已完成此次迁移，目标目录不会被覆盖。")
        if verify and directory_fingerprint(target) != receipt["output_hash"]:
            raise BackupError("现有目录与导入事务保存的文件校验不一致；请保留目录并核对。")
        db.execute("UPDATE legacy_import SET published=1 WHERE singleton=1")
        return json.loads(receipt["counts"])


def migrate(source: Path, target: Path, dsn: str, *, username: str, public_demo: bool = False) -> dict:
    source, target = source.resolve(strict=True), target.absolute()
    if target.resolve().is_relative_to(source):
        raise BackupError("目标必须是源目录之外的全新目录。")
    with closing(TaskStore.postgres(dsn)) as store:
        return _migrate(store, source, target, username, public_demo)


def _migrate(store, source, target, username, public_demo):
    if target.exists() or target.is_symlink():
        return finish_publication(store, source, target, username, public_demo, verify=True)
    with workbench_lock(source), new_directory(target) as pending:
        fingerprint = snapshot(source, pending)
        with store.connection(write=True) as db:
            # Reserve the empty business tables through import. Only existing users are allowed.
            db.execute("LOCK TABLE conversations, tasks, messages, run_events, research_work, research_checkpoints IN EXCLUSIVE MODE")
            row = db.execute("SELECT id, is_demo FROM users WHERE username=?", (username.strip().lower(),)).fetchone()
            if row is None or row["is_demo"]:
                raise BackupError("请先注册普通账号作为目标用户。")
            owner_id = row["id"]
            db.execute("""CREATE TABLE IF NOT EXISTS legacy_import (
                              singleton INTEGER PRIMARY KEY CHECK(singleton=1), fingerprint TEXT NOT NULL,
                              source TEXT NOT NULL, target TEXT NOT NULL, owner_id TEXT NOT NULL REFERENCES users(id),
                              public_demo INTEGER NOT NULL, counts TEXT NOT NULL, output_hash TEXT NOT NULL,
                              published INTEGER NOT NULL DEFAULT 0)""")
            previous = db.execute("SELECT * FROM legacy_import WHERE singleton=1").fetchone()
            if previous:
                # A crash after PG commit and before directory publication is resumable from the same snapshot.
                prior_inputs = (previous["fingerprint"], previous["source"], previous["target"], previous["owner_id"], previous["public_demo"])
                if previous["published"] or prior_inputs != (fingerprint, str(source), str(target), owner_id, int(public_demo)):
                    raise BackupError("当前 PostgreSQL 库已接受过其他迁移。")
                counts = json.loads(previous["counts"])
            else:
                if db.execute("SELECT EXISTS (SELECT 1 FROM conversations UNION ALL SELECT 1 FROM tasks) AS used").fetchone()["used"]:
                    raise BackupError("请使用仅含目标账号的空业务库。")
                with closing(sqlite_read(pending / "application.sqlite")) as old:
                    counts = import_rows(old, db, owner_id)
            with closing(sqlite3.connect(pending / "metadata.sqlite")) as meta, meta:
                meta.execute("BEGIN IMMEDIATE")
                namespace, = meta.execute("SELECT namespace FROM core_library").fetchone()
                store._bind_library(db, namespace)
                upgrade_legacy_ownership(meta, owner_id="demo" if public_demo else owner_id,
                                         visibility="public_demo" if public_demo else "private")
            (pending / "application.sqlite").unlink()
            checksum = directory_fingerprint(pending)
            if previous:
                if checksum != previous["output_hash"]:
                    raise BackupError("重新准备的迁移目录与原事务文件校验不一致。")
            else:
                db.execute("""INSERT INTO legacy_import(singleton, fingerprint, source, target, owner_id, public_demo, counts, output_hash)
                              VALUES (1,?,?,?,?,?,?,?)""",
                           (fingerprint, str(source), str(target), owner_id, int(public_demo), json.dumps(counts), checksum))
    return finish_publication(store, source, target, username, public_demo, verify=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="stopped legacy data directory or offline copy")
    parser.add_argument("--target", type=Path, required=True, help="new RESEARCH_DATA_DIR")
    parser.add_argument("--owner", required=True, help="registered username for all historical conversations and tasks")
    parser.add_argument("--create-owner", action="store_true", help="prompt for a password and register the owner before import")
    parser.add_argument("--public-demo", action="store_true", help="make imported libraries read-only and public")
    args = parser.parse_args()
    config = {**dotenv_values(ROOT / ".env"), **os.environ}
    dsn = config.get("RESEARCH_DATABASE_URL")
    try:
        if args.create_owner:
            from getpass import getpass
            with closing(TaskStore.postgres(dsn)) as store:
                store.register_user(args.owner, getpass("新账号密码："))
        counts = migrate(args.source, args.target, dsn, username=args.owner, public_demo=args.public_demo)
    except (BackupError, TaskError) as error:
        parser.exit(1, f"{error}\n")
    except (psycopg.Error, ValueError, OSError, sqlite3.Error) as error:
        # Connection errors can embed the operator's DSN and data errors may include private contents.
        code = getattr(error, "sqlstate", None) or type(error).__name__
        parser.exit(1, f"迁移未完成（{code}）。请核对源文件、目标、账号和数据库连接，再按原参数恢复。\n")
    print(json.dumps(counts, ensure_ascii=False))


if __name__ == "__main__":
    main()
